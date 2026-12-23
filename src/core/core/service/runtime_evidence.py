"""Apply confirmed ScanMate mappings in the caller's transaction and read positive observations."""

import json
from datetime import UTC
from hashlib import sha256

from models.scanmate import prepare_scanmate
from sqlalchemy import func, or_, select
from sqlalchemy.orm import contains_eager

from core.managers.db_manager import db
from core.model.asset import Asset, AssetGroup
from core.model.organization import Organization
from core.model.runtime_evidence import DiscoveryAsset, RuntimeObservation, RuntimeReport
from core.model.user import User


def _visible_assets(user: User):
    if not user.organization_id or "ASSETS_ACCESS" not in user.get_permissions():
        raise PermissionError("Asset access required")
    return select(Asset.id).join(AssetGroup).where(AssetGroup.organization_id == user.organization_id)


def record_scanmate(user: User, source: str, raw: bytes, mappings: dict[str, str]) -> RuntimeReport:
    visible = _visible_assets(user)
    if "ASSETS_CREATE" not in user.get_permissions():
        raise PermissionError("Asset creation permission required")
    capture = prepare_scanmate(raw, source)
    org = user.organization_id
    # Serialize first bindings and replay checks across concurrent imports for this organization.
    db.session.scalar(select(Organization.id).where(Organization.id == org).with_for_update())
    existing = dict(
        db.session.execute(
            select(DiscoveryAsset.key, DiscoveryAsset.asset_id).where(
                DiscoveryAsset.organization_id == org,
                DiscoveryAsset.source == source,
                or_(DiscoveryAsset.key.in_(capture.keys), DiscoveryAsset.asset_id.in_(mappings.values())),
            )
        ).all()
    )
    if any(key in existing and existing[key] != value for key, value in mappings.items()):
        raise ValueError("Conflicting asset mapping")
    if existing.keys() - capture.keys:
        raise ValueError("Asset already bound to another inventory key")
    assets = existing | mappings
    if assets.keys() != capture.keys or len(set(assets.values())) != len(assets):
        raise ValueError("Each inventory key needs a distinct confirmed asset")
    if set(db.session.scalars(visible.where(Asset.id.in_(assets.values())).with_for_update())) != set(assets.values()):
        raise PermissionError("Asset unavailable")

    previous = db.session.scalar(select(RuntimeReport).filter_by(organization_id=org, source=source, digest=capture.digest))
    if previous:
        return previous

    for key in capture.keys - existing.keys():
        db.session.add(DiscoveryAsset(organization_id=org, source=source, key=key, asset_id=assets[key]))
    report = RuntimeReport(
        organization_id=org,
        source=source,
        digest=capture.digest,
        inventory_id=capture.report.inventory.id,
        status=capture.report.status,
        collected_at=capture.report.collected_at.astimezone(UTC).replace(tzinfo=None),
    )
    db.session.add(report)
    for fact in capture.observations:
        identity = sha256(json.dumps([source, fact.kind, fact.identity]).encode()).hexdigest()
        db.session.add(
            RuntimeObservation(
                report=report,
                asset_id=assets[fact.asset],
                peer_asset_id=assets[fact.peer] if fact.peer else None,
                kind=fact.kind,
                identity=identity,
                observed_at=fact.observed_at.astimezone(UTC).replace(tzinfo=None),
                evidence=fact.evidence,
            )
        )
    db.session.flush()
    return report


def runtime_evidence(user: User, asset_id: str, history: bool = False) -> list[RuntimeObservation]:
    """Return each relationship's last sighting, or all underlying evidence, in observation order."""
    visible = _visible_assets(user)
    row = RuntimeObservation
    order = (row.observed_at.desc(), RuntimeReport.collected_at.desc(), row.id.desc())
    query = (
        select(row)
        .join(RuntimeReport)
        .where(
            RuntimeReport.organization_id == user.organization_id,
            or_(row.asset_id == asset_id, row.peer_asset_id == asset_id),
            row.asset_id.in_(visible),
            or_(row.peer_asset_id.is_(None), row.peer_asset_id.in_(visible)),
        )
    )
    if not history:
        ranked = query.with_only_columns(row.id, func.row_number().over(partition_by=row.identity, order_by=order).label("rank")).subquery()
        query = query.where(row.id.in_(select(ranked.c.id).where(ranked.c.rank == 1)))
    return list(db.session.scalars(query.options(contains_eager(row.report)).order_by(*order)))
