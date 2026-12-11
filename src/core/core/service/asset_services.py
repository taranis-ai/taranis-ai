"""Project observed services against the current inventory and its source-specific findings."""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from itertools import groupby

from models.asset import AssetPagination, ServiceSummary, TacticalAsset, TacticalOverview
from models.sbom import SBOM_PAGE_SIZE
from packageurl import PackageURL
from sqlalchemy import and_, func, or_, select, tuple_

from core.managers.db_manager import db
from core.model.asset import Asset
from core.model.asset_sbom import (
    AssetSbomFinding,
    AssetSbomFindingComponent,
    AssetSbomImport,
    DiscoveryAsset,
    DiscoveryDojoProduct,
    DiscoveryObservation,
)
from core.model.user import User
from core.service.asset_cves import asset_cve_counts
from core.service.asset_discovery import contradicts_image
from core.service.asset_findings import finding_revisions, record_is_active
from core.service.asset_sbom import SbomImportError, current_import
from core.service.asset_sbom_evidence import supplement_hashes


def component_link(component):
    return {"name": component.inventory["name"], "version": component.inventory["version"], "page": 1 + component.position // SBOM_PAGE_SIZE}


def host_provider(process, packages):
    owners = process["package_details"]
    if len(owners) != 1:
        return None
    if (process.get("executable_evidence") or {}).get("status") == "changed" or (process.get("executable") or "").endswith(" (deleted)"):
        return None
    owner = owners[0]
    name = owner["name"].split(":")[0]
    if set(process["packages"]) - {name, f"{name}:{owner['architecture']}"}:
        return None
    distro = owner["distribution"]
    if not (distro.get("id") and distro.get("version_id")):
        return None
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
    runtime = {}
    active = True
    for capture in captures:
        services = []
        # A partial refresh can still establish that the previously observed container was replaced.
        for key in ("image_id", "container_id"):
            identity = capture.evidence.get(key)
            if identity and runtime.setdefault(key, identity) != identity:
                active = False
        if active:
            for service in capture.evidence["services"]:
                if service["key"] not in seen:
                    services.append(service)
                    seen.add(service["key"])
            active = not capture.evidence["complete"]
        yield capture, services


def tactical_overview(user: User, paging: AssetPagination) -> TacticalOverview:
    # One row per asset, including assets explicitly mapped to several collector sources.
    sources = (
        select(
            DiscoveryAsset.asset_id,
            DiscoveryAsset.source,
            DiscoveryAsset.key,
            DiscoveryAsset.host,
            func.row_number().over(partition_by=DiscoveryAsset.asset_id, order_by=(DiscoveryAsset.source, DiscoveryAsset.key)).label("rank"),
        )
        .where(DiscoveryAsset.organization_id == user.organization.id)
        .subquery()
    )
    query = (
        Asset.accessible_query(user.organization)
        .outerjoin(sources, and_(sources.c.asset_id == Asset.id, sources.c.rank == 1))
        .outerjoin(AssetSbomImport, AssetSbomImport.asset_id == Asset.id)
        .where(or_(sources.c.key.is_not(None), AssetSbomImport.id.is_not(None)))
        .with_only_columns(Asset.id, Asset.name, sources.c.source, sources.c.key, sources.c.host, AssetSbomImport.id)
    )
    total = Asset.get_filtered_count(query)
    page = paging.current_page(total)
    rows = db.session.execute(
        query.order_by(func.lower(func.coalesce(sources.c.host, Asset.name)), sources.c.key, Asset.id)
        .offset((page - 1) * paging.limit)
        .limit(paging.limit)
    )
    items = [
        TacticalAsset(id=asset_id, name=name, scope=scope, host=host, source=source, has_sbom=inventory_id is not None)
        for asset_id, name, source, scope, host, inventory_id in rows
    ]
    counts = asset_cve_counts(item.id for item in items)
    for item in items:
        item.cve_counts = dict(counts[item.id])
    add_observed_services(user, {item.id: item for item in items if item.source is not None})
    return TacticalOverview(items=items, total_count=total, page=page, limit=paging.limit)


def add_observed_services(user: User, observed: Mapping[str, ServiceSummary], *, published: set[str] | None = None):
    if not observed:
        return
    # Keep historical process payloads in the database once a complete capture supersedes them.
    bindings = tuple_(DiscoveryObservation.asset_id, DiscoveryObservation.source)
    visible_bindings = select(DiscoveryAsset.asset_id, DiscoveryAsset.source).where(
        DiscoveryAsset.organization_id == user.organization.id, DiscoveryAsset.asset_id.in_(list(observed))
    )
    latest_complete = (
        select(DiscoveryObservation.asset_id, DiscoveryObservation.source, func.max(DiscoveryObservation.observed_at).label("observed_at"))
        .where(bindings.in_(visible_bindings), DiscoveryObservation.evidence["complete"].as_boolean())
        .group_by(DiscoveryObservation.asset_id, DiscoveryObservation.source)
        .subquery()
    )
    captures = db.session.scalars(
        select(DiscoveryObservation)
        .outerjoin(latest_complete, bindings == tuple_(latest_complete.c.asset_id, latest_complete.c.source))
        .where(
            bindings.in_(visible_bindings),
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
    seen_by_asset = defaultdict(set)
    for (asset_id, _), history in groupby(captures, key=lambda c: (c.asset_id, c.source)):
        item = observed[asset_id]
        seen = seen_by_asset[asset_id]
        for capture, services in service_history(history):
            services = [s for s in services if s["key"] not in seen]
            seen.update(s["key"] for s in services)
            item.service_count += len(services)
            if published is not None:
                for service in services:
                    for endpoint in service["endpoints"]:
                        if endpoint["kind"] == "published":
                            address = endpoint.get("address") or "*"
                            if ":" in address:
                                address = f"[{address}]"
                            target = f" → {endpoint['container_port']}" if endpoint.get("container_port") else ""
                            published.add(f"{endpoint['protocol'].upper()} {address}:{endpoint['port']}{target}")
            for service in services[: 5 - len(item.services)]:
                item.services.append(f"{service['name']} {service['version']}".rstrip())
            if capture.evidence["complete"]:
                break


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


def capture_basis(snapshot, binding, evidence, supplements):
    if not snapshot:
        return None
    image = snapshot.summary.get("image_id")
    if digest := evidence.get("source_sha256"):
        if not contradicts_image(image, evidence):
            if digest == snapshot.sha256:
                return "exact snapshot"
            if digest in supplements:
                return "supplement to exact snapshot"
    elif image and image == evidence.get("image_id"):
        return "image inventory"
    elif binding.host == binding.key and binding.link.get("sha256") == snapshot.sha256:
        return "asset binding"
    return None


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
    references, relationships = [], []
    products = db.session.scalars(
        select(DiscoveryDojoProduct)
        .filter_by(asset_id=asset_id, organization_id=user.organization.id)
        .order_by(DiscoveryDojoProduct.source, DiscoveryDojoProduct.instance, DiscoveryDojoProduct.product_id)
    )
    for product in products:
        references.append(
            {
                "type": "defectdojo",
                "source": product.source,
                "key": str(product.product_id),
                "url": f"{product.instance}/product/{product.product_id}",
            }
        )
    for binding in bindings:
        supplements = (
            supplement_hashes(snapshot, binding.source, binding.organization_id)
            if snapshot and snapshot.summary.get("has_supplemental_findings")
            else set()
        )
        captures = db.session.scalars(
            db.select(DiscoveryObservation).filter_by(asset_id=asset_id, source=binding.source).order_by(DiscoveryObservation.digest)
        ).all()
        bases = {c.digest: capture_basis(snapshot, binding, c.evidence, supplements) for c in captures}
        # Raw and enriched exports of one observation share a timestamp but reference different inventory bytes.
        captures = sorted(
            captures,
            key=lambda c: (c.observed_at, bases[c.digest] is not None, bool(c.evidence.get("source_sha256"))),
            reverse=True,
        )
        parent = (
            db.session.get(DiscoveryAsset, (binding.organization_id, binding.source, binding.host)) if binding.host != binding.key else None
        )
        parent_id = parent.asset_id if parent and Asset.get_for_api(parent.asset_id, user.organization)[1] == 200 else None
        references.append({"type": "inventory", "source": binding.source, "key": binding.key})
        scanmate_ids = {key for capture in captures if (key := capture.evidence.get("scanmate_id"))}
        references.extend({"type": "scanmate", "source": binding.source, "key": key} for key in sorted(scanmate_ids))
        if binding.host != binding.key:
            relationships.append({"type": "runs_on", "source": binding.source, "target_key": binding.host, "target_asset_id": parent_id})
        for capture, current_services in service_history(captures):
            evidence = capture.evidence
            digest = evidence.get("source_sha256")
            image = snapshot and snapshot.summary.get("image_id") and snapshot.summary["image_id"] == evidence.get("image_id")
            basis = bases[capture.digest]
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
                    "report_status": evidence.get("report_status"),
                    "collection": evidence.get("collection", {}),
                    "container_id": evidence.get("container_id"),
                    "image_id": evidence.get("image_id"),
                }
            )
            for process in evidence["processes"]:
                running.append({**process, "observed_at": capture.observed_at})
            for service in current_services:
                candidates, providers = {}, {}
                for process in service["processes"]:
                    if not basis:
                        continue
                    for name in process["packages"]:
                        for component in packages[name]:
                            candidates[component.id] = component_link(component)
                    if binding.host == binding.key:
                        provider = host_provider(process, packages)
                    else:
                        provider = image_provider(process, evidence["image_id"] if image else None, by_purl)
                    if provider:
                        providers[provider.id] = provider
                provider_refs = {o["reference"]: c.id for c in providers.values() for o in c.inventory["occurrences"] if o["reference"]}
                assessed = snapshot and snapshot.summary.get("vulnerabilities_supplied")
                findings = (
                    provider_findings(snapshot.id, provider_refs)
                    if snapshot and (assessed or snapshot.summary.get("has_supplemental_findings")) and provider_refs
                    else []
                )
                active_cves = {f["cve"] for f in findings if any(record_is_active(record) for record in f["records"])}
                services.append(
                    {
                        **service,
                        "source": binding.source,
                        "scope": binding.key,
                        "observed_at": capture.observed_at,
                        "basis": basis,
                        "providers": {k: component_link(v) for k, v in providers.items()},
                        "candidates": {k: v for k, v in candidates.items() if k not in providers},
                        "findings": findings,
                        "provider_cve_count": len(active_cves) if active_cves or (assessed and provider_refs) else None,
                    }
                )
    return {
        "asset_id": asset_id,
        "services": services,
        "processes": running,
        "captures": history,
        "source_references": references,
        "relationships": relationships,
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
