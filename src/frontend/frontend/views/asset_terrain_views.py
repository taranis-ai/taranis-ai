"""Render Tactical views and submit native forms to the authorized Core endpoints."""

from collections import defaultdict
from urllib.parse import urlencode
from uuid import UUID

from flask import redirect, render_template, request, url_for
from models.asset_cve import CVE_SEVERITIES
from models.asset_terrain import Coordinates, TerrainAsset, TerrainFilters, TerrainOverview
from pydantic import ValidationError
from requests import RequestException

from frontend.auth import auth_required
from frontend.cache_models import CacheObject
from frontend.core_api import CoreApi
from frontend.log import logger


def network_segments(data, selected_subnet, key_only):
    segments = {}
    for asset in data.assets.values():
        for capture in asset.network_captures:
            for iface in capture.interfaces:
                key = iface.segment_key(capture.source, capture.host)
                if key not in data.subnets or (selected_subnet and key != selected_subnet):
                    continue
                segment = segments.setdefault(
                    key, {"cidr": str(iface.address.network), "members": set(), "points": set(), "terrain_members": set()}
                )
                segment["members"].add(asset.id)
                if point := asset.map_location:
                    segment["points"].add((point.latitude, point.longitude))
    for link in data.terrain_links:
        if link.segment in segments:
            segments[link.segment]["terrain_members"].update((link.asset_id, link.upstream_id))
    if key_only:
        segments = {key: segment for key, segment in segments.items() if segment["terrain_members"]}
    return dict(sorted(segments.items()))


def topology_layout(assets, segments):
    memberships = defaultdict(int)
    for segment in segments.values():
        for member in segment["members"]:
            memberships[member] += 1
    columns = defaultdict(list)
    for asset in sorted(assets.values(), key=lambda item: (item.name.casefold(), item.id)):
        if asset.workload:
            lane = "Workloads"
        elif memberships[asset.id] > 1:
            lane = "Multi-network hosts"
        else:
            lane = "Hosts" if asset.host else "No placement reported"
        columns[lane].append(asset.id)
    columns["Network segments"] = list(segments)
    lanes = [name for name in ("Multi-network hosts", "Network segments", "Hosts", "Workloads", "No placement reported") if columns[name]]
    children = defaultdict(list)
    for asset_id in columns["Workloads"]:
        parent = next((p for p in assets[asset_id].parent_ids if not assets[p].workload), None)
        children[parent].append(asset_id)
    rows = {}
    row = 0
    for lane in ("Multi-network hosts", "Hosts"):
        columns[lane].sort(key=lambda host: not children[host])
        next_host = 0
        for host in columns[lane]:
            host_row = max(next_host, row) if children[host] else next_host
            rows[host] = host_row
            next_host = host_row + 1
            if children[host]:
                for offset, child in enumerate(children[host]):
                    rows[child] = host_row + offset
                row = host_row + len(children[host])
    rows.update((asset, row + offset) for offset, asset in enumerate(children[None]))
    positions = {
        key: (20 + 350 * column, 46 + 72 * rows.get(key, index))
        for column, lane in enumerate(lanes)
        for index, key in enumerate(columns[lane])
    }
    height = max((y + 72 for x, y in positions.values()), default=38)
    return {"lanes": lanes, "positions": positions, "height": height}


def geographic_features(assets):
    sites = defaultdict(list)
    lines = set()
    for asset in assets.values():
        if point := asset.map_location:
            site = (point.latitude, point.longitude)
            sites[site].append(asset)
            for parent_id in asset.parent_ids:
                if parent := assets[parent_id].map_location:
                    target = (parent.latitude, parent.longitude)
                    if site != target:
                        lines.add(tuple(sorted((site, target))))
    # The marker label describes the most severe known CVE at a shared location.
    for members in sites.values():
        members.sort(
            key=lambda asset: (
                CVE_SEVERITIES.index(asset.severity) if asset.severity else len(CVE_SEVERITIES),
                asset.assessed,
                asset.name,
                asset.id,
            )
        )
    return sites, sorted(lines)


def terrain_query():
    return {key: request.args[key] for key in TerrainFilters.model_fields if key in request.args}


def render_terrain(view, *, error=None, status=200):
    query = terrain_query()
    data = pagination = None
    layout, segments, sites, lines = {}, {}, {}, []
    link_count = 0
    try:
        response = CoreApi().api_get_response(f"/assets/{view}", query)
        if response.ok:
            data = TerrainOverview.model_validate(response.json())
            pagination = CacheObject[TerrainAsset](
                [data.assets[i] for i in data.page_ids], page=data.page, limit=data.limit, total_count=data.total_count
            )
            segments = network_segments(
                data, query.get("subnet"), query.get("key_terrain", "").lower() in ("true", "1", "yes", "on", "t", "y")
            )
            link_count = (
                sum(len(segment["members"]) for segment in segments.values())
                + sum(len(asset.parent_ids) for asset in data.assets.values())
                + sum(link.kind in ("Confirmed serving hop", "Confirmed public entry") for link in data.terrain_links)
            )
            if view == "geography":
                sites, lines = geographic_features(data.assets)
            else:
                layout = topology_layout(data.assets, segments)
        else:
            status, error = response.status_code, "Unable to load the asset view."
    except RequestException, ValueError:
        logger.exception("Tactical asset view unavailable")
        status, error = 502, "Unable to load the asset view."
    return render_template(
        "assets/terrain.html",
        view=view,
        data=data,
        pagination=pagination,
        layout=layout,
        hosting_path={(link.asset_id, link.upstream_id) for link in data.terrain_links if link.kind == "Hosting machine"} if data else set(),
        sites=sites,
        segments=segments,
        link_count=link_count,
        lines=lines,
        error=error,
        query=query,
    ), status


@auth_required("ASSETS_ACCESS")
def terrain(view):
    return render_terrain(view)


@auth_required("ASSETS_CREATE")
def edit_terrain(view):
    asset_id = request.args.get("selected", "")
    action = request.form.get("action")
    if action not in ("mark", "unmark", "place", "clear", "add-hop", "remove-hop"):
        return render_terrain(view, error="Unknown asset action.", status=400)
    # Asset IDs enter a Core URL path. Only a canonical asset UUID belongs in that segment.
    try:
        asset_id = str(UUID(asset_id))
        if action in ("add-hop", "remove-hop"):
            path = f"serving-links/{UUID(request.form.get('upstream_id', ''))}"
        else:
            path = "key-terrain" if action in ("mark", "unmark") else "location"
    except ValueError:
        return render_terrain(view, error="Select a valid asset.", status=400)
    endpoint = f"/assets/{asset_id}/{path}"
    api = CoreApi()
    try:
        if action in ("unmark", "clear", "remove-hop"):
            response = api.api_delete(endpoint)
        elif action == "add-hop":
            response = api.api_put(endpoint, {"public_entry": request.form.get("public_entry") == "on"})
        elif action == "place":
            point = Coordinates.model_validate(request.form.to_dict(), strict=False)
            response = api.api_put(endpoint, point.model_dump())
        else:
            response = api.api_put(endpoint)
        if not response.ok:
            return render_terrain(view, error="Unable to update this asset.", status=response.status_code)
    except ValidationError:
        return render_terrain(view, error="Enter a latitude from −90 to 90 and a longitude from −180 to 180.", status=400)
    except RequestException:
        logger.exception("Tactical asset update failed")
        return render_terrain(view, error="Unable to update this asset.", status=502)
    return redirect(url_for("assets." + view) + "?" + urlencode(terrain_query()), code=303)
