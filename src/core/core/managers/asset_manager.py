from itertools import batched

from core.managers.db_manager import db
from core.model.asset import Asset, AssetVulnerability


def sync_report_assets(report_id: str, cpes: set[str], *, deleting: bool) -> None:
    """Change only links gained or lost on this save, retaining solved decisions."""
    AssetVulnerability.lock_matching(inventory=False)
    matching = Asset.ids_by_cpe(cpes)
    existing = {link.asset_id: link for link in AssetVulnerability.get_by_report(report_id) or []}
    for ids in batched(sorted(matching.symmetric_difference(existing)), 500):
        assets = db.session.scalars(db.select(Asset).where(Asset.id.in_(ids)).order_by(Asset.id).with_for_update()).all()
        for asset in assets:
            if link := existing.get(asset.id):
                if not deleting and not link.cpe_match:
                    continue
                if not link.solved and asset.vulnerabilities_count:
                    asset.vulnerabilities_count -= 1
                db.session.delete(link)
            else:
                db.session.add(AssetVulnerability(asset.id, report_id, automatic=True))
                asset.vulnerabilities_count += 1
