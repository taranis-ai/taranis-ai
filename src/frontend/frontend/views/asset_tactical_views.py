"""Read the current imported inventory and service observations for Tactical."""

from flask import render_template, request
from models.asset import TacticalAsset, TacticalOverview
from requests import RequestException

from frontend.auth import auth_required
from frontend.cache_models import CacheObject
from frontend.core_api import CoreApi
from frontend.log import logger


@auth_required("ASSETS_ACCESS")
def tactical():
    assets, status = None, 200
    try:
        response = CoreApi().api_get_response("/assets/tactical", request.args.to_dict())
        if response.ok:
            overview = TacticalOverview.model_validate(response.json())
            assets = CacheObject[TacticalAsset](overview.items, page=overview.page, limit=overview.limit, total_count=overview.total_count)
        else:
            status = response.status_code
    except RequestException, ValueError:
        logger.exception("Tactical overview read failed")
        status = 502
    return render_template("assets/tactical.html", assets=assets), status
