from itertools import batched

from core.managers.db_manager import db
from core.model.asset import Asset, AssetVulnerability
from core.model.organization import Organization


def sync_report_assets(report_id: str, cpes: set[str], organization: Organization | None, deleting: bool) -> None:
    """Change only links gained or lost on this save, retaining solved decisions."""
    AssetVulnerability.lock_matching(inventory=False)
    # Deleting a report must remove all references to it, including independent links.
    assets = db.select(Asset) if deleting else Asset.accessible_query(organization)
    asset_ids = assets.with_only_columns(Asset.id)
    matching = Asset.ids_by_cpe(cpes, asset_ids)
    links = db.select(AssetVulnerability).filter_by(report_item_id=report_id).where(AssetVulnerability.asset_id.in_(asset_ids))
    existing = {link.asset_id: link for link in db.session.scalars(links)}
    for ids in batched(sorted(matching.symmetric_difference(existing)), 500):
        locked = assets.where(Asset.id.in_(ids)).order_by(Asset.id).with_for_update(of=Asset)
        for asset in db.session.scalars(locked):
            if link := existing.get(asset.id):
                if not deleting and not link.cpe_match:
                    continue
                if not link.solved and asset.vulnerabilities_count:
                    asset.vulnerabilities_count -= 1
                db.session.delete(link)
            else:
                db.session.add(AssetVulnerability(asset.id, report_id, automatic=True))
                asset.vulnerabilities_count += 1
