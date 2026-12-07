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
    limit = 50
    while True:
        params = {"position": json.dumps(position)} if position else {"days": config["days"]}
        params["limit"] = str(limit)
        request_state = {"generation": config["generation"], "previous": position}
        page = None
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
                status = response.status_code
                if status == 200:
                    page = response.json()
                    if not isinstance(page, dict) or not page.get("position") or (page["position"] == position and not page.get("caught_up")):
                        raise ValueError
                elif status != 413:
                    raise ValueError
            if page is not None:
                with core.api_post_response(endpoint, {**request_state, "page": page}) as applied:
                    status = applied.status_code
                    if status == 200:
                        if applied.json()["caught_up"]:
                            return
                        position = page["position"]
                        continue
        except (RequestException, KeyError, ValueError):
            core.api_post(endpoint, {**request_state, "failed": True})
            raise RuntimeError("Unable to read provider feed") from None
        if status != 413:
            raise RuntimeError("Pull interrupted. See connector status.")
        if limit == 1:
            core.api_post(endpoint, {**request_state, "failed": "too_large"})
            raise RuntimeError("One feed record exceeds the transfer size limit.")
        limit = 10 if limit == 50 else 1
