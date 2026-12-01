"""Project observed services against the current inventory and its source-specific findings."""

from collections import defaultdict
from collections.abc import Iterable
from itertools import groupby

from models.asset import AssetPagination, TacticalAsset, TacticalOverview
from models.sbom import SBOM_PAGE_SIZE
from packageurl import PackageURL
from sqlalchemy import and_, func, or_, select, tuple_

from core.managers.db_manager import db
from core.model.asset import Asset
from core.model.asset_sbom import AssetSbomFinding, AssetSbomFindingComponent, AssetSbomImport, DiscoveryAsset, DiscoveryObservation
from core.model.user import User
from core.service.asset_discovery import contradicts_image
from core.service.asset_findings import finding_revisions
from core.service.asset_sbom import SbomImportError, current_import
from core.service.asset_sbom_evidence import supplement_hashes


def component_link(component):
    return {"name": component.inventory["name"], "version": component.inventory["version"], "page": 1 + component.position // SBOM_PAGE_SIZE}


def host_provider(owner, packages):
    distro = owner["distribution"]
    if not (distro.get("id") and distro.get("version_id")):
        return None
    name = owner["name"].split(":")[0]
    matches = []
    for component in packages[name]:
        inventory = component.inventory
        if not inventory.get("purl") or inventory["version"] != owner["version"]:
            continue
        package = PackageURL.from_string(inventory["purl"])
        if (
            package.type == owner["ecosystem"]
            and package.name == name
            and package.version == owner["version"]
            and package.namespace == distro["id"]
            and package.qualifiers.get("arch") == owner["architecture"]
            and package.qualifiers.get("distro") in (distro["version_id"], distro["id"] + "-" + distro["version_id"])
        ):
            matches.append(component)
    return matches[0] if len(matches) == 1 else None


def image_provider(process, image, by_purl):
    executable = process.get("executable") or ""
    digest = process.get("executable_evidence") or {}
    if (
        not image
        or not executable.startswith("/")
        or executable.endswith(" (deleted)")
        or digest.get("status") != "complete"
        or not digest.get("sha256")
    ):
        return None
    identities = {
        (file["purl"], file["version"])
        for file in process.get("candidates", [])
        if file["file_path"] == executable and file["file_sha256"] == digest["sha256"] and file["image_id"] == image
    }
    if len(identities) != 1:
        return None
    matches = by_purl[next(iter(identities))]
    return matches[0] if len(matches) == 1 else None


def service_history(captures: Iterable[DiscoveryObservation]):
    """Pair newest-first captures with the services they contribute to the current view."""
    seen = set()
    active = True
    for capture in captures:
        services = []
        if active:
            for service in capture.evidence["services"]:
                if service["key"] not in seen:
                    services.append(service)
                    seen.add(service["key"])
            active = not capture.evidence["complete"]
        yield capture, services


def tactical_overview(user: User, paging: AssetPagination) -> TacticalOverview:
    query = (
        Asset.accessible_query(user.organization)
        .outerjoin(DiscoveryAsset, and_(DiscoveryAsset.asset_id == Asset.id, DiscoveryAsset.organization_id == user.organization.id))
        .outerjoin(AssetSbomImport, AssetSbomImport.asset_id == Asset.id)
        .where(or_(DiscoveryAsset.key.is_not(None), AssetSbomImport.id.is_not(None)))
        .with_only_columns(Asset.id, Asset.name, DiscoveryAsset.source, DiscoveryAsset.key, DiscoveryAsset.host, AssetSbomImport.id)
    )
    total = Asset.get_filtered_count(query)
    page = paging.current_page(total)
    rows = db.session.execute(
        query.order_by(func.lower(func.coalesce(DiscoveryAsset.host, Asset.name)), DiscoveryAsset.key, Asset.id, DiscoveryAsset.source)
        .offset((page - 1) * paging.limit)
        .limit(paging.limit)
    )
    items = []
    by_binding = {}
    for asset_id, name, source, scope, host, inventory_id in rows:
        item = TacticalAsset(id=asset_id, name=name, scope=scope, host=host, source=source, has_sbom=inventory_id is not None)
        items.append(item)
        if source is not None:
            by_binding[asset_id, source] = item

    if by_binding:
        # Keep historical process payloads in the database once a complete capture supersedes them.
        bindings = tuple_(DiscoveryObservation.asset_id, DiscoveryObservation.source)
        latest_complete = (
            select(
                DiscoveryObservation.asset_id, DiscoveryObservation.source, func.max(DiscoveryObservation.observed_at).label("observed_at")
            )
            .where(bindings.in_(list(by_binding)), DiscoveryObservation.evidence["complete"].as_boolean())
            .group_by(DiscoveryObservation.asset_id, DiscoveryObservation.source)
            .subquery()
        )
        captures = db.session.scalars(
            select(DiscoveryObservation)
            .outerjoin(latest_complete, bindings == tuple_(latest_complete.c.asset_id, latest_complete.c.source))
            .where(
                bindings.in_(list(by_binding)),
                or_(latest_complete.c.observed_at.is_(None), DiscoveryObservation.observed_at >= latest_complete.c.observed_at),
            )
            .order_by(
                DiscoveryObservation.asset_id,
                DiscoveryObservation.source,
                DiscoveryObservation.observed_at.desc(),
                DiscoveryObservation.digest,
            )
            .execution_options(yield_per=10)
        )
        for key, history in groupby(captures, key=lambda c: (c.asset_id, c.source)):
            item = by_binding[key]
            for capture, services in service_history(history):
                item.service_count += len(services)
                for service in services[: 5 - len(item.services)]:
                    item.services.append(f"{service['name']} {service['version']}".rstrip())
                if capture.evidence["complete"]:
                    break
    return TacticalOverview(items=items, total_count=total, page=page, limit=paging.limit)


def provider_findings(import_id: str, provider_refs: dict[str, str]) -> list[dict]:
    provider_ids = set(provider_refs.values())
    query = (
        select(AssetSbomFinding.cve_id, AssetSbomFinding.details)
        .where(
            AssetSbomFinding.import_id == import_id,
            AssetSbomFinding.cve_id != "",
            AssetSbomFinding.id.in_(
                select(AssetSbomFindingComponent.finding_id).where(AssetSbomFindingComponent.component_id.in_(provider_ids))
            ),
        )
        .order_by(AssetSbomFinding.cve_id)
    )
    findings = []
    for cve, details in db.session.execute(query):
        # A second source can report the same CVE against a different package.
        unresolved = set(details.get("unresolved_references", []))
        records, component_references = [], {}
        for record in details["records"]:
            affected = {a["ref"] for a in record.get("affects", []) if a["ref"] in provider_refs} - unresolved
            if affected:
                records.append(record)
                component_references.update({ref: provider_refs[ref] for ref in affected})
        if records:
            current, previous = finding_revisions(records)
            findings.append({"cve": cve, "records": current, "previous_records": previous, "component_references": component_references})
    return findings


def asset_services(asset_id: str, user: User):
    if Asset.get_for_api(asset_id, user.organization)[1] != 200:
        raise SbomImportError("Asset not found.", 404)
    bindings = db.session.scalars(db.select(DiscoveryAsset).filter_by(asset_id=asset_id, organization_id=user.organization.id)).all()
    snapshot = current_import(asset_id)
    packages = defaultdict(list)
    by_purl = defaultdict(list)
    if snapshot:
        for component in snapshot.components:
            packages[component.inventory["name"]].append(component)
            if component.inventory["purl"]:
                by_purl[component.inventory["purl"], component.inventory["version"]].append(component)
    services, running, history = [], [], []
    for binding in bindings:
        supplements = (
            supplement_hashes(snapshot, binding.source, binding.organization_id)
            if snapshot and snapshot.summary.get("has_supplemental_findings")
            else set()
        )
        captures = db.session.scalars(
            db.select(DiscoveryObservation)
            .filter_by(asset_id=asset_id, source=binding.source)
            .order_by(DiscoveryObservation.observed_at.desc(), DiscoveryObservation.digest)
        ).all()
        parent = (
            db.session.get(DiscoveryAsset, (binding.organization_id, binding.source, binding.host)) if binding.host != binding.key else None
        )
        parent_id = parent.asset_id if parent and Asset.get_for_api(parent.asset_id, user.organization)[1] == 200 else None
        for capture, current_services in service_history(captures):
            evidence = capture.evidence
            digest = evidence.get("source_sha256")
            image = snapshot and snapshot.summary.get("image_id") and snapshot.summary["image_id"] == evidence.get("image_id")
            basis = None
            if digest and snapshot and not contradicts_image(snapshot.summary.get("image_id"), evidence):
                if digest == snapshot.sha256:
                    basis = "exact snapshot"
                elif digest in supplements:
                    basis = "supplement to exact snapshot"
            elif not digest and image:
                basis = "image inventory"
            if (
                not basis
                and snapshot
                and binding.host == binding.key
                and not evidence.get("source_sha256")
                and binding.link.get("sha256") == snapshot.sha256
            ):
                basis = "asset binding"
            history.append(
                {
                    "source": binding.source,
                    "scope": binding.key,
                    "host": binding.host,
                    "parent_asset_id": parent_id,
                    "observed_at": capture.observed_at,
                    "digest": capture.digest,
                    "source_sha256": digest,
                    "basis": basis,
                    "complete": evidence["complete"],
                }
            )
            for process in evidence["processes"]:
                running.append({"name": process["name"], "executable": process.get("executable"), "observed_at": capture.observed_at})
            for service in current_services:
                candidates, providers = {}, {}
                for process in service["processes"]:
                    if not basis:
                        continue
                    for name in process["packages"]:
                        for component in packages[name]:
                            candidates[component.id] = component_link(component)
                    if binding.host == binding.key:
                        verified = [host_provider(owner, packages) for owner in process["package_details"]]
                    else:
                        verified = [image_provider(process, evidence["image_id"] if image else None, by_purl)]
                    providers.update({c.id: c for c in verified if c})
                provider_refs = {o["reference"]: c.id for c in providers.values() for o in c.inventory["occurrences"] if o["reference"]}
                assessed = snapshot and snapshot.summary.get("vulnerabilities_supplied")
                findings = (
                    provider_findings(snapshot.id, provider_refs)
                    if snapshot and (assessed or snapshot.summary.get("has_supplemental_findings")) and provider_refs
                    else []
                )
                services.append(
                    {
                        **service,
                        "scope": binding.key,
                        "observed_at": capture.observed_at,
                        "basis": basis,
                        "providers": {k: component_link(v) for k, v in providers.items()},
                        "candidates": {k: v for k, v in candidates.items() if k not in providers},
                        "findings": findings,
                        "provider_cve_count": len(findings) if findings or (assessed and provider_refs) else None,
                    }
                )
    return {
        "asset_id": asset_id,
        "services": services,
        "processes": running,
        "captures": history,
        "snapshot": (
            {
                "sha256": snapshot.sha256,
                "generated_at": snapshot.summary["generated_at"],
                "components": snapshot.summary["component_count"],
                "assessed": snapshot.summary["vulnerabilities_supplied"],
                "has_supplemental_findings": snapshot.summary.get("has_supplemental_findings", False),
            }
            if snapshot
            else None
        ),
    }
