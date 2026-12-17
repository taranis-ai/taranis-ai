"""Attach source findings to the installed components of one SHA-256-identified inventory."""

import json
import re

from models.sbom import component_identity, finding_identity
from sqlalchemy import distinct, func, select

from core.managers.db_manager import db
from core.model.asset_sbom import AssetSbomFinding, AssetSbomFindingComponent, AssetSbomImport, AssetSbomUpload, DiscoveryImport
from core.service.asset_cves import snapshot_cve_counts
from core.service.asset_sbom import SbomImportError


def verified_supplements(source: str, organization_id: str):
    return (
        select(AssetSbomUpload.sha256)
        .join(DiscoveryImport, DiscoveryImport.upload_id == AssetSbomUpload.id)
        .join(AssetSbomImport, AssetSbomImport.id == AssetSbomUpload.import_id)
        .where(
            DiscoveryImport.source == source,
            AssetSbomUpload.organization_id == organization_id,
            DiscoveryImport.result["base_inventory_sha256"].as_string() == AssetSbomImport.sha256,
        )
    )


def supplement_hashes(snapshot: AssetSbomImport, source: str, organization_id: str) -> set[str]:
    return set(db.session.scalars(verified_supplements(source, organization_id).where(AssetSbomImport.id == snapshot.id)))


def attach_findings(snapshot: AssetSbomImport, supplement: AssetSbomImport) -> None:
    if snapshot.sha256 != supplement.summary["base_inventory_sha256"]:
        raise SbomImportError("The original inventory has changed. Upload findings for its current SHA-256.", 409)
    by_reference = {}
    legacy = snapshot.summary.get("parser_version", 0) < 3
    for component in snapshot.components:
        for occurrence in component.inventory["occurrences"]:
            ref = occurrence["reference"]
            # Early inventories generated record numbers for entries with no CycloneDX bom-ref.
            if ref and not (legacy and re.fullmatch(r"record:[0-9]+", ref)):
                by_reference[ref] = component
    for component in supplement.components:
        for occurrence in component.inventory["occurrences"]:
            installed = by_reference.get(occurrence["reference"])
            if installed and component_identity(installed.inventory) != component_identity(component.inventory):
                raise SbomImportError("A component reference in the supplement identifies different installed software.", 409)

    def key(finding):
        return finding_identity(finding.identifier, finding.cve_id, finding.details["records"][0].get("source", {}))

    existing = {key(f): f for f in snapshot.findings}
    for incoming in supplement.findings:
        finding = existing.get(key(incoming))
        if finding is None:
            finding = AssetSbomFinding()
            finding.identifier, finding.cve_id = incoming.identifier, incoming.cve_id
            finding.matching_enabled = bool(incoming.cve_id)
            finding.details = {"records": []}
            snapshot.findings.append(finding)
        records = {json.dumps(record, sort_keys=True): record for record in finding.details["records"] + incoming.details["records"]}
        affected = {a["ref"] for record in records.values() for a in record.get("affects", [])}
        finding.details = {"records": list(records.values()), "unresolved_references": sorted(affected - by_reference.keys())}
        finding.components = list({by_reference[ref].id: by_reference[ref] for ref in affected & by_reference.keys()}.values())

    db.session.flush()
    affected_count = db.session.scalar(
        select(func.count(distinct(AssetSbomFindingComponent.component_id)))
        .join(AssetSbomFinding, AssetSbomFinding.id == AssetSbomFindingComponent.finding_id)
        .where(AssetSbomFinding.import_id == snapshot.id)
    )
    snapshot.summary = {
        **snapshot.summary,
        "has_supplemental_findings": True,
        "active_cve_severities": snapshot_cve_counts(sorted(snapshot.findings, key=lambda f: f.cve_id)),
        "finding_count": len(snapshot.findings),
        "cve_count": sum(bool(f.cve_id) for f in snapshot.findings),
        "unresolved_reference_count": sum(len(f.details.get("unresolved_references", [])) for f in snapshot.findings),
        "affected_component_count": affected_count,
    }
