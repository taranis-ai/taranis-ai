"""Normalize CycloneDX software inventory without treating file records as packages."""

import json
import re
from collections.abc import Iterable
from functools import lru_cache
from typing import Any, Literal

from cpe.cpe2_3_fs import CPE2_3_FS
from cpe.cpe2_3_uri import CPE2_3_URI
from packageurl import PackageURL
from pydantic import BaseModel, Field

from models.sbom import MAX_COMPONENTS, ParsedSbom, SbomComponent, SbomOccurrence, SbomSummary, component_identity


MAX_NESTING = 64


class SbomValidationError(ValueError):
    """Messages are curated for display to the importing analyst."""

    def __init__(self, public_message: str):
        super().__init__(public_message)
        self.public_message = public_message


class CycloneDxProperty(BaseModel):
    name: str
    value: str


class CycloneDxOccurrence(BaseModel):
    reference: str = Field(default="", alias="bom-ref")
    location: str


class CycloneDxEvidence(BaseModel):
    occurrences: list[CycloneDxOccurrence] = Field(default_factory=list)


class CycloneDxComponent(BaseModel):
    type: Literal[
        "application",
        "framework",
        "library",
        "container",
        "platform",
        "operating-system",
        "device",
        "device-driver",
        "firmware",
        "file",
        "machine-learning-model",
        "data",
        "cryptographic-asset",
    ]
    name: str = Field(min_length=1)
    version: str = ""
    reference: str = Field(default="", alias="bom-ref")
    group: str = ""
    purl: str = ""
    cpe: str = ""
    supplier: dict[str, Any] = Field(default_factory=dict)
    publisher: str = ""
    properties: list[CycloneDxProperty] = Field(default_factory=list)
    evidence: CycloneDxEvidence = Field(default_factory=CycloneDxEvidence)


class CycloneDxDocument(BaseModel):
    bomFormat: Literal["CycloneDX"]
    specVersion: Literal["1.5", "1.6", "1.7"]
    version: int = Field(default=1, ge=1, strict=True)
    serialNumber: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)
    components: list[dict[str, Any]] = Field(default_factory=list)
    externalReferences: list[dict[str, Any]] = Field(default_factory=list)


class CycloneDxSource(BaseModel):
    name: str = ""
    url: str = ""


@lru_cache(maxsize=32768)
def cpe_bindings(value: str) -> frozenset[str]:
    """Keep the supplied identifier and its equivalent formatted-string and URI bindings."""
    try:
        if value.startswith("cpe:2.3:"):
            parsed = CPE2_3_FS(value)
        elif value.startswith("cpe:/"):
            parsed = CPE2_3_URI(value)
        else:
            return frozenset()
        return frozenset((value, parsed.as_fs(), parsed.as_uri_2_3()))
    except (ValueError, NotImplementedError):
        return frozenset()


def cpe_lookup_values(values: Iterable[str]) -> set[str]:
    """Legacy report and asset values can also be exact, non-standard identifiers."""
    return {binding.lower() for value in values if value for binding in cpe_bindings(value) or (value,)}


def _component_inventory(component: CycloneDxComponent) -> tuple[tuple, SbomComponent]:
    cpes = {p.value.strip() for p in component.properties if p.name == "syft:cpe23" and p.value.strip()}
    if component.cpe.strip():
        cpes.add(component.cpe.strip())
    purl = component.purl
    if purl:
        try:
            purl = PackageURL.from_string(purl).to_string()
        except ValueError:
            raise SbomValidationError("A component has an invalid package URL. Correct the SBOM and upload it again.") from None
    suppliers = sorted({s for s in (component.supplier.get("name"), component.publisher) if isinstance(s, str) and s})
    locations = {p.value for p in component.properties if p.name.startswith("syft:location:") and p.name.endswith(":path")}
    occurrences = [
        SbomOccurrence(reference=component.reference, occurrence_reference=occ.reference, locations=[occ.location])
        for occ in component.evidence.occurrences
    ]
    extra_locations = sorted(locations.difference(occ.location for occ in component.evidence.occurrences))
    if not occurrences or extra_locations:
        occurrences.append(SbomOccurrence(reference=component.reference, locations=extra_locations))
    item = SbomComponent(
        name=component.name,
        version=component.version,
        type=component.type,
        group=component.group,
        purl=purl,
        suppliers=suppliers,
        cpes=sorted(cpe for cpe in cpes if cpe_bindings(cpe)),
        invalid_cpes=sorted(cpe for cpe in cpes if not cpe_bindings(cpe)),
        occurrences=occurrences,
    )
    return component_identity(item.model_dump()), item


def parse_sbom(raw: bytes) -> ParsedSbom:
    try:
        document = CycloneDxDocument.model_validate(json.loads(raw))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise SbomValidationError("Upload valid CycloneDX JSON version 1.5, 1.6, or 1.7 with a positive document version.") from None

    groups: dict[tuple, SbomComponent] = {}
    references: set[str] = set()
    software_records = excluded_files = total = 0
    pending = [(item, 0) for item in reversed(document.components)]
    root = document.metadata.get("component")
    if root is not None and not isinstance(root, dict):
        raise SbomValidationError("The SBOM metadata component must be an object.")
    if isinstance(root, dict):
        pending.append((root, 0))
    while pending:
        raw_component, depth = pending.pop()
        total += 1
        if total > MAX_COMPONENTS or depth > MAX_NESTING:
            raise SbomValidationError("The SBOM exceeds the limit of 100,000 component records or 64 nesting levels.")
        try:
            component = CycloneDxComponent.model_validate(raw_component)
            children = raw_component.get("components", [])
            if not isinstance(children, list) or any(not isinstance(child, dict) for child in children):
                raise ValueError
        except (ValueError, AttributeError):
            raise SbomValidationError("Each SBOM component must have a supported type, a name, and correctly typed metadata.") from None
        pending.extend((child, depth + 1) for child in reversed(children))
        if component.reference:
            if component.reference in references:
                raise SbomValidationError("The SBOM contains duplicate component references. Regenerate it with unique bom-ref values.")
            references.add(component.reference)
        if component.type == "file":
            # The metadata root is a scan target, not an inventory file.
            excluded_files += raw_component is not root
            continue
        software_records += 1
        identity, item = _component_inventory(component)
        if existing := groups.get(identity):
            existing.occurrences.extend(item.occurrences)
            existing.cpes.extend(item.cpes)
            existing.invalid_cpes.extend(item.invalid_cpes)
            existing.suppliers.extend(item.suppliers)
        else:
            groups[identity] = item
    components = sorted(groups.values(), key=lambda c: (c.name.casefold(), c.version, c.purl, c.type))
    for group in components:
        group.cpes = sorted(set(group.cpes))
        group.invalid_cpes = sorted(set(group.invalid_cpes))
        group.suppliers = sorted(set(group.suppliers))
    with_cpes = sum(bool(c.cpes) for c in components)
    if not with_cpes:
        raise SbomValidationError(
            "No valid CPEs were found on software components. Export an SBOM containing CPE 2.3 or CPE URI identifiers."
        )
    try:
        subject_refs = root.get("externalReferences", []) if root else []
        document_refs = document.externalReferences
        # CycloneDX external references normally belong to the subject component.
        metadata_refs = document.metadata.get("externalReferences", [])
        if any(not isinstance(refs, list) for refs in (subject_refs, metadata_refs)):
            raise ValueError
        external_references = subject_refs + metadata_refs + document_refs
        for reference in external_references:
            CycloneDxSource.model_validate(reference)
        tools = document.metadata.get("tools", {})
        if not isinstance(tools, (dict, list)):
            raise TypeError
    except (ValueError, TypeError):
        raise SbomValidationError("The SBOM exporter tools and external references must contain correctly typed metadata.") from None
    source_name = str(root.get("name") or "") if root else ""
    name_parts = re.split(r"\s+/\s+", source_name.strip(), maxsplit=1)
    suggested_name = name_parts[1].strip() if len(name_parts) == 2 and all(part.strip() for part in name_parts) else source_name.strip()
    summary = SbomSummary(
        spec_version=document.specVersion,
        serial_number=document.serialNumber,
        document_version=document.version,
        generated_at=str(document.metadata.get("timestamp") or ""),
        suggested_name=suggested_name,
        source_name=source_name,
        software_records=software_records,
        excluded_files=excluded_files,
        component_count=len(components),
        components_with_cpes=with_cpes,
        invalid_cpe_count=sum(len(c.invalid_cpes) for c in components),
        description=str(root.get("description") or "") if root else "",
        tools=tools,
        external_references=external_references,
    )
    return ParsedSbom(summary=summary, components=components)
