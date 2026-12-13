"""Subscriber-initiated pull. Provider credentials never enter RQ arguments or results."""

import json
from typing import Never
from urllib.parse import urlsplit

from niquests import Response, Session
from niquests.exceptions import RequestException
from urllib3.contrib.resolver.in_memory import InMemoryResolver

from worker.core_api import CoreApi
from worker.http_client import discard_redirect_location, http_session_scope
from worker.telemetry import instrument_job


def _provider_session(url: str, address: str) -> Session:
    parts = urlsplit(url)
    host = parts.hostname
    if not host or parts.scheme != "https" or not address:
        raise ValueError
    # Keep TLS hostname verification while binding every connection to the deployed IP.
    resolver = InMemoryResolver()
    resolver.register(host, address)
    session = Session(resolver=resolver, retries=0, disable_http3=True, allow_incoming_cookies=False)
    session.trust_env = False
    return session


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
    return page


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
def pull():
    core = CoreApi()
    endpoint = "/taranis-connector/worker"
    config = core.api_get(endpoint)
    if not config:
        raise RuntimeError("Unable to read subscription settings")
    if not config["enabled"]:
        return
    position = config["position"]
    with _provider_session(config["url"], config["provider_ip"]) as session:
        limit = 50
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
                    if response.status_code not in (200, 413):
                        raise ValueError
                    page = _read_page(response, config["max_bytes"]) if response.status_code == 200 else None
                if page is not None:
                    failure = "import"
                    with core.api_post_response(endpoint, {**request_state, "page": page}) as applied:
                        if applied.status_code == 200:
                            result = applied.json()
                            if result["caught_up"]:
                                return
                            if result["position"] == position:
                                raise ValueError
                            position = result["position"]
                            continue
                        if applied.status_code == 409:
                            if applied.json().get("code") == "database_busy":
                                _fail_pull(core, endpoint, request_state, "database_busy", "Local database busy. Retry the pull.")
                            raise RuntimeError("Pull interrupted. See connector status.")
                        if applied.status_code != 413:
                            raise ValueError
            except (RequestException, KeyError, ValueError, TypeError, RecursionError):
                _fail_pull(core, endpoint, request_state, failure, "Pull interrupted.")
            if limit == 1:
                _fail_pull(core, endpoint, request_state, "too_large", "One feed record exceeds the transfer size limit.")
            limit = 10 if limit == 50 else 1
