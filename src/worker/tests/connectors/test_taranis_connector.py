import json

import pytest

from worker.config import Config
from worker.connectors.taranis_connector import pull


@pytest.mark.parametrize("final_status", [200, 413])
def test_pull_retries_oversized_page_from_last_saved_position(requests_mock, final_status):
    endpoint = f"{Config.TARANIS_CORE_URL}/taranis-connector/worker"
    provider = "http://provider.test"
    previous = {"after": 4}
    requests_mock.get(
        endpoint,
        json={
            "enabled": True,
            "max_bytes": 4096,
            "generation": "initial",
            "url": provider,
            "token": "test",
            "position": previous,
            "days": None,
        },
    )
    # One large record fits by itself. The next page should still start at full size.
    page = {"position": {"after": 5}, "records": [{"title": "x" * 512}], "caught_up": False}
    done = {"position": {"after": 6}, "records": [], "caught_up": True}
    feed = requests_mock.get(
        provider + "/api/taranis-connector/v1/feed", [{"json": page}, {"content": b"x" * 4097}, {"json": page}, {"json": done}]
    )
    apply = requests_mock.post(endpoint, [{"status_code": 413}, {"status_code": final_status, "json": page}, {"json": done}])
    if final_status == 413:
        with pytest.raises(RuntimeError, match="One feed record"):
            pull()
        assert apply.last_request.json() == {"generation": "initial", "previous": previous, "failed": "too_large"}
    else:
        pull()
        assert feed.last_request.qs["limit"] == ["50"]
        assert json.loads(feed.last_request.qs["position"][0]) == apply.last_request.json()["previous"] == page["position"]
    assert [r.qs["limit"] for r in feed.request_history[:3]] == [["50"], ["10"], ["1"]]
    assert all(json.loads(r.qs["position"][0]) == previous for r in feed.request_history[:3])
    assert all(r.json()["previous"] == previous for r in apply.request_history[:2])
