import json

import pytest

from worker.config import Config
from worker.connectors.taranis_connector import pull


@pytest.mark.parametrize("final_status", [200, 413])
def test_pull_retries_oversized_page_from_last_saved_position(requests_mock, final_status, monkeypatch):
    endpoint = f"{Config.TARANIS_CORE_URL}/taranis-connector/worker"
    provider = "https://provider.test"
    monkeypatch.setattr(Config, "TARANIS_PROVIDER_URL", provider)
    monkeypatch.setattr(Config, "TARANIS_PROVIDER_IP", "192.0.2.1")
    previous = {"after": 4}
    requests_mock.get(
        endpoint,
        json={
            "enabled": True,
            "max_bytes": 1024,
            "generation": "initial",
            "url": provider,
            "token": "test",
            "position": previous,
            "days": None,
        },
    )
    page = {"position": {"after": 5}, "records": [], "caught_up": True}
    feed = requests_mock.get(provider + "/api/taranis-connector/v1/feed", [{"json": page}, {"content": b"x" * 1025}, {"json": page}])
    apply = requests_mock.post(endpoint, [{"status_code": 413}, {"status_code": final_status, "json": {"caught_up": True}}, {"json": {}}])
    if final_status == 413:
        with pytest.raises(RuntimeError, match="One feed record"):
            pull()
        assert apply.last_request.json() == {"generation": "initial", "previous": previous, "failed": "too_large"}
    else:
        pull()
        assert apply.call_count == 2
    assert [r.qs["limit"] for r in feed.request_history] == [["50"], ["10"], ["1"]]
    assert all(json.loads(r.qs["position"][0]) == previous for r in feed.request_history)
    assert all(r.json()["previous"] == previous for r in apply.request_history)
