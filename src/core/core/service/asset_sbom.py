"""Compare and apply prepared inventory snapshots independently of the upload UI."""

from models.sbom import SbomComparison, SbomCreateAsset, component_identity

from core.managers.db_manager import db
from core.model.asset import Asset, AssetCpe, AssetGroup
from core.model.asset_sbom import AssetSbomImport, AssetSbomUpload
from core.model.organization import Organization
from core.model.user import User


class SbomImportError(ValueError):
    def __init__(self, public_message: str, status: int):
        super().__init__(public_message)
        self.public_message = public_message
        self.status = status


def accessible_asset(asset_id: str, user: User) -> Asset | None:
    return db.session.scalar(Asset.accessible_query(user.organization).where(Asset.id == asset_id))


def owned_import(import_id: str, user: User, lock: bool = False) -> AssetSbomImport:
    query = db.select(AssetSbomImport).filter_by(id=import_id, user_id=user.id, organization_id=user.organization_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    record = db.session.scalar(query)
    if not record or (record.asset_id and not accessible_asset(record.asset_id, user)):
        raise SbomImportError("SBOM preview unavailable. Upload the file again.", 404)
    if db.session.scalar(
        db.select(AssetSbomUpload.id).where(AssetSbomUpload.import_id == record.id, AssetSbomUpload.status != "READY").limit(1)
    ):
        raise SbomImportError("The SBOM preview is still being prepared.", 409)
    return record


def current_import(asset_id: str) -> AssetSbomImport | None:
    return db.session.scalar(db.select(AssetSbomImport).filter_by(asset_id=asset_id))


def compare_import(record: AssetSbomImport, asset: Asset) -> SbomComparison:
    previous = current_import(asset.id)
    before = {component_identity(item) for item in previous.inventory_rows()} if previous else set()
    after = {component_identity(item) for item in record.inventory_rows()}
    return SbomComparison(
        asset_id=asset.id,
        asset_name=asset.name,
        expected_sha256=previous.sha256 if previous else None,
        components_added=len(after - before),
        components_removed=len(before - after),
    )


def apply_import(
    import_id: str,
    user: User,
    create: SbomCreateAsset | None = None,
    asset_id: str | None = None,
    expected_sha256: str | None = None,
) -> tuple[Asset, bool]:
    """Apply a complete preview in one transaction, rejecting stale replacements."""
    asset = None
    if asset_id:
        asset = Asset.lock_for_update(asset_id, user.organization)
        if asset is None:
            raise SbomImportError("Asset not found.", 404)
    record = owned_import(import_id, user, lock=True)
    if record.asset_id:
        if asset_id and record.asset_id != asset_id:
            raise SbomImportError("This import belongs to another asset. Upload a new export.", 409)
        existing = db.session.get(Asset, record.asset_id)
        assert existing is not None
        db.session.commit()
        return existing, False
    previous = current_import(asset_id) if asset_id else None
    if asset_id and (previous.sha256 if previous else None) != expected_sha256:
        raise SbomImportError("The asset inventory changed. Review the update again before applying it.", 409)
    if asset is None:
        if not create:
            raise SbomImportError("Provide an asset name.", 400)
        if create.asset_group_id == "default":
            # Organizations created after seeding can have no groups. Create their first
            # destination only when the analyst confirms, under the organization lock.
            db.session.execute(db.update(Organization).where(Organization.id == user.organization_id).values(name=Organization.name))
            groups = db.select(AssetGroup).filter_by(organization_id=user.organization_id)
            group = db.session.scalar(groups.where(AssetGroup.name == "Default"))
            if not group and not db.session.scalar(groups):
                group = AssetGroup("Default", "Default group for uncategorized assets", user.organization)
                db.session.add(group)
                db.session.flush()
        else:
            group = AssetGroup.get(create.asset_group_id)
        if not group or group.organization_id != user.organization_id:
            raise SbomImportError("Asset group unavailable.", 403)
        asset = Asset(name=create.name, serial="", description=create.description, group=group, tags=create.tags)
        db.session.add(asset)
        db.session.flush()
    claimed = db.session.scalar(
        db.update(AssetSbomImport)
        .where(AssetSbomImport.id == record.id, AssetSbomImport.confirmed.is_(None))
        .values(confirmed=record.utcnow())
        .returning(AssetSbomImport.id)
    )
    if not claimed:
        raise SbomImportError("This import has already been applied. Reload the asset.", 409)
    managed_ids = set(previous.projected_cpe_ids) if previous else set()
    installed = {cpe for item in record.inventory_rows() for cpe in item["cpes"]}
    asset.asset_cpes = [c for c in asset.asset_cpes if c.id not in managed_ids or c.value in installed]
    retained = {c.value for c in asset.asset_cpes}
    added = [AssetCpe(value) for value in sorted(installed - retained)]
    record.projected_cpe_ids = [c.id for c in asset.asset_cpes if c.id in managed_ids] + [c.id for c in added]
    asset.asset_cpes.extend(added)
    managed_reports = previous.projected_report_ids if previous else []
    if previous:
        db.session.delete(previous)
        db.session.flush()
    record.asset_id = asset.id
    db.session.flush()
    record.projected_report_ids = asset.update_vulnerabilities(managed_reports)
    db.session.commit()
    return asset, True
