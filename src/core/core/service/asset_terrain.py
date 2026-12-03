"""Resolve Tactical placement from the reader's inventory sources and visible hosts."""

from collections import defaultdict
from hashlib import sha256
from itertools import batched

from models.asset import ServiceSummary
from models.asset_cve import CVE_SEVERITIES
from models.asset_terrain import KEY_TERRAIN_TAG, Coordinates, TerrainAsset, TerrainFilters, TerrainOverview
from sqlalchemy import and_, func, select

from core.managers.db_manager import db
from core.model.asset import Asset, AssetLocation, AssetTag
from core.model.asset_sbom import AssetSbomImport, DiscoveryAsset
from core.model.user import User
from core.service.asset_cves import asset_cves
from core.service.asset_services import add_observed_services


def inventory_assets(query):
    rows = db.session.execute(
        query.outerjoin(AssetLocation, AssetLocation.asset_id == Asset.id)
        .outerjoin(AssetSbomImport, AssetSbomImport.asset_id == Asset.id)
        .with_only_columns(
            Asset.id,
            Asset.name,
            Asset.asset_tags.any(AssetTag.name == KEY_TERRAIN_TAG).label("key_terrain"),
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
            key_terrain=row["key_terrain"],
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


def terrain_overview(user: User, filters: TerrainFilters, geography: bool) -> TerrainOverview:
    visible = Asset.accessible_query(user.organization)
    matching = Asset.inventory_query(user.organization, filters)
    if filters.key_terrain:
        matching = matching.where(Asset.asset_tags.any(AssetTag.name == KEY_TERRAIN_TAG))
    total = Asset.get_filtered_count(matching)
    page = filters.current_page(total)
    ordered_ids = matching.with_only_columns(Asset.id).order_by(func.lower(Asset.name), Asset.id)
    page_ids = list(db.session.scalars(ordered_ids.limit(filters.limit).offset((page - 1) * filters.limit)))
    hosts = host_bindings(user, visible)
    wanted = set(db.session.scalars(matching.with_only_columns(Asset.id))) if geography else set(page_ids)
    if not geography and filters.selected and db.session.scalar(matching.where(Asset.id == filters.selected).with_only_columns(Asset.id)):
        wanted.add(filters.selected)
    assets: dict[str, TerrainAsset] = {}
    for batch in batched(wanted, 400):
        items = inventory_assets(visible.where(Asset.id.in_(batch)))
        resolve_placement(user.organization.id, hosts, items, geography)
        assets.update(items)
    if not geography:
        context = {parent for item in assets.values() for parent in item.parent_ids} - assets.keys()
        context_query = matching if filters.key_terrain else visible
        for batch in batched(context, 400):
            parents = inventory_assets(context_query.where(Asset.id.in_(batch)))
            for parent in parents.values():
                parent.host = True
            assets.update(parents)
    for item in assets.values():
        item.parent_ids = [parent for parent in item.parent_ids if parent in assets]
    for batch in batched(assets, 400):
        for asset_id, cve in asset_cves(list(batch)):
            assets[asset_id].cve_count += 1
            current = assets[asset_id].severity
            if current is None or CVE_SEVERITIES.index(cve.severity) < CVE_SEVERITIES.index(current):
                assets[asset_id].severity = cve.severity
    summary = None
    if (selected := assets.get(filters.selected)) and (selected.host or selected.workload):
        summary = ServiceSummary()
        add_observed_services(user, {selected.id: summary})
    return TerrainOverview(
        assets=assets,
        page_ids=[asset_id for asset_id in page_ids if asset_id in assets],
        page=page,
        limit=filters.limit,
        total_count=total,
        service_summary=summary,
        **Asset.inventory_filter_choices(user.organization),
    )
