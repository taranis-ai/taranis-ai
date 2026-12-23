"""Compare and apply prepared inventory snapshots independently of the upload UI."""

from math import ceil

from models.sbom import SBOM_PAGE_SIZE, SbomComparison, SbomCreateAsset, SbomInventory, component_identity

from core.managers.db_manager import db
from core.model.asset import Asset, AssetCpe, AssetGroup, AssetVulnerability
from core.model.asset_sbom import AssetSbomComponent, AssetSbomImport, AssetSbomUpload
from core.model.user import User
from core.service.asset_intelligence import install_triggers, trigger_suggestions


class SbomImportError(ValueError):
    def __init__(self, public_message: str, status: int):
        super().__init__(public_message)
        self.public_message = public_message
        self.status = status


def accessible_asset(asset_id: str, user: User) -> Asset | None:
    return db.session.scalar(Asset.accessible_query(user.organization).where(Asset.id == asset_id))


def owned_import(import_id: str, user: User, target_id: str | None, lock: bool = False) -> AssetSbomImport:
    query = db.select(AssetSbomImport).filter_by(id=import_id, user_id=user.id, organization_id=user.organization_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    record = db.session.scalar(query)
    if not record or (record.asset_id and not accessible_asset(record.asset_id, user)):
        raise SbomImportError("SBOM preview unavailable. Upload the file again.", 404)
    upload = db.session.scalar(db.select(AssetSbomUpload).filter_by(import_id=record.id))
    if not upload or upload.status != "READY":
        raise SbomImportError("The SBOM preview is still being prepared.", 409)
    if upload.target_asset_id != target_id:
        raise SbomImportError("The destination changed. Upload the SBOM again for this asset.", 409)
    return record


def current_import(asset_id: str) -> AssetSbomImport | None:
    return db.session.scalar(db.select(AssetSbomImport).filter_by(asset_id=asset_id))


def asset_inventory(asset_id: str, user: User) -> AssetSbomImport:
    if not accessible_asset(asset_id, user):
        raise SbomImportError("Asset not found.", 404)
    if not (record := current_import(asset_id)):
        raise SbomImportError("This asset has no SBOM inventory.", 404)
    return record


def inventory_page(record: AssetSbomImport, user: User, page: int, target_id: str | None = None) -> dict:
    pages = max(1, ceil(record.summary["component_count"] / SBOM_PAGE_SIZE))
    page = min(pages, max(1, page))
    components = db.session.scalars(
        db.select(AssetSbomComponent)
        .filter_by(import_id=record.id)
        .order_by(AssetSbomComponent.position)
        .offset((page - 1) * SBOM_PAGE_SIZE)
        .limit(SBOM_PAGE_SIZE)
    ).all()
    comparison = None
    groups = []
    if target_id:
        if not (target := accessible_asset(target_id, user)):
            raise SbomImportError("Asset not found.", 404)
        comparison = compare_import(record, target)
    elif not record.asset_id:
        choices = AssetGroup.get_filter_query({"organization": user.organization})
        groups = [dict(row) for row in db.session.execute(choices.with_only_columns(AssetGroup.id, AssetGroup.name)).mappings()]
    return SbomInventory(
        id=record.id,
        asset_id=record.asset_id,
        filename=record.filename,
        sha256=record.sha256,
        imported_at=record.serialize_datetime(record.confirmed or record.created),
        summary=record.summary,
        components=[{**c.inventory, "id": c.id, "suggestions": trigger_suggestions(c.inventory)} for c in components],
        page=page,
        pages=pages,
        comparison=comparison,
        groups=groups,
    ).model_dump(mode="json", exclude_none=False)


def compare_import(record: AssetSbomImport, asset: Asset) -> SbomComparison:
    # A replacement may commit between statements. Read the hash and inventory together.
    rows = (
        db.select(AssetSbomImport.sha256, AssetSbomComponent.inventory)
        .join(AssetSbomComponent)
        .where(AssetSbomImport.asset_id == asset.id)
        .execution_options(yield_per=SBOM_PAGE_SIZE)
    )
    previous_hash = None
    before = set()
    for previous_hash, item in db.session.execute(rows):
        before.add(component_identity(item))
    after = {component_identity(item) for item in record.inventory_rows()}
    return SbomComparison(
        asset_id=asset.id,
        asset_name=asset.name,
        expected_sha256=previous_hash,
        components_added=len(after - before),
        components_removed=len(before - after),
    )


def apply_import(
    import_id: str,
    user: User,
    create: SbomCreateAsset | None = None,
    asset_id: str | None = None,
    expected_sha256: str | None = None,
    enable_software_matching: bool = True,
) -> tuple[Asset, bool]:
    """Apply a complete preview in one transaction, rejecting stale replacements."""
    AssetVulnerability.lock_matching(inventory=True)
    asset = None
    if asset_id:
        asset = Asset.lock_for_update(asset_id, user.organization)
        if asset is None:
            raise SbomImportError("Asset not found.", 404)
    record = owned_import(import_id, user, asset_id, lock=True)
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
            group = AssetGroup.default_for_organization(user.organization)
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
    install_triggers(record, previous, create.enable_software_matching if create else enable_software_matching)
    if previous:
        db.session.delete(previous)
        db.session.flush()
    record.asset_id = asset.id
    db.session.flush()
    asset.update_vulnerabilities()
    db.session.commit()
    return asset, True
