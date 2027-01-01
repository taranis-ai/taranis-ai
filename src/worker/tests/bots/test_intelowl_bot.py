from typing import Any
from unittest.mock import patch

import pytest
from models.types import TLPLevel
from rq.timeouts import JobTimeoutException

from worker import bots


class FakeIntelOwlClient:
    def __init__(self, expected_submissions: int = 2) -> None:
        self.expected_submissions = expected_submissions
        self.submissions: list[tuple[str, dict[str, Any]]] = []

    def send_observable_analysis_request(self, observable_name: str, **kwargs: Any) -> dict[str, Any]:
        self.submissions.append((observable_name, kwargs))
        return {"job_id": len(self.submissions), "status": "accepted"}

    def get_job_by_id(self, job_id: str) -> dict[str, Any]:
        assert len(self.submissions) == self.expected_submissions
        return {
            "id": job_id,
            "status": "reported_without_fails",
            "analyzer_reports": [{"name": "NVD_CVE", "status": "success", "report": {"score": 9.8}}],
        }


@pytest.mark.parametrize("deadline_phase", [None, "send_observable_analysis_request", "get_job_by_id"])
def test_intelowl_bot_submits_unique_tagged_observables_before_polling(monkeypatch: Any, deadline_phase: str | None) -> None:
    stories = [
        {
            "id": "story-1",
            "news_items": [
                {
                    "id": "news-1",
                    "tlp_level": "clear",
                    "content": "1.2.3.4 is not an IOC until tagged",
                    "tags": [
                        {"name": "CVE-2024-1234", "tag_type": "cves"},
                        {"name": "analyst@example.com", "tag_type": "email"},
                    ],
                },
            ],
            "tlp_level": "clear",
        },
        {"id": "story-2", "news_items": [{"id": "news-2", "tlp_level": "clear", "tags": [{"name": "CVE-2024-1234", "tag_type": "cves"}]}]},
    ]
    client = FakeIntelOwlClient()
    bot = bots.IntelOwlBot()
    monkeypatch.setattr(bot.core_api, "get_stories", lambda filter_data: stories)
    monkeypatch.setattr(bot.core_api, "get_iocs", lambda iocs: {"items": []})
    monkeypatch.setattr(bot, "_create_client", lambda *args: client)
    bot.poll_delay_seconds = 0

    parameters = {
        "INTEL_OWL_URL": "https://intelowl.example",
        "INTEL_OWL_API_KEY": "secret-token",
        "filter": {"story_ids": ["story-1", "story-2"]},
    }
    if deadline_phase:
        with patch.object(client, deadline_phase, side_effect=JobTimeoutException("private details")), pytest.raises(JobTimeoutException):
            bot.execute(parameters)
        return
    result = bot.execute(parameters)

    assert [call[0] for call in client.submissions] == ["CVE-2024-1234", "analyst@example.com"]
    assert client.submissions[0][1]["analyzers_requested"] == ["NVD_CVE", "Vulners"]
    assert client.submissions[1][1]["analyzers_requested"] == ["EmailRep", "HaveIBeenPwned"]
    assert result["enrichments"][0]["analyzers"][0]["report"] == {"score": 9.8}


def test_intelowl_submits_clear_item_alongside_red_item_in_same_story(monkeypatch: Any) -> None:
    story = {
        "id": "story",
        "tlp_level": "red",
        "news_items": [
            {"id": "public", "tlp_level": "clear", "tags": [{"name": "example.org", "tag_type": "domain"}]},
            {"id": "restricted", "tlp_level": "red", "tags": [{"name": "private.org", "tag_type": "domain"}]},
        ],
    }
    bot = bots.IntelOwlBot()
    client = FakeIntelOwlClient(1)
    monkeypatch.setattr(bot.core_api, "get_stories", lambda filter_data: [story])
    monkeypatch.setattr(bot.core_api, "get_iocs", lambda iocs: {"items": []})
    monkeypatch.setattr(bot, "_create_client", lambda *args: client)

    bot.execute({"INTEL_OWL_URL": "https://intelowl.example", "INTEL_OWL_API_KEY": "secret-token", "filter": {"story_ids": ["story"]}})

    assert [(name, kwargs["tlp"]) for name, kwargs in client.submissions] == [("example.org", "CLEAR")]


@pytest.mark.parametrize(
    ("levels", "override", "settings", "expected"),
    [
        (["clear"], None, {}, "CLEAR"),
        (["clear"], "", {}, "CLEAR"),
        (["green"], None, {}, None),
        (["amber"], None, {"MAX_TLP": "amber", "INTEL_OWL_TLP": "CLEAR"}, "AMBER"),
        (["clear"], None, {"INTEL_OWL_TLP": "GREEN"}, "GREEN"),
        (["clear", "red"], None, {}, None),
        (["red", "clear"], None, {}, None),
        (["red", "clear"], None, {"MAX_TLP": "red"}, "RED"),
        (["clear", None], None, {"MAX_TLP": "red"}, None),
        (["amber+strict"], None, {"MAX_TLP": "amber"}, None),
        (["amber+strict"], None, {"MAX_TLP": "amber+strict"}, "RED"),
        (["clear"], "red", {}, None),
        (["clear"], "red", {"MAX_TLP": "red"}, "RED"),
        (["clear"], "unknown", {"MAX_TLP": "red"}, None),
        (["red"], "clear", {}, None),
    ],
)
def test_intelowl_indicator_tlp(
    monkeypatch: Any, levels: list[str | None], override: str | None, settings: dict[str, str], expected: str | None
) -> None:
    items = [
        {"id": str(index), "tlp_level": level, "tags": [{"name": "example.org", "tag_type": "domain"}]}
        for index, level in enumerate(levels)
    ]
    attributes = {"tlp_override": {"value": override}} if override is not None else {}
    story_level = TLPLevel.get_most_restrictive_tlp(
        [level for value in [*levels, override] if value and (level := TLPLevel.get_tlp_level(value))]
    )
    bot = bots.IntelOwlBot()
    bot.pipeline_stories = [{"id": "story", "tlp_level": story_level.value, "attributes": attributes, "news_items": items}]
    submissions = [("example.org", expected)] if expected else []
    client = FakeIntelOwlClient(len(submissions))
    monkeypatch.setattr(bot.core_api, "get_iocs", lambda iocs: {"items": []})
    monkeypatch.setattr(bot, "_create_client", lambda *args: client)

    bot.execute({"INTEL_OWL_URL": "https://intelowl.example", "INTEL_OWL_API_KEY": "secret-token", **settings})

    assert [(name, kwargs["tlp"]) for name, kwargs in client.submissions] == submissions
