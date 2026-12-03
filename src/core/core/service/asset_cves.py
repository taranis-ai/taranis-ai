"""Read CVEs from current inventories and manual asset observables only."""

import re
from collections import Counter, defaultdict
from functools import lru_cache
from itertools import batched, groupby

from models.asset_cve import CVE_SEVERITIES, AssetCve, AssetCveFilters, AssetCveSummary, CveSeverity
from models.cti import normalize_ioc_value
from sqlalchemy import func, select, tuple_
from sqlalchemy.orm import joinedload, selectinload

from core.managers.db_manager import db
from core.model.asset import Asset, AssetObservable
from core.model.asset_sbom import AssetSbomFinding, AssetSbomImport
from core.model.user import User
from core.service.asset_findings import finding_revisions, valid_cvss_rating


def cve_severity(score: float | None, reported: set[str]) -> CveSeverity:
    if score is not None:
        for threshold, severity in ((9, "critical"), (7, "high"), (4, "medium")):
            if score >= threshold:
                return severity
        return "low" if score > 0 else "none"
    return next((severity for severity in CVE_SEVERITIES if severity in reported), "unknown")


def manual_cve_ids(asset_ids):
    manual = defaultdict(set)
    for asset_id, value in db.session.execute(
        select(AssetObservable.asset_id, AssetObservable.value).where(
            AssetObservable.asset_id.in_(asset_ids), AssetObservable.ioc_type == "cve"
        )
    ):
        cve_id = normalize_ioc_value(value, "cve")
        if re.fullmatch(r"CVE-\d{4}-\d{4,}", cve_id):
            manual[asset_id].add(cve_id)
    return manual


def imported_cve(cve_id, findings):
    score, reported, sources = None, set(), set()
    for finding in findings:
        current, _ = finding_revisions(finding.details["records"])
        for record in current:
            if name := (record.get("source") or {}).get("name"):
                sources.add(name)
            for rating in record.get("ratings", []):
                if name := (rating.get("source") or {}).get("name"):
                    sources.add(name)
                reported.add(str(rating.get("severity", "")).lower())
                if validated := valid_cvss_rating(rating):
                    score = max(score if score is not None else 0, validated["score"])
    if "info" in reported:
        reported.add("none")
    return AssetCve(cve_id=cve_id, score=score, severity=cve_severity(score, reported), imported=True, sources=sorted(sources))


def snapshot_cve_counts(findings):
    """Count distinct CVEs across sources. Findings must be ordered by CVE ID."""
    return dict(Counter(imported_cve(cve, group).severity for cve, group in groupby(findings, key=lambda f: f.cve_id) if cve))


@lru_cache(maxsize=256)
def legacy_snapshot_cve_counts(import_id: str):
    # A replacement gets a new ID and a supplement writes its own counts in the same transaction.
    rows = db.session.execute(
        select(AssetSbomFinding.cve_id, AssetSbomFinding.details)
        .where(AssetSbomFinding.import_id == import_id, AssetSbomFinding.cve_id != "")
        .order_by(AssetSbomFinding.cve_id)
        .execution_options(yield_per=200)
    )
    return snapshot_cve_counts(rows)


def asset_cve_counts(asset_ids):
    """Combine confirmed inventory counts with manual CVEs that have no imported finding."""
    counts = defaultdict(Counter)
    for batch in batched(asset_ids, 400):
        asset_by_import = {}
        for asset_id, import_id, stored in db.session.execute(
            select(AssetSbomImport.asset_id, AssetSbomImport.id, AssetSbomImport.summary["cve_severities"]).where(
                AssetSbomImport.asset_id.in_(batch)
            )
        ):
            assert asset_id is not None  # Only confirmed snapshots match the asset IDs.
            asset_by_import[import_id] = asset_id
            counts[asset_id].update(stored if stored is not None else legacy_snapshot_cve_counts(import_id))
        manual = manual_cve_ids(batch)
        for asset_id, values in manual.items():
            counts[asset_id]["unknown"] += len(values)
        candidates = ((import_id, cve) for import_id, asset_id in asset_by_import.items() for cve in manual.get(asset_id, ()))
        for pairs in batched(candidates, 400):
            found = db.session.execute(
                select(AssetSbomFinding.import_id, AssetSbomFinding.cve_id)
                .where(tuple_(AssetSbomFinding.import_id, AssetSbomFinding.cve_id).in_(pairs))
                .distinct()
            )
            for import_id, _ in found:
                counts[asset_by_import[import_id]]["unknown"] -= 1
    return counts


def asset_cves(asset_ids: list[str]):
    """Yield each asset/CVE once, streaming source records and merging manual entries."""
    manual = manual_cve_ids(asset_ids)
    query = (
        select(AssetSbomImport.asset_id, AssetSbomFinding.cve_id, AssetSbomFinding.details)
        .join(AssetSbomFinding, AssetSbomFinding.import_id == AssetSbomImport.id)
        .where(AssetSbomImport.asset_id.in_(asset_ids), AssetSbomFinding.cve_id != "")
        .order_by(AssetSbomImport.asset_id, AssetSbomFinding.cve_id)
        .execution_options(yield_per=200)
    )
    for (asset_id, cve_id), findings in groupby(db.session.execute(query), key=lambda row: (row[0], row[1])):
        assert asset_id is not None  # The asset-ID filter excludes unconfirmed previews.
        entry = imported_cve(cve_id, findings)
        entry.manual = cve_id in manual[asset_id]
        manual[asset_id].discard(cve_id)
        yield asset_id, entry
    for asset_id, values in manual.items():
        for cve_id in sorted(values):
            yield asset_id, AssetCve(cve_id=cve_id, manual=True)


def cve_overview(user: User, filters: AssetCveFilters) -> dict:
    query = Asset.inventory_query(user.organization, filters)
    total = Asset.get_filtered_count(query)
    page = filters.current_page(total)
    assets = db.session.scalars(
        query.options(joinedload(Asset.asset_group), selectinload(Asset.asset_tags))
        .order_by(func.lower(Asset.name), Asset.id)
        .offset((page - 1) * filters.limit)
        .limit(filters.limit)
    )
    summaries = {
        asset.id: AssetCveSummary(
            id=asset.id, name=asset.name, group_name=asset.asset_group.name, tags=sorted(tag.name for tag in asset.asset_tags)
        )
        for asset in assets
    }
    for asset_id, counts in asset_cve_counts(summaries).items():
        summaries[asset_id].counts.update(counts)
        summaries[asset_id].total = counts.total()
    return {
        "items": [summary.model_dump() for summary in summaries.values()],
        "total_count": total,
        "page": page,
        "limit": filters.limit,
        **Asset.inventory_filter_choices(user.organization),
    }


def cve_list(user: User, asset_id: str, filters: AssetCveFilters) -> tuple[dict, int]:
    asset = db.session.scalar(Asset.accessible_query(user.organization).where(Asset.id == asset_id))
    if not asset:
        return {"error": "Asset not found."}, 404
    entries = sorted(
        (
            entry
            for _, entry in asset_cves([asset.id])
            if (not filters.severity or entry.severity == filters.severity) and filters.search.casefold() in entry.cve_id.casefold()
        ),
        key=lambda entry: (CVE_SEVERITIES.index(entry.severity), -(entry.score or 0), entry.cve_id),
    )
    total = len(entries)
    page = filters.current_page(total)
    return {
        "asset_id": asset.id,
        "asset_name": asset.name,
        "items": [entry.model_dump() for entry in entries[(page - 1) * filters.limit : page * filters.limit]],
        "total_count": total,
        "page": page,
        "limit": filters.limit,
    }, 200
