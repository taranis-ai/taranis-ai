import hashlib
import json
from collections import defaultdict
from itertools import batched, groupby
from typing import Any

from models.asset import normalize_asset_tags
from models.cti import normalize_ioc_type, normalize_ioc_value
from models.sbom_parser import cpe_lookup_values
from sqlalchemy import false, func, or_
from sqlalchemy.orm import Mapped, relationship, selectinload
from sqlalchemy.sql import Select

from core.log import logger
from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel
from core.model.organization import Organization
from core.model.report_item import ReportItem


class Asset(BaseModel):
    __tablename__ = "asset"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    name: Mapped[str] = db.Column(db.String(), nullable=False)
    serial: Mapped[str] = db.Column(db.String())
    description: Mapped[str] = db.Column(db.String())

    asset_group_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("asset_group.id"))
    asset_group: Mapped["AssetGroup"] = relationship("AssetGroup")

    asset_tags: Mapped[list["AssetTag"]] = relationship("AssetTag", cascade="all, delete-orphan", back_populates="asset")

    asset_cpes: Mapped[list["AssetCpe"]] = relationship("AssetCpe", cascade="all, delete-orphan", back_populates="asset")
    asset_observables: Mapped[list["AssetObservable"]] = relationship("AssetObservable", cascade="all, delete-orphan", back_populates="asset")

    vulnerabilities: Mapped[list["AssetVulnerability"]] = relationship(
        "AssetVulnerability", cascade="all, delete-orphan", back_populates="asset"
    )
    vulnerabilities_count: Mapped[int] = db.Column(db.Integer, default=0)

    def __init__(
        self, name, serial, description, group=None, asset_cpes=None, asset_observables=None, vulnerabilities=None, id=None, tags=None
    ):
        self.id = self.normalize_uuid_id(id)
        if tags is not None:
            self.set_tags(normalize_asset_tags(tags))
        self.name = name
        self.serial = serial
        self.description = description
        if group:
            self.asset_group_id = group if isinstance(group, str) else group.id
        else:
            self.asset_group_id = AssetGroup.get_default_group().id
        self.asset_cpes = [a for a in (AssetCpe.get(cpe) for cpe in asset_cpes) if a] if asset_cpes else []
        self.asset_observables = self._load_observables(asset_observables)
        self.vulnerabilities = [v for v in (AssetVulnerability.get(vuln) for vuln in vulnerabilities) if v] if vulnerabilities else []

    def set_tags(self, names: list[str]) -> None:
        existing = {tag.name: tag for tag in self.asset_tags}
        self.asset_tags = [existing[name] if name in existing else AssetTag(name) for name in names]

    @staticmethod
    def _load_observables(observables: list[dict[str, Any]] | None) -> list["AssetObservable"]:
        loaded: dict[tuple[str, str], AssetObservable] = {}
        for observable in observables or []:
            if not isinstance(observable, dict):
                continue
            raw_type = str(observable.get("ioc_type") or "").strip()
            raw_value = str(observable.get("value") or "").strip()
            if not raw_type and not raw_value:
                continue
            item = AssetObservable(raw_type, raw_value)
            loaded.setdefault((item.ioc_type, item.value), item)
        return list(loaded.values())

    @classmethod
    def ids_by_cpe(cls, cpes, asset_ids: Select) -> set[str]:
        values = cpe_lookup_values(cpes)
        if not values:
            return set()
        stored = db.select(AssetCpe.asset_id, AssetCpe.value).where(AssetCpe.asset_id.in_(asset_ids)).execution_options(yield_per=5000)
        return {asset_id for asset_id, value in db.session.execute(stored) if not values.isdisjoint(cpe_lookup_values([value]))}

    def update_vulnerabilities(self) -> None:
        """Retire only automatic links. Keep manual associations and surviving decisions intact."""
        matches = {report.id for report in ReportItem.get_by_cpe(cpe.value for cpe in self.asset_cpes)}
        self.vulnerabilities = [link for link in self.vulnerabilities if not link.cpe_match or link.report_item_id in matches]
        missing = matches.difference(link.report_item_id for link in self.vulnerabilities)
        self.vulnerabilities.extend(AssetVulnerability(self.id, report_id, automatic=True) for report_id in missing)
        self.vulnerabilities_count = sum(not link.solved for link in self.vulnerabilities)

    @classmethod
    def solve_vulnerability(cls, user, asset_id, vulnerability_id, solved) -> tuple[dict, int]:
        AssetVulnerability.lock_matching(inventory=True)
        asset = cls.lock_for_update(asset_id, user.organization)
        if not asset:
            if cls.get(asset_id):
                return {"error": "Access Denied"}, 403
            return {"error": "Asset Not Found"}, 404
        links = AssetVulnerability.visible_for_assets(user, [asset_id])
        vulnerability = db.session.scalar(links.where(AssetVulnerability.id == vulnerability_id))
        if not vulnerability:
            return {"error": "Asset Vulnerability Not Found"}, 404
        if solved is not vulnerability.solved:
            asset.vulnerabilities_count += -1 if solved else 1
            vulnerability.solved = solved
            db.session.commit()
        return {"message": "Asset vulnerability updated"}, 200

    @classmethod
    def accessible_query(cls, organization: Organization | None) -> Select:
        if not organization:
            return db.select(cls).where(false())
        return db.select(cls).join(AssetGroup).where(AssetGroup.organization_id == organization.id)

    @classmethod
    def lock_for_update(cls, asset_id: str, organization: Organization) -> "Asset | None":
        # A write serializes tag and inventory changes on SQLite, where FOR UPDATE is ignored.
        visible_ids = cls.accessible_query(organization).with_only_columns(cls.id)
        return db.session.scalar(
            db.update(cls)
            .where(cls.id == asset_id, cls.id.in_(visible_ids))
            .values(name=cls.name)
            .returning(cls)
            .execution_options(populate_existing=True)
        )

    @classmethod
    def get_filter_query(cls, filter_args: dict) -> Select:
        query = db.select(cls)

        if search := filter_args.get("search"):
            query = (
                query.outerjoin(AssetCpe, Asset.id == AssetCpe.asset_id)
                .outerjoin(AssetObservable, Asset.id == AssetObservable.asset_id)
                .filter(
                    or_(
                        Asset.name.ilike(f"%{search}%"),
                        Asset.description.ilike(f"%{search}%"),
                        Asset.serial.ilike(f"%{search}%"),
                        AssetCpe.value.ilike(f"%{search}%"),
                        AssetObservable.ioc_type.ilike(f"%{search}%"),
                        AssetObservable.value.ilike(f"%{search}%"),
                    )
                )
                .distinct()
            )

        if tag := filter_args.get("tag", "").strip().lower():
            query = query.filter(Asset.asset_tags.any(AssetTag.name == tag))

        if group_id := filter_args.get("group"):
            query = query.filter(Asset.asset_group_id == group_id)

        if "organization" in filter_args:
            organization = filter_args["organization"]
            query = query.join(AssetGroup).where(AssetGroup.organization == organization if organization else false())

        return query

    @classmethod
    def get_all_for_api(cls, filter_args: dict[str, Any] | None, with_count: bool = False, user=None) -> tuple[dict[str, Any], int]:
        filter_args = dict(filter_args or {})
        base_query = cls.get_filter_query(filter_args)
        if vulnerable := filter_args.get("vulnerable"):
            links = AssetVulnerability.visible_for_assets(user, base_query.with_only_columns(cls.id))
            unsolved = cls.id.in_(links.where(AssetVulnerability.solved.is_(False)).with_only_columns(AssetVulnerability.asset_id))
            base_query = base_query.where(unsolved if vulnerable == "true" else ~unsolved)
        query = base_query if cls._should_fetch_all(filter_args) else cls._add_paging_to_query(filter_args, base_query)
        query = cls._add_sorting_to_query(filter_args, query)
        response: dict[str, Any] = {"items": cls.for_display(query, user)}
        if with_count:
            response["total_count"] = cls.get_filtered_count(base_query)
        return response, 200

    @classmethod
    def for_display(cls, query: Select, user) -> list[dict[str, Any]]:
        # Keep the complete relationship intact for writes. Only serialize readable report links.
        assets = db.session.scalars(
            query.options(
                selectinload(cls.asset_tags),
                selectinload(cls.asset_cpes).load_only(AssetCpe.id),
                selectinload(cls.asset_observables),
            )
        ).all()
        links = defaultdict(list)
        for ids in batched((asset.id for asset in assets), 500):
            for link in db.session.scalars(AssetVulnerability.visible_for_assets(user, ids)):
                links[link.asset_id].append(link)
        return [asset.to_dict(links[asset.id]) for asset in assets]

    def edit_token(self) -> str:
        # Inventory and report changes do not conflict with manual detail edits.
        tags = sorted(tag.name for tag in self.asset_tags)
        observables = sorted((item.ioc_type, item.value) for item in self.asset_observables)
        fields = [self.name, self.serial, self.description, self.asset_group_id, tags, observables]
        return hashlib.sha256(json.dumps(fields).encode()).hexdigest()

    def to_dict(self, vulnerabilities=None):
        if vulnerabilities is None:
            vulnerabilities = self.vulnerabilities
        data = super().to_dict()
        data["tags"] = sorted(tag.name for tag in self.asset_tags)
        data["edit_token"] = self.edit_token()
        data["asset_cpes"] = [asset_cpe.id for asset_cpe in self.asset_cpes if asset_cpe]
        data["asset_observables"] = [observable.to_dict() for observable in self.asset_observables]
        data["vulnerability_reports"] = {link.id: link.report_item_id for link in vulnerabilities}
        data["vulnerabilities"] = list(data["vulnerability_reports"])
        data["vulnerabilities_count"] = sum(not vulnerability.solved for vulnerability in vulnerabilities)
        return data

    @classmethod
    def get_for_api(cls, item_id, user) -> tuple[dict[str, Any], int]:
        items = cls.for_display(cls.accessible_query(user.organization).where(cls.id == item_id), user)
        if items:
            return items[0], 200
        return {"error": f"{cls.__name__} not found"}, 404

    @classmethod
    def add(cls, organization: Organization, data) -> tuple[dict, int]:
        if not organization:
            return {"error": "Access Denied"}, 403
        try:
            if not data.get("group"):
                data = {**data, "group": AssetGroup.default_for_organization(organization, allow_other=True)}
            asset = cls.from_dict(data)
        except ValueError:
            logger.exception("Failed to add asset")
            return {"error": "Invalid asset data"}, 400
        if not AssetGroup.access_allowed(organization, asset.asset_group_id):
            return {"error": "Access Denied"}, 403

        db.session.add(asset)
        if asset.asset_cpes:
            AssetVulnerability.lock_matching(inventory=True)
            asset.update_vulnerabilities()
        db.session.commit()
        return {"message": "Asset added", "id": asset.id}, 201

    @classmethod
    def update(cls, organization: Organization, asset_id, data) -> tuple[dict, int]:
        if not isinstance(data, dict):
            return {"error": "Invalid asset data"}, 400
        asset = cls.lock_for_update(asset_id, organization)
        if not asset:
            if cls.get(asset_id):
                return {"error": "Access Denied"}, 403
            return {"error": "Asset Not Found"}, 404
        if "asset_group_id" in data and not AssetGroup.access_allowed(organization, data["asset_group_id"]):
            return {"error": "Access Denied"}, 403
        if "edit_token" in data and data["edit_token"] != asset.edit_token():
            return {"error": "Asset details changed. Reload the asset before applying your changes."}, 409
        try:
            if "tags" in data:
                asset.set_tags(normalize_asset_tags(data["tags"]))
            if "asset_observables" in data:
                asset.asset_observables = cls._load_observables(data["asset_observables"])
            for key in ("name", "serial", "description", "asset_group_id"):
                if key in data:
                    setattr(asset, key, data[key])
        except ValueError:
            db.session.rollback()
            logger.exception("Failed to update asset")
            return {"error": "Invalid asset data"}, 400
        db.session.commit()
        return {"message": "Asset updated", "id": asset.id}, 201

    @classmethod
    def delete(cls, organization: Organization, id) -> tuple[dict, int]:
        asset = cls.get(id)
        if not asset:
            return {"error": "Asset Not Found"}, 404

        if not AssetGroup.access_allowed(organization, asset.asset_group_id):
            return {"error": "Access Denied"}, 403

        db.session.delete(asset)
        db.session.commit()
        return {"message": "Asset deleted", "id": asset.id}, 200


class AssetTag(BaseModel):
    """Classification labels owned by an asset; membership does not grant access."""

    __tablename__ = "asset_tag"

    asset_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("asset.id", ondelete="CASCADE"), primary_key=True)
    name: Mapped[str] = db.Column(db.String(200), primary_key=True)
    asset: Mapped["Asset"] = relationship("Asset", back_populates="asset_tags")

    def __init__(self, name: str):
        self.name = name


class AssetVulnerability(BaseModel):
    __tablename__ = "asset_vulnerability"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    solved: Mapped[bool] = db.Column(db.Boolean, default=False)

    asset_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("asset.id"))
    asset: Mapped["Asset"] = relationship("Asset", back_populates="vulnerabilities")

    report_item_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("report_item.id"))
    report_item: Mapped["ReportItem"] = relationship("ReportItem")

    cpe_match: Mapped["AssetCpeMatch | None"] = relationship("AssetCpeMatch", cascade="all, delete-orphan", lazy="joined")

    def __init__(self, asset_id, report_item_id, automatic=False):
        self.id = self.uuid7_str()
        self.asset_id = asset_id
        self.report_item_id = report_item_id
        if automatic:
            self.cpe_match = AssetCpeMatch()

    @staticmethod
    def lock_matching(inventory: bool) -> None:
        # A new match may have no common row to lock. Take this before asset locks
        # so each report writer sees committed inventories and vice versa.
        if db.session.get_bind().dialect.name == "postgresql":
            lock = func.pg_advisory_xact_lock_shared if inventory else func.pg_advisory_xact_lock
            db.session.execute(db.select(lock(func.hashtextextended("taranis.asset.cpe", 0))))

    @classmethod
    def visible_for_assets(cls, user, asset_ids) -> Select:
        links = db.select(cls).where(cls.asset_id.in_(asset_ids))
        if not user or "ANALYZE_ACCESS" not in user.get_permissions():
            return links.where(false())
        links = links.where(cls.report_item_id.in_(ReportItem.visible_query(user).with_only_columns(ReportItem.id)))
        # A report editor may lack authority to reconcile these assets.
        automatic = links.join(cls.cpe_match).with_only_columns(cls.id, cls.asset_id, cls.report_item_id)
        stale = set()
        for batch in batched(db.session.execute(automatic.execution_options(yield_per=500)), 500):
            stale.update(cls._stale_matches(batch))
        return links.where(cls.id.not_in(stale)) if stale else links

    @staticmethod
    def _stale_matches(links) -> set[str]:
        sources = ReportItem.cpe_query().subquery()
        report_ids = {link.report_item_id for link in links}
        reports = defaultdict(set)
        for report_id, value in db.session.execute(db.select(sources).where(sources.c.report_item_id.in_(report_ids))):
            reports[report_id].update(cpe_lookup_values([value]))

        by_asset = defaultdict(list)
        for link in links:
            by_asset[link.asset_id].append(link)
        stale = {link.id for link in links}
        inventory = db.select(AssetCpe.asset_id, AssetCpe.value).where(AssetCpe.asset_id.in_(by_asset)).order_by(AssetCpe.asset_id)
        rows = db.session.execute(inventory.execution_options(yield_per=5000))
        for asset_id, items in groupby(rows, key=lambda row: row.asset_id):
            installed = cpe_lookup_values(item.value for item in items)
            for link in by_asset[asset_id]:
                if not reports[link.report_item_id].isdisjoint(installed):
                    stale.remove(link.id)
        return stale


class AssetCpeMatch(BaseModel):
    """Only links created by CPE matching may be removed when a match disappears."""

    __tablename__ = "asset_cpe_match"

    id: Mapped[str] = db.Column(db.ForeignKey("asset_vulnerability.id", ondelete="CASCADE"), primary_key=True)


class AssetObservable(BaseModel):
    __tablename__ = "asset_observable"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    ioc_type: Mapped[str] = db.Column(db.String(32), nullable=False)
    value: Mapped[str] = db.Column(db.String(2048), nullable=False)

    asset_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("asset.id"))
    asset: Mapped["Asset"] = relationship("Asset", back_populates="asset_observables")

    def __init__(self, ioc_type, value, id=None):
        normalized_type = normalize_ioc_type(str(ioc_type or ""))
        if not normalized_type:
            raise ValueError("Observable type must be one of: cve, email, ip, domain, url, hash")
        normalized_value = normalize_ioc_value(str(value or ""), normalized_type)
        if not normalized_value:
            raise ValueError("Observable value is required")
        self.id = self.normalize_uuid_id(id)
        self.ioc_type = normalized_type
        self.value = normalized_value


class AssetGroup(BaseModel):
    __tablename__ = "asset_group"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    key: Mapped[str | None] = db.Column(db.String(64), unique=True, nullable=True)
    name: Mapped[str] = db.Column(db.String(), nullable=False)
    description: Mapped[str] = db.Column(db.String())

    organization_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("organization.id"))
    organization: Mapped["Organization|None"] = relationship("Organization")

    def __init__(self, name, description, organization, id=None):
        try:
            self.id = self.normalize_uuid_id(id)
        except ValueError:
            self.id = self.uuid7_str()
            self.key = str(id)
        self.name = name
        self.description = description
        self.organization = Organization.get(organization) if isinstance(organization, str) else organization

    @classmethod
    def access_allowed(cls, organization: Organization | None, group_id: str) -> bool:
        if not organization:
            return False
        if group := cls.get(group_id):
            return group.organization == organization
        return False

    @classmethod
    def default_for_organization(cls, organization: Organization, allow_other: bool = False) -> "AssetGroup | None":
        groups = db.select(cls).filter_by(organization_id=organization.id)
        if allow_other:
            groups = groups.order_by((cls.key == "default").desc().nulls_last())
        groups = groups.order_by((cls.name == "Default").desc(), cls.name, cls.id).limit(1)
        group = db.session.scalar(groups)
        if not group:
            # Serialize first-group creation across ordinary assets and SBOM confirmations.
            db.session.execute(db.update(Organization).where(Organization.id == organization.id).values(name=Organization.name))
            group = db.session.scalar(groups)
        if group:
            return group if allow_other or group.name == "Default" else None
        group = cls("Default", "Default group for uncategorized assets", organization)
        db.session.add(group)
        db.session.flush()
        return group

    @classmethod
    def get_default_group(cls) -> "AssetGroup":
        if default_group := cls.get_by_key("default"):
            return default_group
        if org := Organization.find_by_name("Default Organization") or Organization.get_first(db.select(Organization)):
            return AssetGroup.add(
                {
                    "name": "Default",
                    "description": "Default group for uncategorized assets",
                    "organization": org,
                    "id": "default",
                }
            )
        raise RuntimeError("Default organization not found. Cannot create default asset group.")

    @classmethod
    def get(cls, item_id: str | None) -> "AssetGroup | None":
        if item_id is None:
            return None
        lookup_id = str(item_id)
        if asset_group := super().get(lookup_id):
            return asset_group
        try:
            normalized_id = cls.normalize_uuid_id(item_id)
        except (TypeError, ValueError):
            normalized_id = None
        if normalized_id and normalized_id != lookup_id and (asset_group := super().get(normalized_id)):
            return asset_group
        if lookup_id:
            return cls.get_by_key(lookup_id)
        return None

    @classmethod
    def get_by_key(cls, key: str | None) -> "AssetGroup | None":
        if not key:
            return None
        return cls.get_first(db.select(cls).filter_by(key=key))

    @classmethod
    def get_for_api(cls, item_id, organization: Organization) -> tuple[dict[str, Any], int]:
        if not cls.access_allowed(organization, item_id):
            return {"error": "Access denied"}, 403

        return super().get_for_api(item_id)

    @classmethod
    def get_filter_query(cls, filter_args: dict) -> Select:
        query = db.select(cls)

        if search := filter_args.get("search"):
            query = query.filter(
                or_(
                    AssetGroup.name.ilike(f"%{search}%"),
                    AssetGroup.description.ilike(f"%{search}%"),
                )
            )

        if "organization" in filter_args:
            organization = filter_args["organization"]
            query = query.where(cls.organization == organization if organization else false())

        return query.order_by(db.asc(AssetGroup.name))

    @classmethod
    def delete(cls, organization: Organization, group_id):
        if group_id == "default":
            return {"error": "Cannot delete default group"}, 400
        if not cls.access_allowed(organization, group_id):
            return {"error": "Access denied"}, 403

        group = cls.get(group_id)
        db.session.delete(group)
        db.session.commit()

        return {"message": "Group deleted"}, 200

    @classmethod
    def update(cls, organization: Organization, group_id, data):
        if not cls.access_allowed(organization, group_id):
            return {"error": "Access denied"}, 403

        group = cls.get(group_id)
        if not group:
            return {"error": "Group not found"}, 404

        if name := data.get("name"):
            group.name = name
        if description := data.get("description"):
            group.description = description
        db.session.commit()
        return {"message": "Group updated"}, 200


class AssetCpe(BaseModel):
    __tablename__ = "asset_cpe"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    value: Mapped[str] = db.Column(db.String())

    asset_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("asset.id"))
    asset: Mapped["Asset"] = relationship("Asset")

    def __init__(self, value):
        self.id = self.uuid7_str()
        self.value = value
