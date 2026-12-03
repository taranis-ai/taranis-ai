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


def topology_layout(assets):
    columns = defaultdict(list)
    for asset in sorted(assets.values(), key=lambda item: (item.name.casefold(), item.id)):
        column = "Workloads" if asset.workload else "Hosts" if asset.host else "No placement reported"
        columns[column].append(asset)
    lanes = [name for name in ("Hosts", "Workloads", "No placement reported") if columns[name]]
    children = defaultdict(list)
    for asset in columns["Workloads"]:
        parent = next((p for p in asset.parent_ids if not assets[p].workload), None)
        children[parent].append(asset)
    rows = {}
    row = 0
    columns["Hosts"].sort(key=lambda host: not children[host.id])
    for host in columns["Hosts"]:
        rows[host.id] = row
        for offset, child in enumerate(children[host.id]):
            rows[child.id] = row + offset
        row += max(1, len(children[host.id]))
    grouped_workloads = sum(len(children[host.id]) for host in columns["Hosts"])
    rows.update((asset.id, grouped_workloads + offset) for offset, asset in enumerate(children[None]))
    positions = {
        asset.id: (20 + 350 * column, 46 + 72 * rows.get(asset.id, index))
        for column, lane in enumerate(lanes)
        for index, asset in enumerate(columns[lane])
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
    layout, sites, lines = {}, {}, []
    try:
        response = CoreApi().api_get_response(f"/assets/{view}", query)
        if response.ok:
            data = TerrainOverview.model_validate(response.json())
            pagination = CacheObject[TerrainAsset](
                [data.assets[i] for i in data.page_ids], page=data.page, limit=data.limit, total_count=data.total_count
            )
            if view == "geography":
                sites, lines = geographic_features(data.assets)
            else:
                layout = topology_layout(data.assets)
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
        sites=sites,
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
    # Asset IDs enter a Core URL path. Only a canonical asset UUID belongs in that segment.
    try:
        asset_id = str(UUID(asset_id))
    except ValueError:
        return render_terrain(view, error="Select an asset first.", status=400)
    if action not in ("mark", "unmark", "place", "clear"):
        return render_terrain(view, error="Unknown asset action.", status=400)
    path = "key-terrain" if action in ("mark", "unmark") else "location"
    endpoint = f"/assets/{asset_id}/{path}"
    api = CoreApi()
    try:
        if action in ("unmark", "clear"):
            response = api.api_delete(endpoint)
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
