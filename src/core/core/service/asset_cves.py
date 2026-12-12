"""Read CVEs from current inventories and manual asset observables only."""

import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from functools import lru_cache
from itertools import batched, groupby, islice
from operator import itemgetter

from models.asset_cve import COMPONENT_CVE_PREVIEW_SIZE, CVE_SEVERITIES, AssetCve, AssetCveFilters, AssetCveSummary, CveSeverity
from models.cti import normalize_ioc_value
from sqlalchemy import func, select, tuple_
from sqlalchemy.orm import joinedload, selectinload

from core.managers.db_manager import db
from core.model.asset import Asset, AssetObservable
from core.model.asset_sbom import AssetSbomComponent, AssetSbomFinding, AssetSbomFindingComponent, AssetSbomImport
from core.model.user import User
from core.service.asset_findings import active_records, valid_cvss_rating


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


def imported_cves(findings):
    """Yield distinct active CVEs from findings ordered by CVE ID."""
    records = ((finding.cve_id, record) for finding in findings if finding.cve_id for record in active_records(finding.details["records"]))
    for cve_id, group in groupby(records, key=itemgetter(0)):
        yield summarize_cve(cve_id, (record for _, record in group))


def summarize_cve(cve_id, records):
    score, reported, sources = None, set(), set()
    for record in records:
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


def component_cves(components: Sequence[AssetSbomComponent], *, preview=False):
    """Summarize active records naming an exact occurrence in this installation."""
    references = {c.id: {o["reference"] for o in c.inventory["occurrences"]} for c in components}
    links = AssetSbomFindingComponent
    query = (
        select(links.component_id, AssetSbomFinding.cve_id, AssetSbomFinding.id)
        .join(AssetSbomFinding, AssetSbomFinding.id == links.finding_id)
        .where(links.component_id.in_(references), AssetSbomFinding.cve_id != "")
        .order_by(links.component_id, AssetSbomFinding.cve_id)
    )
    candidates = defaultdict(list)
    for (component_id, cve), rows in groupby(db.session.execute(query), key=itemgetter(0, 1)):
        candidates[component_id].append((cve, [row.id for row in rows]))

    # Fetch assessment JSON only for CVEs still needed on this page. Inactive
    # or unresolved records may require looking beyond the first candidate batch.
    result = defaultdict(list)
    remaining = {key: iter(values) for key, values in candidates.items()}
    while remaining:
        batches = {key: list(islice(values, 8 if preview else 256)) for key, values in remaining.items()}
        ids = {fid for batch in batches.values() for _, findings in batch for fid in findings}
        details = {}
        for chunk in batched(ids, 400):
            details.update(
                db.session.execute(select(AssetSbomFinding.id, AssetSbomFinding.details).where(AssetSbomFinding.id.in_(chunk))).all()
            )
        for component_id, batch in batches.items():
            for cve, findings in batch:
                records = []
                for fid in findings:
                    if (finding := details.get(fid)) is None:
                        continue
                    resolved = references[component_id].difference(finding.get("unresolved_references", []))
                    records.extend(
                        record
                        for record in active_records(finding["records"])
                        if any(a["ref"] in resolved for a in record.get("affects", []))
                    )
                if records:
                    result[component_id].append(summarize_cve(cve, records))
                    if preview and len(result[component_id]) > COMPONENT_CVE_PREVIEW_SIZE:
                        break
            if not batch or (preview and len(result[component_id]) > COMPONENT_CVE_PREVIEW_SIZE):
                del remaining[component_id]
    return result


def snapshot_cve_counts(findings):
    return dict(Counter(entry.severity for entry in imported_cves(findings)))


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
    """Combine active inventory counts with manual CVEs that have no active imported record."""
    counts = defaultdict(Counter)
    for batch in batched(asset_ids, 400):
        asset_by_import = {}
        for asset_id, import_id, stored in db.session.execute(
            select(AssetSbomImport.asset_id, AssetSbomImport.id, AssetSbomImport.summary["active_cve_severities"]).where(
                AssetSbomImport.asset_id.in_(batch)
            )
        ):
            assert asset_id is not None  # Only confirmed snapshots match the asset IDs.
            asset_by_import[import_id] = asset_id
            counts[asset_id].update(stored if stored is not None else legacy_snapshot_cve_counts(import_id))
        manual = manual_cve_ids(batch)
        candidates = ((import_id, cve) for import_id, asset_id in asset_by_import.items() for cve in manual.get(asset_id, ()))
        overlaps = defaultdict(set)
        for pairs in batched(candidates, 400):
            found = db.session.execute(
                select(AssetSbomFinding.import_id, AssetSbomFinding.cve_id, AssetSbomFinding.details).where(
                    tuple_(AssetSbomFinding.import_id, AssetSbomFinding.cve_id).in_(pairs)
                )
            )
            for import_id, cve_id, details in found:
                if active_records(details["records"]):
                    overlaps[asset_by_import[import_id]].add(cve_id)
        for asset_id, values in manual.items():
            counts[asset_id]["unknown"] += len(values - overlaps[asset_id])
    return counts


def asset_cves(asset_id: str):
    """Yield the asset's distinct CVEs, retaining both imported and manual provenance."""
    manual = manual_cve_ids([asset_id])[asset_id]
    query = (
        select(AssetSbomFinding.cve_id, AssetSbomFinding.details)
        .join(AssetSbomImport)
        .where(AssetSbomImport.asset_id == asset_id, AssetSbomFinding.cve_id != "")
        .order_by(AssetSbomFinding.cve_id)
        .execution_options(yield_per=200)
    )
    for entry in imported_cves(db.session.execute(query)):
        entry.manual = entry.cve_id in manual
        manual.discard(entry.cve_id)
        yield entry
    for cve_id in manual:
        yield AssetCve(cve_id=cve_id, manual=True)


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
    component = None
    if filters.component_id:
        component = db.session.scalar(
            select(AssetSbomComponent)
            .join(AssetSbomImport)
            .where(AssetSbomImport.asset_id == asset.id, AssetSbomComponent.id == filters.component_id)
        )
        if component is None:
            return {"error": "Component unavailable."}, 404
        candidates = component_cves([component])[component.id]
    else:
        candidates = asset_cves(asset.id)
    entries = sorted(
        (
            entry
            for entry in candidates
            if (not filters.severity or entry.severity == filters.severity) and filters.search.casefold() in entry.cve_id.casefold()
        ),
        key=lambda entry: (CVE_SEVERITIES.index(entry.severity), -(entry.score or 0), entry.cve_id),
    )
    total = len(entries)
    page = filters.current_page(total)
    return {
        "asset_id": asset.id,
        "asset_name": asset.name,
        "component_name": component.inventory["name"] if component else None,
        "items": [entry.model_dump() for entry in entries[(page - 1) * filters.limit : page * filters.limit]],
        "total_count": total,
        "page": page,
        "limit": filters.limit,
    }, 200
