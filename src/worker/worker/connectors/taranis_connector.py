"""Subscriber-initiated pull. Provider credentials never enter RQ arguments or results."""

import json

from niquests.exceptions import RequestException

from worker.core_api import CoreApi
from worker.http_client import http_request, http_session_scope
from worker.telemetry import instrument_job


@instrument_job
@http_session_scope()
def pull():
    core = CoreApi()
    endpoint = "/taranis-connector/worker"
    config = core.api_get(endpoint)
    if not config:
        raise RuntimeError("Unable to read subscription settings")
    if not config["enabled"]:
        return
    position = config["position"]
    while True:
        params = {"position": json.dumps(position)} if position else {"days": config["days"]}
        request_state = {"generation": config["generation"], "previous": position}
        try:
            with http_request(
                "GET",
                config["url"] + "/api/taranis-connector/v1/feed",
                headers={"Authorization": f"Bearer {config['token']}"},
                params=params,
                verify=True,
                timeout=core.timeout,
                external=True,
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise ValueError
                page = response.json()
            if not isinstance(page, dict) or not page.get("position") or (page["position"] == position and not page.get("caught_up")):
                raise ValueError
        except (RequestException, ValueError):
            core.api_post(endpoint, {**request_state, "failed": True})
            raise RuntimeError("Unable to read provider feed") from None
        result = core.api_post(endpoint, {**request_state, "page": page})
        if result is None:
            raise RuntimeError("Pull interrupted. See connector status.")
        if result.get("caught_up"):
            return
        position = page["position"]
