"""Subscriber-initiated pull. Provider credentials never enter RQ arguments or results."""

import json
from typing import Never

from models.task import FAILURE_MESSAGES
from niquests import Response, Session
from niquests.exceptions import RequestException
from rq import get_current_job

from worker.core_api import CoreApi
from worker.http_client import discard_redirect_location, http_session_scope
from worker.task_events import task_started
from worker.telemetry import instrument_job


PAGE_SIZE = 50


def _read_page(response: Response, maximum: int):
    if int(response.headers.get("Content-Length", "0")) > maximum:
        return None
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise ValueError
    body = bytearray()
    for chunk in response.iter_content(chunk_size=65536):
        if len(body) + len(chunk) > maximum:
            return None
        body.extend(chunk)
    page = json.loads(body)
    if not isinstance(page, dict) or not page.get("position"):
        raise ValueError
    return page, len(body)


def _fail_pull(core: CoreApi, endpoint: str, request_state: dict, failure: str | bool, message: str) -> Never:
    try:
        reported = core.api_post(endpoint, {**request_state, "failed": failure})
    except RequestException:
        reported = None
    if reported is None:
        raise RuntimeError(f"{message} Could not save connector status.") from None
    raise RuntimeError(message) from None


@instrument_job
@http_session_scope()
@task_started
def pull():
    core = CoreApi()
    endpoint = "/taranis-connector/worker"
    config = core.api_get(endpoint)
    if not config:
        raise RuntimeError("Unable to read subscription settings")
    if not config["enabled"]:
        return
    position = config["position"]
    with Session(retries=0, disable_http3=True, allow_incoming_cookies=False) as session:
        session.trust_env = False
        limit = PAGE_SIZE
        while True:
            params = {"position": json.dumps(position)} if position else {"days": config["days"]}
            params["limit"] = str(limit)
            request_state = {"generation": config["generation"], "previous": position}
            failure = True
            try:
                with session.get(
                    config["url"] + "/api/taranis-connector/v1/feed",
                    headers={"Authorization": f"Bearer {config['token']}", "Accept-Encoding": "identity"},
                    params=params,
                    verify=True,
                    timeout=(min(10, core.timeout), core.timeout),
                    stream=True,
                    allow_redirects=False,
                    hooks={"response": [discard_redirect_location]},
                ) as response:
                    if response.status_code == 409:
                        _fail_pull(core, endpoint, request_state, "database_busy", "Provider feed changed. Retry the pull.")
                    if response.status_code not in (200, 413):
                        raise ValueError
                    download = _read_page(response, config["max_bytes"]) if response.status_code == 200 else None
                if download is not None:
                    page, size = download
                    failure = "import"
                    with core.api_post_response(endpoint, {**request_state, "page": page}) as applied:
                        if applied.status_code == 200:
                            result = applied.json()
                            if result["caught_up"]:
                                return
                            if result["position"] == position:
                                raise ValueError
                            position = result["position"]
                            # Resume full pages when the observed bytes per record fit.
                            if size / limit <= config["max_bytes"] / PAGE_SIZE:
                                limit = PAGE_SIZE
                            continue
                        if applied.status_code == 409:
                            code = applied.json().get("code")
                            if code == "database_busy":
                                _fail_pull(core, endpoint, request_state, "database_busy", "Local database busy. Retry the pull.")
                            if code == "subscription_changed":
                                message = FAILURE_MESSAGES[code]
                                if job := get_current_job():
                                    core.save_task_result(
                                        job.id, "taranis_connector_pull", "FAILURE", message=message, reason=code, retryable=True
                                    )
                                raise RuntimeError(message)
                            raise RuntimeError("Pull interrupted. See connector status.")
                        if applied.status_code != 413:
                            raise ValueError
            except (RequestException, KeyError, ValueError, TypeError, RecursionError):
                _fail_pull(core, endpoint, request_state, failure, "Pull interrupted.")
            if limit == 1:
                _fail_pull(core, endpoint, request_state, "too_large", "One feed record exceeds the transfer size limit.")
            limit = 10 if limit == PAGE_SIZE else 1
