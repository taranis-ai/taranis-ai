from itertools import batched

from core.managers.db_manager import db
from core.model.asset import Asset, AssetVulnerability
from core.model.asset_sbom import AssetSbomImport


def sync_report_assets(report_id: str, cpes: set[str], *, deleting: bool) -> None:
    """Change only links gained or lost on this save, retaining solved decisions."""
    matching = Asset.ids_by_cpe(cpes)
    existing = {link.asset_id: link for link in AssetVulnerability.get_by_report(report_id) or []}
    # Lock assets before their snapshots, in the same order used by inventory replacement.
    for ids in batched(sorted(matching.symmetric_difference(existing)), 500):
        assets = db.session.scalars(db.select(Asset).where(Asset.id.in_(ids)).order_by(Asset.id).with_for_update()).all()
        snapshots = db.session.scalars(db.select(AssetSbomImport).where(AssetSbomImport.asset_id.in_(ids)).with_for_update())
        inventory = {snapshot.asset_id: snapshot for snapshot in snapshots}
        for asset in assets:
            snapshot = inventory.get(asset.id)
            if link := existing.get(asset.id):
                if snapshot:
                    if not deleting and report_id not in snapshot.projected_report_ids:
                        continue
                    snapshot.projected_report_ids = [rid for rid in snapshot.projected_report_ids if rid != report_id]
                if not link.solved and asset.vulnerabilities_count:
                    asset.vulnerabilities_count -= 1
                db.session.delete(link)
            else:
                db.session.add(AssetVulnerability(asset.id, report_id))
                asset.vulnerabilities_count += 1
                if snapshot:
                    snapshot.projected_report_ids = [*snapshot.projected_report_ids, report_id]
