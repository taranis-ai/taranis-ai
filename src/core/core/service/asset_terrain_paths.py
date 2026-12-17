"""Follow visible hosting, routing and confirmed serving dependencies toward the entry point."""

from collections import defaultdict, deque

from models.asset_terrain import KEY_TERRAIN_TAG, TerrainLink
from sqlalchemy import and_, select

from core.managers.db_manager import db
from core.model.asset import Asset, AssetServingLink, AssetTag
from core.model.asset_sbom import DiscoveryAsset


def terrain_dependencies(organization_id, visible, hosts, captures, inspected):
    links = defaultdict(list)
    selected = set(db.session.scalars(visible.where(Asset.asset_tags.any(AssetTag.name == KEY_TERRAIN_TAG)).with_only_columns(Asset.id)))
    if not selected and not inspected:
        return {}, selected, links
    names = dict(db.session.execute(visible.with_only_columns(Asset.id, Asset.name)).all())

    def add(asset_id, upstream_id, kind, segment=""):
        if upstream_id != asset_id and asset_id in names and upstream_id in names:
            links[asset_id].append(TerrainLink(asset_id=asset_id, upstream_id=upstream_id, kind=kind, segment=segment))

    placement = (
        select(DiscoveryAsset.asset_id, hosts.c.id)
        .join(hosts, and_(hosts.c.source == DiscoveryAsset.source, hosts.c.key == DiscoveryAsset.host))
        .where(DiscoveryAsset.organization_id == organization_id, DiscoveryAsset.key != DiscoveryAsset.host)
        .distinct()
    )
    for asset_id, host_id in db.session.execute(placement):
        add(asset_id, host_id, "Hosting machine")

    owners = defaultdict(set)
    for asset_id, observations in captures.items():
        for capture in observations:
            for iface in capture.interfaces:
                if not iface.host_local:
                    owners[capture.source, iface.address.network, iface.address.ip].add(asset_id)

    for asset_id, observations in captures.items():
        gateways = set()
        for capture in observations:
            for route in capture.default_routes or ():
                for iface in capture.interfaces:
                    if iface.host_local or iface.name != route.interface or route.gateway not in iface.address.network:
                        continue
                    candidates = owners.get((capture.source, iface.address.network, route.gateway), set())
                    if len(candidates) == 1:
                        gateways.add((next(iter(candidates)), iface.segment_key(capture.source, capture.host)))
        for upstream_id, segment in sorted(gateways):
            add(asset_id, upstream_id, "Default gateway", segment)

    for record in db.session.scalars(
        select(AssetServingLink).filter_by(organization_id=organization_id).order_by(AssetServingLink.asset_id, AssetServingLink.upstream_id)
    ):
        add(record.asset_id, record.upstream_id, "Confirmed public entry" if record.public_entry else "Confirmed serving hop")
    return names, selected, links


def dependency_path(roots, links):
    """Stop a confirmed public ingress path at its entry, retaining the machine that hosts it."""
    reached = set(roots)
    pending = deque((root, False) for root in sorted(reached))
    visited, result = set(), {}
    while pending:
        asset_id, at_entry = pending.popleft()
        if (asset_id, at_entry) in visited:
            continue
        visited.add((asset_id, at_entry))
        outgoing = links.get(asset_id, ())
        entries = {link.upstream_id for link in outgoing if link.kind == "Confirmed public entry"}
        for link in outgoing:
            if at_entry and link.kind != "Hosting machine":
                continue
            result[asset_id, link.upstream_id, link.kind, link.segment] = link
            reached.add(link.upstream_id)
            pending.append((link.upstream_id, at_entry or link.upstream_id in entries))
    return reached, list(result.values())
