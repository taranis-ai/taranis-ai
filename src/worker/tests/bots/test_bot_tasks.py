"""Tests for bot task execution and result handling."""

import asyncio
import json
import traceback
from functools import partial
from unittest.mock import patch

# pyright: reportMissingParameterType=false
import pytest
from fakeredis import FakeRedis
from llm_bot.client import LLMClient, UpstreamLLMError
from llm_bot.decisions_client import DecisionsClient
from models.task import TaskResult
from niquests.exceptions import RequestException, Timeout
from rq import Queue, Retry, SimpleWorker
from rq.job import Job
from rq.timeouts import JobTimeoutException

import worker.bots
from worker.bots.bot_tasks import bot_pipeline_task, bot_task
from worker.config import Config
from worker.core_api import CoreApi, build_success_task_result


BOT_CLASS_NAMES = [
    "AnalystBot",
    "GroupingBot",
    "TaggingBot",
    "WordlistBot",
    "NLPBot",
    "StoryBot",
    "IOCBot",
    "SummaryBot",
    "SentimentAnalysisBot",
    "CyberSecClassifierBot",
]
DECISIONS_BOTS = {"cybersec_classifier_bot", "sentiment_analysis_bot"}


@pytest.fixture
def current_job(monkeypatch):
    job = Job.create(bot_task, id="test-job-123", connection=FakeRedis())
    job.number_of_retries = 0
    job.save()
    monkeypatch.setattr("worker.bots.bot_tasks.get_current_job", lambda: job)
    return job


@pytest.fixture
def no_current_job(monkeypatch):
    monkeypatch.setattr("worker.bots.bot_tasks.get_current_job", lambda: None)


@pytest.fixture
def bot_config():
    """Sample bot configuration."""
    return {
        "id": "bot-456",
        "type": "wordlist_bot",
        "name": "Test Bot",
        "parameters": {"ITEM_FILTER": "limit=5"},
    }


@pytest.fixture
def stub_bots(monkeypatch):
    class DummyBot:
        _execute_impl = staticmethod(lambda params: {"message": "ok"})

        def get_stories(self, params):
            return []

        def execute(self, params):
            return type(self)._execute_impl(params)

    for class_name in BOT_CLASS_NAMES:
        monkeypatch.setattr(worker.bots, class_name, DummyBot)

    return DummyBot


class TestBotTask:
    """Tests for bot_task function."""

    @pytest.mark.parametrize(
        ("status_code", "body", "reason", "retryable"),
        [(200, {"answers": {}}, "llm_invalid_output", False), (503, {"error": "private provider detail"}, "bot_service_unavailable", True)],
    )
    def test_decisions_response_failures(self, current_job, requests_mock, status_code, body, reason, retryable):
        endpoint = {"name": "Test", "base_url": "https://llm.test/v1/systemone", "api_format": "systemone"}
        requests_mock.get(
            f"{Config.TARANIS_CORE_URL}/worker/bots/bot-456",
            json={"type": "sentiment_analysis_bot", "parameters": {}, "llm_endpoint": endpoint},
        )
        requests_mock.get(
            f"{Config.TARANIS_CORE_URL}/worker/stories",
            json=[{"id": "story-1", "tags": {}, "news_items": [{"id": "item-1", "title": "Story", "content": "Content"}]}],
        )
        provider = requests_mock.post(endpoint["base_url"], status_code=status_code, json=body)
        saved = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

        with pytest.raises(RuntimeError):
            bot_task("bot-456")

        assert provider.call_count == 1
        result = saved.last_request.json()["result"]
        assert (result["reason"], result["retryable"]) == (reason, retryable)

    @pytest.mark.parametrize(
        "failure", [RequestException("private provider detail"), UpstreamLLMError("private provider detail"), None, "unconfigured"]
    )
    @pytest.mark.parametrize("bot_type", ["story_bot", "summary_bot", "nlp_bot", "sentiment_analysis_bot", "cybersec_classifier_bot"])
    def test_llm_bot_failure_is_safe(self, current_job, requests_mock, failure, bot_type):
        requests_mock.real_http = False
        uses_decisions = bot_type in {"cybersec_classifier_bot", "sentiment_analysis_bot"}
        requests_mock.get(
            f"{Config.TARANIS_CORE_URL}/worker/bots/bot-456",
            json={
                "type": bot_type,
                "parameters": {},
                "llm_endpoint": None
                if failure == "unconfigured"
                else {
                    "name": "Test",
                    "base_url": "https://llm.test/v1",
                    "api_format": "systemone" if uses_decisions else "responses",
                },
            },
        )
        requests_mock.get(
            f"{Config.TARANIS_CORE_URL}/worker/stories",
            json=[{"id": "story-1", "tags": {}, "news_items": [{"id": "item-1", "title": "Story", "content": "Content"}]}],
        )
        saved = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})
        client, method = (DecisionsClient, "create_decision") if uses_decisions else (LLMClient, "create_response")
        invalid_output = {
            "cybersec_classifier_bot": {"category": {"invalid": "private invalid provider output"}},
            "sentiment_analysis_bot": {"sentiment": {"positive": 2.0, "neutral": 0.0, "negative": 0.0}},
        }.get(bot_type, {"output_text": "private invalid provider output"})
        with (
            patch.object(client, method, autospec=True, side_effect=failure, return_value=invalid_output),
            pytest.raises(RuntimeError) as exc_info,
        ):
            bot_task("bot-456")

        formatted_error = "".join(traceback.format_exception(exc_info.value))
        assert "private provider detail" not in formatted_error
        assert "private invalid provider output" not in formatted_error
        task_data = saved.last_request.json()
        assert task_data["status"] == "FAILURE"
        if failure == "unconfigured":
            assert task_data["result"]["reason"] == "llm_not_configured"
            assert task_data["result"]["retryable"] is False
            assert "Admin Settings > LLM Endpoints" in task_data["result"]["message"]
        else:
            assert task_data["result"]["reason"] == ("bot_service_unavailable" if failure else "llm_invalid_output")
            assert task_data["result"]["retryable"] is bool(failure)
            if failure:
                assert task_data["result"]["message"] == (
                    "Bot service is unavailable. Check its configured endpoint and ensure the service is running."
                )
        assert "private" not in str(task_data["result"])
        assert not any("/worker/llm-endpoints/" in req.url for req in requests_mock.request_history)

    def test_bot_task_success_passes_result_dict(self, current_job, requests_mock, bot_config, stub_bots):
        """Test that bot_task passes the full result dict to CoreApi.save_task_result on success."""
        requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/bots/bot-456", json=bot_config)
        requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "ok"})

        # Mock bot execution result - bot returns a flat result payload
        bot_execution_result = {
            "tagged_items": 5,
            "tags_applied": ["malware", "apt"],
            "news_items": [{"id": "item1"}, {"id": "item2"}],
        }
        stub_bots._execute_impl = staticmethod(lambda params: bot_execution_result)

        # Execute
        result = bot_task("bot-456", {"story_id": "123"})

        # Verify result dict (not message string) is saved
        put_calls = [req for req in requests_mock.request_history if req.method == "POST" and req.url.endswith("/tasks")]
        assert len(put_calls) == 1
        task_data = put_calls[0].json()
        assert task_data["id"] == "test-job-123"
        assert task_data["task"] == "bot_bot-456"
        assert task_data["status"] == "SUCCESS"
        assert task_data["worker_id"] == "bot-456"
        assert task_data["worker_type"] == "WORDLIST_BOT"
        assert isinstance(task_data["result"], dict)
        assert task_data["result"] == {
            "message": "Bot bot-456 executed successfully",
            "reason": None,
            "retryable": False,
            "data": {
                "bot_id": "bot-456",
                "filter": {"story_id": "123"},
                "trigger_dependents": True,
                "bot_stages": [{"bot_id": "bot-456", "bot_type": "WORDLIST_BOT", "story_ids": [], "result": bot_execution_result}],
                "story_revisions": {},
                "result": bot_execution_result,
            },
        }

        # Verify return value includes worker metadata
        assert result["worker_id"] == "bot-456"
        assert result["worker_type"] == "WORDLIST_BOT"
        assert result["tagged_items"] == 5
        assert result["tags_applied"] == ["malware", "apt"]
        assert result["news_items"] == [{"id": "item1"}, {"id": "item2"}]

    def test_bot_task_not_found_wraps_error_in_dict(self, current_job, requests_mock):
        """Test that bot_task wraps error messages in dict when bot not found."""
        requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/bots/bot-999", status_code=404, json={"error": "not found"})
        requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

        # Execute and expect exception
        with pytest.raises(ValueError, match="Bot with id bot-999 not found"):
            bot_task("bot-999")

        put_calls = [req for req in requests_mock.request_history if req.method == "POST" and req.url.endswith("/tasks")]
        assert len(put_calls) == 1
        task_data = put_calls[0].json()
        assert task_data["status"] == "FAILURE"
        assert task_data["worker_id"] == "bot-999"
        assert task_data["worker_type"] == "BOT_TASK"
        assert isinstance(task_data["result"], dict)
        assert task_data["result"]["message"] == "Bot with id bot-999 not found"
        assert task_data["result"]["reason"] == "bot_not_found"
        assert task_data["result"]["data"] == {"bot_id": "bot-999", "filter": None, "trigger_dependents": True}

    def test_bot_task_exception_wraps_error_in_dict(self, current_job, requests_mock, bot_config, stub_bots):
        """Test that bot_task does not expose unexpected exception messages."""
        requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/bots/bot-456", json=bot_config)
        requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

        def _raise(*_):
            raise RuntimeError("Bot execution crashed")

        stub_bots._execute_impl = staticmethod(_raise)

        # Execute and expect exception
        with pytest.raises(RuntimeError, match="Bot execution crashed"):
            bot_task("bot-456")

        # Verify error is wrapped in dict
        put_calls = [req for req in requests_mock.request_history if req.method == "POST" and req.url.endswith("/tasks")]
        assert len(put_calls) == 1
        task_data = put_calls[0].json()
        assert task_data["status"] == "FAILURE"
        assert task_data["worker_id"] == "bot-456"
        assert task_data["worker_type"] == "WORDLIST_BOT"
        assert isinstance(task_data["result"], dict)
        assert task_data["result"]["message"] == "Bot execution failed"
        assert task_data["result"]["reason"] == "bot_execution_failed"

    def test_bot_task_none_result_is_reported_as_failure(self, current_job, requests_mock, bot_config, stub_bots):
        requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/bots/bot-456", json=bot_config)
        requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})
        stub_bots._execute_impl = staticmethod(lambda params: None)

        with pytest.raises(RuntimeError, match="Bot bot-456 returned no result"):
            bot_task("bot-456")

        put_calls = [req for req in requests_mock.request_history if req.method == "POST" and req.url.endswith("/tasks")]
        assert len(put_calls) == 1
        task_data = put_calls[0].json()
        assert task_data["status"] == "FAILURE"
        assert task_data["worker_id"] == "bot-456"
        assert task_data["worker_type"] == "WORDLIST_BOT"
        assert task_data["result"] == {
            "message": "Bot bot-456 returned no result",
            "reason": "bot_empty_result",
            "retryable": False,
            "data": {"bot_id": "bot-456", "filter": None, "trigger_dependents": True},
        }

    def test_bot_task_can_suppress_dependent_triggers(self, current_job, requests_mock, bot_config, stub_bots):
        requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/bots/bot-456", json=bot_config)
        requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "ok"})
        stub_bots._execute_impl = staticmethod(lambda params: {"tagged_items": 1})

        bot_task("bot-456", {"SOURCE": "source-1"}, trigger_dependents=False)

        put_calls = [req for req in requests_mock.request_history if req.method == "POST" and req.url.endswith("/tasks")]
        task_data = put_calls[0].json()
        assert task_data["result"]["data"] == {
            "bot_id": "bot-456",
            "filter": {"SOURCE": "source-1"},
            "trigger_dependents": False,
            "bot_stages": [{"bot_id": "bot-456", "bot_type": "WORDLIST_BOT", "story_ids": [], "result": {"tagged_items": 1}}],
            "story_revisions": {},
            "result": {"tagged_items": 1},
        }

    def test_bot_task_without_job_uses_fallback_id(self, no_current_job, requests_mock, bot_config, stub_bots):
        """Test that bot_task uses fallback task_id when no RQ job exists."""
        requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/bots/bot-789", json=bot_config)
        requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})
        stub_bots._execute_impl = staticmethod(lambda params: {"message": "success"})

        # Execute
        bot_task("bot-789")

        # Verify fallback ID is used
        put_calls = [req for req in requests_mock.request_history if req.method == "POST" and req.url.endswith("/tasks")]
        assert len(put_calls) == 1
        task_data = put_calls[0].json()
        assert task_data["id"] == "bot_bot-789"


@pytest.mark.parametrize("batch", [False, True])
def test_pipeline_downloads_union_once_and_summary_sees_merged_items(current_job, requests_mock, monkeypatch, batch):
    current_job.meta = {"user_id": "user-1"}
    monkeypatch.setattr("worker.core_api.get_current_job", lambda: current_job)
    bot_types = {"ner": "nlp_bot", "analyst": "analyst_bot", "cluster": "story_bot", "summary": "summary_bot"}
    endpoint = {"name": "Provider", "base_url": "https://llm.test/v1", "model": "test-model"}
    batch_endpoint = {**endpoint, "processing_mode": "openrouter_batch"} if batch else endpoint
    configurations = []
    for bot_id, bot_type in bot_types.items():
        configurations.append(
            requests_mock.get(
                f"{Config.TARANIS_CORE_URL}/worker/bots/{bot_id}",
                json={
                    "id": bot_id,
                    "type": bot_type,
                    "parameters": {"REGULAR_EXPRESSION": "finding", "ATTRIBUTE_NAME": "CVE"} if bot_id == "analyst" else {},
                    "llm_endpoint": endpoint if bot_id == "ner" else batch_endpoint,
                },
            )
        )
    stories = [
        {
            "id": f"story-{number}",
            "revision": 0,
            "attributes": {},
            "news_items": [
                {
                    "id": f"item-{number}",
                    "title": f"Item {number}",
                    "content": "CVE-2026-1234",
                    "review": "",
                    "tags": [],
                    "attributes": [],
                }
            ],
        }
        for number in (1, 2)
    ]
    download = requests_mock.post(
        f"{Config.TARANIS_CORE_URL}/worker/bot-pipeline/stories",
        json={
            "stories": stories,
            "selected": {bot_id: [story["id"] for story in stories] for bot_id in bot_types},
            "revisions": {story["id"]: 0 for story in stories},
        },
    )
    submission = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"status": "SUCCESS"})

    uploads = requests_mock.put(f"{Config.TARANIS_CORE_URL}/worker/tags?replace=false", json={"message": "Tags updated"})
    outputs = [
        {"output_text": '{"Microsoft": "ORG"}'},
        {"output_text": '{"Microsoft": "ORG"}'},
        {
            "output_text": json.dumps(
                {
                    "cluster_ids": {"event_clusters": [[1, 2]]},
                    "cluster_reasons": [{"story_ids": [1, 2], "reason": "Same event"}],
                    "message": "Grouped",
                }
            )
        },
        {"output_text": '{"summary": "Combined summary"}'},
        {"output_text": '{"title": "Combined title"}'},
    ]
    with patch.object(LLMClient, "create_response", autospec=True, side_effect=outputs) as provider:
        if batch:
            batches = requests_mock.post(
                f"{endpoint['base_url']}/batches",
                [{"json": {"id": name}, "status_code": 202} for name in ("cluster", "summary", "title")],
            )
            for name, output in zip(("cluster", "summary", "title"), outputs[2:], strict=True):
                requests_mock.get(
                    f"{endpoint['base_url']}/batches/{name}",
                    json={
                        "status": "completed",
                        "results": [{"custom_id": "1" if name == "title" else "0", "response": {"status_code": 200, "body": output}}],
                    },
                )
            assert isinstance(bot_pipeline_task(list(bot_types), {"SOURCE": "source-1"}), Retry)
            assert submission.call_count == 0
            assert len(current_job.meta["bot_pipeline"]["stages"]) == 2
            cluster_input = batches.request_history[0].json()["requests"][0]["body"]["input"][1]["content"]
            current_job.meta = json.loads(json.dumps(current_job.meta))
            assert isinstance(bot_pipeline_task(list(bot_types), {"SOURCE": "source-1"}), Retry)
            assert submission.call_count == 0
            assert len(current_job.meta["bot_pipeline"]["stages"]) == 3
            summary_input = batches.request_history[1].json()["requests"][0]["body"]["input"][1]["content"]
            current_job.meta = json.loads(json.dumps(current_job.meta))
            result = bot_pipeline_task(list(bot_types), {"SOURCE": "source-1"})
            assert provider.await_count == 2
            assert batches.call_count == 3
        else:
            result = bot_pipeline_task(list(bot_types), {"SOURCE": "source-1"})
            assert provider.await_count == 5
            cluster_input = provider.call_args_list[2].args[2]
            summary_input = provider.call_args_list[3].args[2]

    assert result["stories"] == 2
    assert download.call_count == 1
    assert uploads.call_count == 2
    assert [request.json() for request in uploads.request_history] == [
        {"item-1": {"Microsoft": "ORG"}},
        {"item-2": {"Microsoft": "ORG"}},
    ]
    assert all(config.call_count == 1 for config in configurations)
    assert json.loads(cluster_input)["stories"][0]["tags"] == {"Microsoft": "ORG"}
    assert "Item 1" in summary_input and "Item 2" in summary_input
    assert submission.call_count == 1
    payload = submission.request_history[0].json()
    assert payload["id"] == current_job.id
    assert payload["user_id"] == current_job.meta["user_id"]
    assert [stage["bot_type"] for stage in payload["result"]["data"]["bot_stages"]] == [
        "NLP_BOT",
        "ANALYST_BOT",
        "STORY_BOT",
        "SUMMARY_BOT",
    ]
    assert payload["result"]["data"]["story_revisions"] == {"story-1": 1, "story-2": 1}
    assert [stage["story_ids"] for stage in payload["result"]["data"]["bot_stages"]] == [
        ["story-1", "story-2"],
        ["story-1", "story-2"],
        ["story-1", "story-2"],
        ["story-1"],
    ]
    assert payload["result"]["data"]["bot_stages"][-1]["result"]["changes"]["story_updates"] == {
        "story-1": {"summary": "Combined summary", "title": "Combined title"}
    }
    assert current_job.meta == {"user_id": "user-1"}
    assert all("/worker/stories" not in request.url and "/bots/story/" not in request.url for request in requests_mock.request_history)


@pytest.mark.parametrize("redundant_overlap", [False, True])
def test_pipeline_submits_surviving_group_ids(current_job, requests_mock, redundant_overlap):
    stories = [
        {
            "id": story_id,
            "revision": 0,
            "tlp_level": "red" if story_id == "B" else "green",
            "tags": {story_id: {"name": story_id, "tag_type": "misc"}},
            "news_items": [
                {
                    "id": f"{story_id}-{index}",
                    "images": [{"id": f"image-{story_id}-{index}", "mime_type": "image/png"}],
                    "title": "",
                    "content": f"CVE-2026-{cve}",
                    "tags": [{"name": story_id, "tag_type": "misc"}],
                }
                for index, cve in enumerate(cves)
            ],
        }
        for story_id, cves in (
            ("A", ["1111", "3333"] if redundant_overlap else ["1111"]),
            ("B", ["1111", "1111", "2222"]),
            ("C", ["2222", "3333"] if redundant_overlap else ["2222"]),
        )
    ]
    for bot_id in ("group", "regroup"):
        requests_mock.get(
            f"{Config.TARANIS_CORE_URL}/worker/bots/{bot_id}",
            json={"id": bot_id, "type": "grouping_bot", "parameters": {"REGULAR_EXPRESSION": r"CVE-\d{4}-\d{4,7}"}},
        )
    requests_mock.get(
        f"{Config.TARANIS_CORE_URL}/worker/bots/cluster",
        json={"id": "cluster", "type": "story_bot", "parameters": {}, "llm_endpoint": {"name": "Cluster", "base_url": "https://llm.test/v1"}},
    )
    requests_mock.get(
        f"{Config.TARANIS_CORE_URL}/worker/bots/captions",
        json={"id": "captions", "type": "image2text_bot", "parameters": {}},
    )
    requests_mock.post(
        f"{Config.TARANIS_CORE_URL}/worker/bot-pipeline/stories",
        json={
            "stories": stories,
            "selected": {"group": ["A", "B", "C"], "regroup": ["A", "B", "C"], "cluster": ["A", "B", "C"], "captions": ["A", "C"]},
            "revisions": {story["id"]: 0 for story in stories},
        },
    )
    submission = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"status": "SUCCESS"})

    with patch.object(LLMClient, "create_response", autospec=True) as provider:
        provider.return_value = {"output_text": '{"cluster_ids": {"event_clusters": [[1]]}, "cluster_reasons": [], "message": "Done"}'}
        bot_pipeline_task(["group", "regroup", "cluster", "captions"])
    assert json.loads(provider.call_args.args[2])["stories"][0]["tags"] == {"A": "misc", "B": "misc", "C": "misc"}

    assert submission.call_count == 1
    payload = submission.last_request.json()
    assert payload["status"] == "SUCCESS"
    first, second, cluster, captions = payload["result"]["data"]["bot_stages"]
    assert first["result"]["changes"]["groups"] == [["A", "B"], ["A", "C"]]
    assert second["story_ids"] == ["A"]
    assert second["result"]["changes"]["groups"] == []
    assert cluster["story_ids"] == ["A"]
    assert captions["story_ids"] == [] and captions["result"]["changes"] == {"image_descriptions": {}}
    assert all("/worker/images/" not in request.url for request in requests_mock.request_history)
    assert current_job.meta == {}


@pytest.mark.parametrize(
    "failure, reason",
    [
        (JobTimeoutException("private timeout details"), "job_timeout"),
        (Timeout("private provider details"), "llm_request_timeout"),
        ("save", "tag_save_failed"),
        (RequestException("private Core details"), "tag_save_failed"),
    ],
)
@pytest.mark.parametrize("bot_type", ["nlp_bot", "wordlist_bot", "ioc_bot", "tagging_bot"])
@pytest.mark.parametrize("pipeline", [False, True])
def test_tagging_bots_save_completed_items_before_failure(current_job, requests_mock, failure, reason, bot_type, pipeline):
    expected_first, expected_last = {
        "nlp_bot": ({"Microsoft": "ORG"}, {"Apple": "ORG"}),
        "wordlist_bot": ({"Microsoft": "ORG"}, {"Apple": "ORG"}),
        "ioc_bot": ({"CVE-2026-1111": "cves"}, {"CVE-2026-2222": "cves"}),
        "tagging_bot": (["Microsoft"], ["Apple"]),
    }[bot_type]
    endpoint = {"name": "NER", "base_url": "https://llm.test/v1"}
    story = {
        "id": "story-1",
        "revision": 0,
        "news_items": [
            {"id": "item-1", "title": "", "content": "Microsoft CVE-2026-1111"},
            {"id": "item-2", "title": "", "content": ""},
            {"id": "item-3", "title": "", "content": "Apple CVE-2026-2222"},
        ],
    }
    requests_mock.get(
        f"{Config.TARANIS_CORE_URL}/worker/bots/ner",
        json={
            "id": "ner",
            "type": bot_type,
            "parameters": {"REGULAR_EXPRESSION": "Microsoft|Apple"} if bot_type == "tagging_bot" else {},
            "llm_endpoint": endpoint,
        },
    )
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/stories", json=[story])
    requests_mock.post(
        f"{Config.TARANIS_CORE_URL}/worker/bot-pipeline/stories",
        json={"stories": [story], "selected": {"ner": [story["id"]]}, "revisions": {story["id"]: 0}},
    )
    run_bot = partial(bot_pipeline_task, ["ner"]) if pipeline else partial(bot_task, "ner")
    requests_mock.get(
        f"{Config.TARANIS_CORE_URL}/worker/word-lists?usage=4&with_entries=true",
        json={"items": [{"entries": [{"value": "Microsoft", "category": "ORG"}, {"value": "Apple", "category": "ORG"}]}]},
    )
    if bot_type != "nlp_bot" and isinstance(failure, Timeout):
        reason = "tag_save_failed"
    failed_upload = (
        {"exc": failure}
        if isinstance(failure, RequestException) or (bot_type != "nlp_bot" and isinstance(failure, Exception))
        else {"json": {"errors": {"item-3": "private Core details"}}, "status_code": 207}
    )
    uploads = requests_mock.put(
        f"{Config.TARANIS_CORE_URL}/worker/tags?replace=false",
        [
            {"json": {"message": "Tags updated"}},
            failed_upload,
        ],
    )
    submission = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"status": "FAILURE"})

    def response(*args, **kwargs):
        # The next inference must never start before the previous result has reached Core.
        if provider.await_count == 1:
            assert uploads.call_count == 0
            return {"output_text": '{"Microsoft": "ORG"}'}
        if provider.await_count == 2:
            assert uploads.call_count == 1
            return {"output_text": "{}"}
        assert uploads.call_count == 1
        if isinstance(failure, (JobTimeoutException, Timeout)):
            raise failure
        return {"output_text": '{"Apple": "ORG"}'}

    with patch.object(LLMClient, "create_response", autospec=True, side_effect=response) as provider:
        if reason == "job_timeout":
            retry = run_bot()
            assert isinstance(retry, Retry) and retry.intervals == [0]
            assert submission.call_count == 0
            current_job.meta = json.loads(json.dumps(current_job.meta))
            current_job.number_of_retries += 1
            # A later attempt must use the original configuration and snapshot.
            requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/bots/ner", status_code=500)
            requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/stories", status_code=500)
            requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/bot-pipeline/stories", status_code=500)
            uploads = requests_mock.put(f"{Config.TARANIS_CORE_URL}/worker/tags?replace=false", json={"message": "Tags updated"})
            provider.side_effect = [{"output_text": '{"Apple": "ORG"}'}]
            run_bot()
            assert provider.await_count == (4 if bot_type == "nlp_bot" else 0)
            assert uploads.call_count == 1
            assert uploads.last_request.json() == {"item-3": expected_last}
            assert submission.call_count == 1
            result = submission.last_request.json()
            assert result["status"] == "SUCCESS"
            assert result["result"]["data"]["story_revisions"] == {"story-1": 2}
            assert current_job.meta == {}
            return
        with pytest.raises(RuntimeError):
            run_bot()
    assert uploads.request_history[0].json() == {"item-1": expected_first}
    assert uploads.call_count == (1 if reason == "llm_request_timeout" else 2)
    assert submission.call_count == 1
    result = submission.last_request.json()
    assert result["status"] == "FAILURE"
    assert result["result"]["reason"] == reason
    assert result["result"]["retryable"] is (reason == "llm_request_timeout")
    assert "private" not in str(result)


@pytest.mark.parametrize("pipeline", [False, True])
def test_timeout_retries_stop_when_no_progress_is_made(current_job, requests_mock, pipeline):
    requests_mock.get(
        f"{Config.TARANIS_CORE_URL}/worker/bots/ner",
        json={"id": "ner", "type": "nlp_bot", "parameters": {}, "llm_endpoint": {"name": "NER", "base_url": "https://llm.test/v1"}},
    )
    story = {"id": "story-1", "revision": 0, "news_items": [{"id": "item-1", "title": "Title", "content": "Content"}]}
    if pipeline:
        requests_mock.post(
            f"{Config.TARANIS_CORE_URL}/worker/bot-pipeline/stories",
            json={"stories": [story], "selected": {"ner": [story["id"]]}, "revisions": {story["id"]: 0}},
        )
    else:
        requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/stories", json=[story])
    submission = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"status": "FAILURE"})
    with patch.object(LLMClient, "create_response", autospec=True, side_effect=JobTimeoutException("private details")):
        for _ in range(2):
            retry = bot_pipeline_task(["ner"]) if pipeline else bot_task("ner")
            assert isinstance(retry, Retry) and retry.intervals == [0]
            assert submission.call_count == 0
            current_job.number_of_retries += 1
            current_job.meta = json.loads(json.dumps(current_job.meta))
        with pytest.raises(JobTimeoutException):
            bot_pipeline_task(["ner"]) if pipeline else bot_task("ner")
    assert submission.call_count == 1
    result = submission.last_request.json()
    assert result["status"] == "FAILURE"
    assert result["result"]["reason"] == "job_timeout"
    assert "without progress" in result["result"]["message"]
    assert "private" not in str(result)


def test_rq_worker_immediately_resumes_pipeline_after_actual_deadline(requests_mock):
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/tasks/changed", status_code=503)
    requests_mock.get(
        f"{Config.TARANIS_CORE_URL}/worker/bots/ner",
        json={"id": "ner", "type": "nlp_bot", "parameters": {}, "llm_endpoint": {"name": "NER", "base_url": "https://llm.test/v1"}},
    )
    story = {
        "id": "story-1",
        "revision": 0,
        "news_items": [{"id": f"item-{number}", "title": "Title", "content": "Content"} for number in (1, 2, 3)],
    }
    snapshot = requests_mock.post(
        f"{Config.TARANIS_CORE_URL}/worker/bot-pipeline/stories",
        json={"stories": [story], "selected": {"ner": [story["id"]]}, "revisions": {story["id"]: 0}},
    )
    uploads = requests_mock.put(f"{Config.TARANIS_CORE_URL}/worker/tags?replace=false", json={"message": "Tags updated"})
    submission = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"status": "SUCCESS"})
    queue = Queue("bots", connection=FakeRedis())
    job = queue.enqueue(bot_pipeline_task, ["ner"], job_timeout=1, meta={"user_id": "user-1"})

    async def response(*args, **kwargs):
        if provider.await_count in {2, 4}:
            await asyncio.sleep(2)
        return {"output_text": '{"Microsoft": "ORG"}'}

    with patch.object(LLMClient, "create_response", autospec=True, side_effect=response) as provider:
        SimpleWorker([queue], connection=queue.connection).work(burst=True)
    job.refresh()
    assert job.is_finished
    assert job.number_of_retries == 2
    assert queue.count == 0
    assert queue.failed_job_registry.count == 0
    assert queue.scheduled_job_registry.count == 0
    assert snapshot.call_count == 1
    assert provider.await_count == 5
    assert uploads.call_count == 3
    assert submission.call_count == 1
    payload = submission.last_request.json()
    assert payload["status"] == "SUCCESS"
    assert payload["id"] == job.id
    assert payload["user_id"] == "user-1"
    assert payload["result"]["data"]["story_revisions"] == {"story-1": 3}
    assert job.meta == {"user_id": "user-1"}


class TestSaveTaskResult:
    """Tests for CoreApi.save_task_result helper."""

    def test_save_task_result_accepts_dict(self, requests_mock):
        """Test that save_task_result accepts a dict parameter."""
        result_dict = {"message": "IOC scan complete", "reason": None, "retryable": False, "data": {"iocs_found": 10}}

        requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})
        CoreApi().save_task_result("job-123", "bot_ioc", "SUCCESS", worker_id="bot-123", worker_type="IOC_BOT", **result_dict)

        put_calls = [req for req in requests_mock.request_history if req.method == "POST" and req.url.endswith("/tasks")]
        assert len(put_calls) == 1
        assert put_calls[0].json() == {
            "id": "job-123",
            "task": "bot_ioc",
            "worker_id": "bot-123",
            "worker_type": "IOC_BOT",
            "result": result_dict,
            "status": "SUCCESS",
        }

    def test_save_task_result_formats_payload_correctly(self, requests_mock):
        """Test that save_task_result formats the API payload correctly."""
        result = {"message": "Something went wrong", "reason": "bot_failure", "retryable": False, "data": None}

        requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})
        CoreApi().save_task_result("job-456", "bot_test", "FAILURE", **result)

        put_calls = [req for req in requests_mock.request_history if req.method == "POST" and req.url.endswith("/tasks")]
        assert len(put_calls) == 1
        task_data = put_calls[0].json()
        assert task_data["id"] == "job-456"
        assert task_data["task"] == "bot_test"
        assert task_data["result"] == result
        assert task_data["status"] == "FAILURE"

    def test_save_task_result_uses_current_job_user_id_when_missing(self, requests_mock, monkeypatch):
        class DummyJob:
            meta = {"user_id": "user-123", "name": "Summary · Story: story-1"}

        requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})
        monkeypatch.setattr("worker.core_api.get_current_job", lambda: DummyJob())

        CoreApi().save_task_result("job-user", "collector_task", "SUCCESS", message="ok")

        post_calls = [req for req in requests_mock.request_history if req.method == "POST" and req.url.endswith("/tasks")]
        assert len(post_calls) == 1
        assert post_calls[0].json()["user_id"] == "user-123"
        assert post_calls[0].json()["name"] == "Summary · Story: story-1"

    @pytest.mark.parametrize(
        "result_payload",
        [
            {"message": "", "reason": None, "retryable": False, "data": []},
            {"message": "done", "reason": None, "retryable": False, "data": False},
        ],
    )
    def test_save_task_result_preserves_direct_result_payloads(self, requests_mock, result_payload):
        requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

        CoreApi().save_task_result("job-direct", "collector_preview", "SUCCESS", result=result_payload)

        put_calls = [req for req in requests_mock.request_history if req.method == "POST" and req.url.endswith("/tasks")]
        assert len(put_calls) == 1
        assert put_calls[0].json()["result"] == result_payload

    def test_save_task_result_handles_api_failure_gracefully(self, requests_mock, caplog):
        """Test that save_task_result handles API call failures without raising."""
        requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", exc=RequestException("API connection failed"))

        assert CoreApi().save_task_result("job-789", "bot_error", "SUCCESS", message="data") is False

        # Verify error was logged
        assert any("Failed to save task result" in record.message for record in caplog.records)

    def test_save_task_result_handles_api_false_response(self, requests_mock):
        """Test that save_task_result handles False response from API."""
        requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", status_code=500, json={"error": "nope"})

        assert CoreApi().save_task_result("job-999", "bot_fail", "SUCCESS", message="data") is False

    def test_build_success_task_result_merges_dict_output(self):
        task_result = build_success_task_result(
            default_message="Published product",
            output={"message": "Published", "url": "https://example.com"},
            base_data={"product_id": "product-1"},
        )

        assert isinstance(task_result, TaskResult)
        assert task_result.model_dump(mode="json", exclude_none=False) == {
            "message": "Published",
            "reason": None,
            "retryable": False,
            "data": {
                "product_id": "product-1",
                "message": "Published",
                "url": "https://example.com",
            },
        }

    def test_build_success_task_result_keeps_nested_result_when_requested(self):
        task_result = build_success_task_result(
            default_message="Bot finished",
            output={"tagged_items": 5},
            base_data={"bot_id": "bot-1"},
            merge_dict_data=False,
        )

        assert isinstance(task_result, TaskResult)
        assert task_result.model_dump(mode="json", exclude_none=False) == {
            "message": "Bot finished",
            "reason": None,
            "retryable": False,
            "data": {
                "bot_id": "bot-1",
                "result": {"tagged_items": 5},
            },
        }

    def test_build_success_task_result_handles_none_output(self):
        task_result = build_success_task_result(
            default_message="Done",
            output=None,
            base_data={"bot_id": "bot-1"},
            none_message="Bot finished without details",
        )

        assert isinstance(task_result, TaskResult)
        assert task_result.model_dump(mode="json", exclude_none=False) == {
            "message": "Bot finished without details",
            "reason": None,
            "retryable": False,
            "data": {"bot_id": "bot-1"},
        }


@pytest.mark.parametrize(
    ("source_item_tlp", "source_override", "expected"),
    [
        ("clear", None, ["alpha.example", "bravo.example"]),
        ("red", None, ["alpha.example"]),
        ("clear", "red", []),
    ],
    ids=["all-clear", "red-item-only", "red-story-override"],
)
def test_intelowl_grouping_preserves_committed_story_tlp(current_job, requests_mock, source_item_tlp, source_override, expected):
    """The pipeline and a later manual run must honor the same merged Story override."""
    stories = [
        {
            "id": story_id,
            "revision": 0,
            "tlp_level": "red" if story_id == "B" and (source_item_tlp == "red" or source_override == "red") else "clear",
            "attributes": {"tlp_override": {"value": source_override}} if story_id == "B" and source_override else {},
            "news_items": [
                {
                    "id": f"item-{story_id}",
                    "tlp_level": source_item_tlp if story_id == "B" else "clear",
                    "title": "",
                    "content": "CVE-2026-1111",
                    "tags": [{"name": indicator, "tag_type": "domain"}],
                }
            ],
        }
        for story_id, indicator in [("A", "alpha.example"), ("B", "bravo.example")]
    ]
    requests_mock.get(
        f"{Config.TARANIS_CORE_URL}/worker/bots/group",
        json={"id": "group", "type": "grouping_bot", "parameters": {"REGULAR_EXPRESSION": r"CVE-\d{4}-\d{4,7}"}},
    )
    requests_mock.get(
        f"{Config.TARANIS_CORE_URL}/worker/bots/intelowl",
        json={
            "id": "intelowl",
            "type": "intel_owl_bot",
            "parameters": {"INTEL_OWL_URL": "https://intelowl.example", "INTEL_OWL_API_KEY": "synthetic-token", "MAX_TLP": "clear"},
        },
    )
    requests_mock.post(
        f"{Config.TARANIS_CORE_URL}/worker/bot-pipeline/stories",
        json={"stories": stories, "selected": {"group": ["A", "B"], "intelowl": ["A", "B"]}, "revisions": {"A": 0, "B": 0}},
    )
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/iocs", json={"items": []})
    submission = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"status": "SUCCESS"})
    with patch.object(worker.bots.IntelOwlBot, "_create_client") as create_client:
        client = create_client.return_value
        client.send_observable_analysis_request.return_value = {"status": "reported_without_fails"}
        bot_pipeline_task(["group", "intelowl"])
        grouped_calls = [call.args[0] for call in client.send_observable_analysis_request.call_args_list]
        client.reset_mock()
        # Core's StoryOperations transfers the most restrictive manual override to
        # the surviving Story, while a RED individual item alone is not an override.
        merged_story = {
            **stories[0],
            "attributes": stories[1]["attributes"],
            "tlp_level": stories[1]["tlp_level"],
            "news_items": stories[0]["news_items"] + stories[1]["news_items"],
        }
        manual = worker.bots.IntelOwlBot()
        manual.pipeline_stories = [merged_story]
        manual.execute({"INTEL_OWL_URL": "https://intelowl.example", "INTEL_OWL_API_KEY": "synthetic-token", "MAX_TLP": "clear"})
        manual_calls = [call.args[0] for call in client.send_observable_analysis_request.call_args_list]
    stages = submission.last_request.json()["result"]["data"]["bot_stages"]
    assert stages[0]["result"]["changes"]["groups"] == [["A", "B"]]
    assert stages[1]["story_ids"] == ["A"]
    assert manual_calls == expected
    assert grouped_calls == manual_calls
