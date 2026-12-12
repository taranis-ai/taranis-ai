"""Read current imported findings and their associations with existing CVE tags."""

import json
from dataclasses import dataclass
from datetime import datetime
from math import isfinite

from models.cti import IOC_TYPE_ALIASES, IOC_VALUE_PUNCTUATION
from sqlalchemy import Select, func, select
from sqlalchemy.orm import selectinload

from core.managers.db_manager import db
from core.model.asset_sbom import AssetSbomComponent, AssetSbomFinding, AssetSbomImport
from core.model.news_item import NewsItem
from core.model.news_item_tag import NewsItemTag


def cve_tag_query(import_ids: list[str]):
    """Select candidate article/finding pairs. cve_tag_matches checks component triage before returning a match."""
    return (
        select(NewsItem.id, AssetSbomFinding.id)
        .select_from(NewsItemTag)
        .join(NewsItem, NewsItem.id == NewsItemTag.news_item_id)
        .join(AssetSbomFinding, AssetSbomFinding.cve_id == func.upper(func.trim(func.trim(NewsItemTag.name), IOC_VALUE_PUNCTUATION)))
        .where(
            AssetSbomFinding.import_id.in_(import_ids),
            AssetSbomFinding.cve_id != "",
            AssetSbomFinding.matching_enabled.is_(True),
            func.lower(func.trim(NewsItemTag.tag_type)).in_([alias for alias, kind in IOC_TYPE_ALIASES.items() if kind == "cve"]),
        )
    )


def finding_revisions(records: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split one finding's assessments by source time. Ties and undated records remain current."""
    if len(records) < 2:
        return records, []
    revisions = []
    latest = {}
    for record in records:
        source = record.get("source") or {}
        reference = record.get("bom-ref") or source.get("url")
        stamp = (record.get("analysis") or {}).get("lastUpdated") or record.get("updated")
        key = None
        when = None
        if (source.get("name") or source.get("url")) and isinstance(reference, str) and reference and isinstance(stamp, str):
            try:
                when = datetime.fromisoformat(stamp)
            except ValueError:
                pass
            if when and when.tzinfo:
                affects = tuple(sorted(json.dumps(item, sort_keys=True) for item in record.get("affects", [])))
                key = (source.get("name"), source.get("url"), reference, affects)
                latest[key] = max(when, latest.get(key, when))
        revisions.append((record, key, when))
    current, previous = [], []
    for record, key, when in revisions:
        if key is not None and when != latest[key]:
            previous.append(record)
        else:
            current.append(record)
    return current, previous


def record_is_active(record: dict) -> bool:
    return (record.get("analysis") or {}).get("state") not in ("not_affected", "false_positive", "resolved", "resolved_with_pedigree")


def active_records(records: list[dict]) -> list[dict]:
    current, _ = finding_revisions(records)
    return [record for record in current if record_is_active(record)]


def finding_response(finding: AssetSbomFinding, record: AssetSbomImport, asset_name: str) -> dict:
    current, previous = finding_revisions(finding.details["records"])
    return {
        "id": finding.id,
        "asset_id": record.asset_id,
        "asset_name": asset_name,
        "identifier": finding.identifier,
        "matching_enabled": finding.matching_enabled,
        "imported_at": record.serialize_datetime(record.confirmed or record.created),
        "records": current,
        "previous_records": previous,
        "unresolved_references": finding.details.get("unresolved_references", []),
        "component_references": {o["reference"]: c.id for c in finding.components for o in c.inventory["occurrences"]},
        "components": [
            {"id": c.id, "name": c.inventory["name"], "version": c.inventory["version"], "purl": c.inventory.get("purl", "")}
            for c in sorted(finding.components, key=lambda c: (c.inventory["name"], c.inventory["version"], c.id))
        ],
    }


def valid_cvss_rating(rating: dict) -> dict | None:
    """Accept finite CVSS scores, preserving the declared or vector-derived method."""
    method = rating.get("method", "")
    vector = rating.get("vector", "")
    if not method:
        method = next(
            (m for prefix, m in (("CVSS:4.0/", "CVSSv4"), ("CVSS:3.1/", "CVSSv31"), ("CVSS:3.0/", "CVSSv3")) if vector.startswith(prefix)),
            "",
        )
    if method not in ("CVSSv2", "CVSSv3", "CVSSv31", "CVSSv4") or isinstance(rating.get("score"), bool):
        return None
    try:
        score = float(rating["score"])
    except (KeyError, TypeError, ValueError):
        return None
    return {"score": score, "method": method, "vector": vector} if isfinite(score) and 0 <= score <= 10 else None


@dataclass
class CveTagMatch:
    finding_id: str
    cve_id: str
    import_id: str
    components: list[AssetSbomComponent]
    ratings: list[dict]


def cve_tag_match(finding: AssetSbomFinding) -> CveTagMatch | None:
    """Keep only installed components and ratings supported by a current active record."""
    references = {o["reference"]: c.id for c in finding.components for o in c.inventory["occurrences"]}
    for ref in finding.details.get("unresolved_references", []):
        references.pop(ref, None)
    active_ids = set()
    ratings = []
    for record in active_records(finding.details["records"]):
        component_ids = sorted({references[a["ref"]] for a in record.get("affects", []) if a["ref"] in references})
        if not component_ids:
            continue
        active_ids.update(component_ids)
        for rating in record.get("ratings", []):
            if validated := valid_cvss_rating(rating):
                ratings.append(
                    {
                        **validated,
                        "source": rating.get("source") or record.get("source") or {},
                        "component_ids": component_ids,
                    }
                )
    if not active_ids:
        return None
    return CveTagMatch(finding.id, finding.cve_id, finding.import_id, [c for c in finding.components if c.id in active_ids], ratings)


def cve_tag_matches(query: Select, user, matches=None):
    from core.service.asset_intelligence import article_visible

    # Tags and source records can repeat. Transfer each article and finding once
    # per batch, and check article access before expanding its finding links.
    if matches is None:
        matches = {}
    for pairs in db.session.execute(query.distinct().order_by(NewsItem.id, AssetSbomFinding.id)).partitions(800):
        items = db.session.scalars(
            select(NewsItem).where(NewsItem.id.in_({item for item, _ in pairs})).options(selectinload(NewsItem.attributes))
        )
        visible = {item.id: item for item in items if article_visible(item, user)}
        # A popular advisory can recur across story pages within this read.
        if len(matches) > 800:
            matches.clear()
        finding_ids = {fid for item, fid in pairs if item in visible and fid not in matches}
        findings = db.session.scalars(
            select(AssetSbomFinding).where(AssetSbomFinding.id.in_(finding_ids)).options(selectinload(AssetSbomFinding.components))
        )
        matches.update((finding.id, cve_tag_match(finding)) for finding in findings)
        for item, fid in pairs:
            if item in visible and (match := matches.get(fid)):
                yield visible[item], match
