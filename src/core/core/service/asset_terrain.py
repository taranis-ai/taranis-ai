"""Resolve Tactical placement from the reader's inventory sources and visible hosts."""

from collections import defaultdict
from hashlib import sha256
from itertools import batched

from models.asset import ServiceSummary
from models.asset_cve import CVE_SEVERITIES
from models.asset_terrain import Coordinates, NetworkCapture, TerrainAsset, TerrainFilters, TerrainOverview
from sqlalchemy import and_, func, select, tuple_

from core.managers.db_manager import db
from core.model.asset import Asset, AssetLocation
from core.model.asset_sbom import AssetSbomComponent, AssetSbomImport, DiscoveryAsset, DiscoveryNetworkFacts
from core.model.user import User
from core.service.asset_cves import asset_cve_counts, component_cves
from core.service.asset_sbom import current_import
from core.service.asset_services import add_observed_services
from core.service.asset_terrain_paths import dependency_path, terrain_dependencies


def inventory_assets(query):
    rows = db.session.execute(
        query.outerjoin(AssetLocation, AssetLocation.asset_id == Asset.id)
        .outerjoin(AssetSbomImport, AssetSbomImport.asset_id == Asset.id)
        .with_only_columns(
            Asset.id,
            Asset.name,
            AssetSbomImport.id.is_not(None).label("has_sbom"),
            AssetSbomImport.summary["vulnerabilities_supplied"].as_boolean().label("assessed"),
            AssetLocation.latitude,
            AssetLocation.longitude,
        )
    ).mappings()
    return {
        row["id"]: TerrainAsset(
            id=row["id"],
            name=row["name"],
            key_terrain=False,
            has_sbom=row["has_sbom"],
            assessed=bool(row["assessed"]),
            location=Coordinates(latitude=row["latitude"], longitude=row["longitude"]) if row["latitude"] is not None else None,
        )
        for row in rows
    }


def host_bindings(user: User, visible):
    return (
        select(DiscoveryAsset.source, DiscoveryAsset.key, Asset.id, Asset.name, AssetLocation.latitude, AssetLocation.longitude)
        .join(Asset, Asset.id == DiscoveryAsset.asset_id)
        .outerjoin(AssetLocation, AssetLocation.asset_id == Asset.id)
        .where(
            DiscoveryAsset.organization_id == user.organization.id,
            DiscoveryAsset.key == DiscoveryAsset.host,
            Asset.id.in_(visible.with_only_columns(Asset.id)),
        )
        .subquery()
    )


def synthetic_vienna_location(asset_id: str) -> Coordinates:
    # This rectangle lies inside Vienna. Independent hash slices keep each site stable across inventory changes.
    digest = sha256(asset_id.encode()).digest()
    return Coordinates(
        latitude=round(48.179 + 0.057 * int.from_bytes(digest[:4]) / 2**32, 6),
        longitude=round(16.311 + 0.110 * int.from_bytes(digest[4:8]) / 2**32, 6),
    )


def resolve_placement(organization_id: str, hosts, assets: dict[str, TerrainAsset], geography: bool):
    rows = db.session.execute(
        select(
            DiscoveryAsset.asset_id, DiscoveryAsset.key, DiscoveryAsset.host, hosts.c.id, hosts.c.name, hosts.c.latitude, hosts.c.longitude
        )
        .outerjoin(hosts, and_(hosts.c.source == DiscoveryAsset.source, hosts.c.key == DiscoveryAsset.host))
        .where(DiscoveryAsset.organization_id == organization_id, DiscoveryAsset.asset_id.in_(list(assets)))
    )
    parents = defaultdict(dict)
    for asset_id, scope, host, parent_id, name, lat, lon in rows:
        asset = assets[asset_id]
        if scope == host:
            asset.host = True
        else:
            asset.workload = True
            # An unresolved binding also makes inheritance ambiguous.
            parents[asset_id][parent_id] = (name, lat, lon)
    for asset_id, candidates in parents.items():
        asset = assets[asset_id]
        asset.parent_ids = sorted(parent for parent in candidates if parent and parent != asset_id)
        if not asset.location and not asset.host and len(candidates) == 1 and asset.parent_ids:
            name, lat, lon = candidates[asset.parent_ids[0]]
            if lat is not None:
                asset.location = Coordinates(latitude=lat, longitude=lon)
                asset.inherited_from = name
            elif geography:
                asset.synthetic_location = synthetic_vienna_location(asset.parent_ids[0])
    if geography:
        for asset in assets.values():
            if not asset.map_location:
                asset.synthetic_location = synthetic_vienna_location(asset.id)


def visible_networks(user, visible, filters):
    facts = DiscoveryNetworkFacts
    captures = defaultdict(list)
    choices = {}
    members = set()
    rows = db.session.execute(
        select(DiscoveryAsset.asset_id, facts)
        .join(
            facts,
            and_(
                facts.organization_id == DiscoveryAsset.organization_id,
                facts.source == DiscoveryAsset.source,
                facts.host == DiscoveryAsset.key,
            ),
        )
        .where(facts.organization_id == user.organization.id, DiscoveryAsset.asset_id.in_(visible.with_only_columns(Asset.id)))
        .order_by(facts.source, facts.host)
    )
    for asset_id, row in rows:
        capture = NetworkCapture(**row.facts, source=row.source, host=row.host, observed_at=row.observed_at)
        captures[asset_id].append(capture)
        for iface in capture.interfaces:
            key = iface.segment_key(row.source, row.host)
            if iface.host_local and not filters.bridges and key != filters.subnet:
                continue
            choices[key] = f"{iface.address.network} · {row.source}" + (f" · {row.host} bridge" if iface.host_local else "")
            if key == filters.subnet:
                members.add((row.source, row.host))
    return captures, choices, members


def cve_assessments(asset_ids):
    counts, highest = {}, {}
    for asset_id, severities in asset_cve_counts(asset_ids).items():
        counts[asset_id] = severities.total()
        if counts[asset_id]:
            highest[asset_id] = next(severity for severity in CVE_SEVERITIES if severities[severity])
    return counts, highest


def terrain_overview(user: User, filters: TerrainFilters, geography: bool) -> TerrainOverview:
    visible = Asset.accessible_query(user.organization)
    matching = Asset.inventory_query(user.organization, filters)
    captures, subnets, network_members = visible_networks(user, visible, filters)
    hosts = host_bindings(user, visible)
    names, roots, links = terrain_dependencies(user.organization.id, visible, hosts, captures, filters.selected)
    terrain_ids, terrain_links = dependency_path(roots, links)
    if filters.key_terrain:
        matching = matching.where(Asset.id.in_(terrain_ids))
    if filters.subnet:
        members = select(DiscoveryAsset.asset_id).where(
            DiscoveryAsset.organization_id == user.organization.id,
            tuple_(DiscoveryAsset.source, DiscoveryAsset.host).in_(network_members),
        )
        matching = matching.where(Asset.id.in_(members))
    counts, highest = {}, {}
    evaluated = set()
    if filters.band:
        eligible = inventory_assets(matching)
        evaluated.update(eligible)
        counts, highest = cve_assessments(eligible)
        bands = {
            "critical": "critical-high",
            "high": "critical-high",
            "medium": "medium",
            "low": "low-none",
            "none": "low-none",
            "unknown": "unknown",
        }
        ids = [
            asset.id for asset in eligible.values() if bands[highest.get(asset.id, "none" if asset.assessed else "unknown")] == filters.band
        ]
        matching = matching.where(Asset.id.in_(ids))
    total = Asset.get_filtered_count(matching)
    page = filters.current_page(total)
    ordered_ids = matching.with_only_columns(Asset.id).order_by(func.lower(Asset.name), Asset.id)
    page_ids = list(db.session.scalars(ordered_ids.limit(filters.limit).offset((page - 1) * filters.limit)))
    wanted = set(db.session.scalars(matching.with_only_columns(Asset.id))) if geography else set(page_ids)
    if not geography and filters.selected and db.session.scalar(matching.where(Asset.id == filters.selected).with_only_columns(Asset.id)):
        wanted.add(filters.selected)
    assets: dict[str, TerrainAsset] = {}
    for batch in batched(wanted, 400):
        items = inventory_assets(visible.where(Asset.id.in_(batch)))
        resolve_placement(user.organization.id, hosts, items, geography)
        assets.update(items)
    focus = set(assets) & terrain_ids if not geography else set()
    if filters.selected in assets:
        focus.add(filters.selected)
    context, _ = dependency_path(focus, links)
    if not geography:
        context.update(parent for item in assets.values() for parent in item.parent_ids)
    for batch in batched(context - assets.keys(), 400):
        upstream = inventory_assets(visible.where(Asset.id.in_(batch)))
        resolve_placement(user.organization.id, hosts, upstream, geography)
        assets.update(upstream)
    for item in assets.values():
        item.parent_ids = [parent for parent in item.parent_ids if parent in assets]
    extra_counts, extra_severities = cve_assessments(assets.keys() - evaluated)
    counts.update(extra_counts)
    highest.update(extra_severities)
    for asset in assets.values():
        asset.key_terrain = asset.id in terrain_ids
        asset.selected_key_terrain = asset.id in roots
        asset.network_captures = captures.get(asset.id, [])
        asset.cve_count = counts.get(asset.id, 0)
        asset.severity = highest.get(asset.id)
    summary = None
    published = set()
    selected_path = []
    selected = assets.get(filters.selected)
    if selected:
        _, selected_path = dependency_path([selected.id], links)
    if selected and (selected.host or selected.workload):
        summary = ServiceSummary()
        add_observed_services(user, {selected.id: summary}, published=published)
    return TerrainOverview(
        assets=assets,
        page_ids=[asset_id for asset_id in page_ids if asset_id in assets],
        page=page,
        limit=filters.limit,
        total_count=total,
        service_summary=summary,
        terrain_links=[link for link in terrain_links if link.asset_id in assets and link.upstream_id in assets],
        selected_path=selected_path,
        path_names={i: names[i] for link in selected_path for i in (link.asset_id, link.upstream_id)},
        serving_choices={i: name for i, name in names.items() if i != selected.id}
        if selected and "ASSETS_CREATE" in user.get_permissions()
        else {},
        published_bindings=sorted(published),
        subnets=subnets,
        **Asset.inventory_filter_choices(user.organization),
    )


def investigation_summary(user, asset):
    asset_id = asset["id"]
    visible = Asset.accessible_query(user.organization).where(Asset.id == asset_id)
    captures, networks, _ = visible_networks(user, visible, TerrainFilters(bridges=True))
    platforms = {capture.platform for capture in captures[asset_id] if capture.platform}
    snapshot = current_import(asset_id)
    components = []
    if snapshot:
        installed = select(AssetSbomComponent).filter_by(import_id=snapshot.id)
        for row in db.session.scalars(installed.where(AssetSbomComponent.inventory["type"].as_string() == "operating-system")):
            platforms.add(" ".join(filter(None, (row.inventory["name"], row.inventory.get("version")))))
        sample = list(db.session.scalars(installed.order_by(AssetSbomComponent.position).limit(5)))
        findings = component_cves(sample, preview=True)
        components = [
            {
                "id": c.id,
                "name": c.inventory["name"],
                "version": c.inventory.get("version"),
                "open_cves": [v.model_dump() for v in findings[c.id]],
            }
            for c in sample
        ]
    return {
        "asset": asset,
        "platforms": sorted(platforms),
        "networks": networks,
        "components": components,
        "inventory": snapshot.summary if snapshot else None,
    }
