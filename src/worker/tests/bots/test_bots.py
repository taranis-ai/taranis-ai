import json
from io import BytesIO
from unittest.mock import patch

import pytest
from llm_bot.client import LLMClient
from llm_bot.config import Config as LLMConfig
from llm_bot.decisions_client import DecisionsClient
from llm_bot.schemas import ClassifyResponse
from models.classification import CLASSIFICATION_CATEGORIES
from PIL import Image
from rq import Retry

from worker.bots.base_bot import BaseBot
from worker.bots.bot_tasks import bot_task
from worker.bots.image2text_bot import Image2TextAuthenticationError, Image2TextBot
from worker.bots.sentiment_analysis_bot import SentimentAnalysisBot
from worker.bots.tagging_content import _news_item_content_for_tagging
from worker.config import Config


@pytest.mark.parametrize(
    "parameters, expected",
    [
        (
            {"ITEM_FILTER": "timefrom=2026-07-01T00%3A00%3A00"},
            {"timefrom": "2026-07-01T00:00:00", "worker": True, "exclude_attr": "BASE_BOT"},
        ),
        ({"filter": {"timefrom": "2026-07-01T00:00:00"}}, {"timefrom": "2026-07-01T00:00:00", "worker": True, "exclude_attr": "BASE_BOT"}),
        ({"filter": {"STORY_IDS": ["selected-story"]}}, {"story_ids": ["selected-story"]}),
        (
            {"ITEM_FILTER": "range=week&limit=2", "filter": {"SOURCE": "source", "STORY_IDS": ["changed-story"], "skip_processed": True}},
            {"source": "source", "story_ids": ["changed-story"], "worker": True, "exclude_attr": "BASE_BOT"},
        ),
    ],
)
def test_bot_story_filters_preserve_scope(parameters, expected):
    filter_dict = BaseBot().get_filter_dict(parameters)

    assert filter_dict == expected


def test_ioc_bot(stories, story_get_mock, requests_mock):
    from worker import bots

    ioc_bot = bots.IOCBot()
    uploads = requests_mock.put(f"{Config.TARANIS_CORE_URL}/worker/tags?replace=false", json={"message": "Tags updated"})
    result = ioc_bot.execute()

    item = next(item for story in stories for item in story["news_items"] if "CVE-2023-5678" in item["content"])
    assert result[item["id"]] == {"CVE-2023-5678": "cves"}
    assert {item["id"]: result[item["id"]]} in [request.json() for request in uploads.request_history]


def test_story_bot_sends_only_cluster_fields_and_story_title():
    from llm_bot.schemas import StoryClusterItem
    from llm_bot.tasks.cluster import build_llm_story

    from worker.bots.story_bot import CLUSTER_ITEM_FIELDS, _cluster_story

    item = {
        "id": "item-1",
        "title": "",
        "content": "Lead text",
        "published": "2023-08-01T21:30:00+00:00",
        "link": "https://example.org/a",
        "attributes": [{"key": "secret", "value": "x"}],
        "images": [{"id": "img"}],
    }
    story = _cluster_story({"id": "s1", "title": "Fallback", "tags": {}, "news_items": [item], "summary": "ignored"})

    assert set(story) == {"id", "title", "tags", "news_items"}
    assert [set(news_item) for news_item in story["news_items"]] == [set(CLUSTER_ITEM_FIELDS)]
    summary = build_llm_story(StoryClusterItem.model_validate(story), 1)["summary"]
    assert summary == "Title: Fallback\nPublished: 2023-08-01 21:30\nSource: example.org\nLead: Lead text"


@pytest.mark.parametrize("enabled", [True, False])
def test_story_bot_clusters_via_library(stories, requests_mock, monkeypatch, enabled):
    from worker import bots

    endpoint = {
        "name": "Clustering",
        "base_url": "https://llm.test/v1",
        "api_key": "provider-key",
        "model": "cluster-model",
        "api_format": "chat_completions",
        "timeout": 120,
        "enabled": enabled,
    }
    later_item = {**stories[0]["news_items"][0], "title": "Later report", "published": "2023-08-02T09:00:00+00:00"}
    earliest_item = {
        **stories[0]["news_items"][0],
        "title": "First report",
        "link": "https://WWW.Example.org/advisory",
        "published": "2023-08-01T23:30:00+02:00",
        "content": "x" * 150,
    }
    input_stories = [
        {
            **stories[0],
            "summary": "Ignored story summary",
            "news_items": [later_item, earliest_item],
            "tags": {"security": {"name": "security", "tag_type": "misc"}},
        },
        {**stories[1], "title": "Story without items", "summary": None, "news_items": [], "tags": {}},
    ]
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/stories", json=input_stories)
    parameters = {"llm_endpoint": endpoint, "REQUESTS_TIMEOUT": 17}

    with patch.object(LLMClient, "create_response", autospec=True) as provider:
        if not enabled:
            from worker.llm import LLMConfigurationError

            with pytest.raises(LLMConfigurationError):
                bots.StoryBot().execute(parameters)
            provider.assert_not_called()
            return
        provider.return_value = {
            "output_text": json.dumps(
                {
                    "cluster_ids": {"event_clusters": [[1, 2]]},
                    "cluster_reasons": [{"story_ids": [1, 2], "reason": "Same event"}],
                    "message": "Processed",
                }
            )
        }
        result = bots.StoryBot().execute(parameters)

        assert result == {"message": "Processed", "changes": {"groups": [[story["id"] for story in input_stories]]}}
        provider.assert_awaited_once()
        client = provider.call_args.args[0]
        assert (client.base_url, client.api_key, client.model, client.api_mode, client.timeout) == (
            "https://llm.test/v1",
            "provider-key",
            "cluster-model",
            "chat_completions",
            17,
        )
        assert json.loads(provider.call_args.args[2]) == {
            "stories": [
                {
                    "id": 1,
                    "tags": {"security": "misc"},
                    "summary": f"Title: First report\nPublished: 2023-08-01 21:30\nSource: example.org\nLead: {'x' * 100}",
                },
                {"id": 2, "tags": {}, "summary": None},
            ]
        }

        provider.return_value = {
            "output_text": json.dumps({"cluster_ids": {"event_clusters": [[1], [2]]}, "cluster_reasons": [], "message": "Processed"})
        }
        assert bots.StoryBot().execute({"llm_endpoint": endpoint}) == {"message": "Processed. No clusters found."}
        assert provider.call_args.args[0].timeout == 120

        endpoint["model"] = ""
        endpoint["api_key"] = ""
        monkeypatch.setattr(LLMConfig, "LLM_MODEL", "ignored-environment-model")
        monkeypatch.setattr(LLMConfig, "LLM_API_KEY", "ignored-environment-key")
        bots.StoryBot().execute(parameters)
        assert provider.call_args.args[0].model == ""
        assert provider.call_args.args[0].api_key == ""

        provider.reset_mock()
        requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/stories", json=[])
        assert bots.StoryBot().execute(parameters) == {"message": "No new stories found"}
        provider.assert_not_awaited()


def test_analyst_bot_returns_meaningful_result_when_no_stories(monkeypatch):
    from worker import bots

    analyst_bot = bots.AnalystBot()
    monkeypatch.setattr(analyst_bot, "get_stories", lambda parameters: [])

    result = analyst_bot.execute({"REGULAR_EXPRESSION": "tag", "ATTRIBUTE_NAME": "label"})

    assert result == {"message": "No new stories found", "result": {}}


def test_news_item_content_for_tagging_handles_nullable_fields():
    news_item = {"title": None, "review": None, "content": "content"}

    assert _news_item_content_for_tagging(news_item) == "  content"
    assert _news_item_content_for_tagging(news_item, separator="\n") == "\n\ncontent"


def test_wordlist_bot_respects_false_override(monkeypatch):
    from worker import bots

    wordlist_bot = bots.WordlistBot()
    monkeypatch.setattr(wordlist_bot, "_get_word_list_entries", lambda: [{"value": "malware", "category": "new"}])
    monkeypatch.setattr(
        wordlist_bot,
        "get_stories",
        lambda _: [{"id": "story-1", "news_items": [{"id": "item-1", "content": "malware", "tags": {"malware": "existing"}}]}],
    )

    result = wordlist_bot.execute({"OVERRIDE_EXISTING_TAGS": False})

    assert result == {"item-1": {}}


def test_nlp_bot(stories, story_get_mock, requests_mock):
    from worker import bots

    endpoint = {"name": "NER", "base_url": "https://llm.test/v1", "timeout": 42}
    uploads = requests_mock.put(f"{Config.TARANIS_CORE_URL}/worker/tags?replace=false", json={"message": "Tags updated"})
    with patch.object(LLMClient, "create_response", autospec=True) as provider:
        provider.return_value = {"output_text": '{"Microsoft": "ORG"}'}
        result = bots.NLPBot().execute({"llm_endpoint": endpoint, "REQUESTS_TIMEOUT": 17})
        assert result == {item["id"]: {"Microsoft": "ORG"} for story in stories for item in story["news_items"]}
        assert story_get_mock.call_count == 1
        assert provider.await_count == sum(len(story["news_items"]) for story in stories)
        assert uploads.call_count == provider.await_count
        assert uploads.last_request.json() == {stories[-1]["news_items"][-1]["id"]: {"Microsoft": "ORG"}}
        assert provider.call_args.args[0].timeout == 17
        assert provider.call_args.args[2] == _news_item_content_for_tagging(stories[-1]["news_items"][-1], separator="\n")
        assert "Cybersecurity mode is disabled" in provider.call_args.args[1]

        cyber_story = {**stories[-1], "attributes": {"classification": {"value": "security incident"}}}
        requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/stories", json=[cyber_story])
        bots.NLPBot().execute({"llm_endpoint": endpoint})
        assert "Cybersecurity mode is enabled" in provider.call_args.args[1]
        assert provider.call_args.args[0].timeout == 42


@pytest.mark.parametrize("multiple_items", [True, False])
def test_summary_bot_uses_library(stories, requests_mock, multiple_items):
    from worker import bots

    story = {**stories[0], "news_items": [stories[0]["news_items"][0]]}
    if multiple_items:
        story["news_items"].append(stories[1]["news_items"][0])
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/stories", json=[story])
    endpoint = {
        "name": "Summary",
        "base_url": "https://summary.test/v1",
        "model": "summary-model",
        "api_key": "summary-key",
        "timeout": 42,
    }
    with patch.object(LLMClient, "create_response", autospec=True) as provider:
        provider.side_effect = [
            {"output_text": '{"summary": "Concise summary"}', "usage": {"total_tokens": 1}},
            {"output_text": '{"title": "Generated title"}', "usage": {"total_tokens": 2}},
        ]
        parameters = {"llm_endpoint": endpoint, "_llm_batch_state": {}}
        result = bots.SummaryBot().execute(parameters)
        assert result["message"] == "Summarized 1 stories"
        assert provider.await_count == (2 if multiple_items else 1)
        client = provider.call_args.args[0]
        assert (client.base_url, client.model, client.api_key, client.timeout) == (
            "https://summary.test/v1",
            "summary-model",
            "summary-key",
            42,
        )
        expected = {"summary": "Concise summary"}
        if multiple_items:
            expected["title"] = "Generated title"
        assert result["changes"] == {
            "story_updates": {story["id"]: expected},
        }
        usage = [{"total_tokens": 1}, {"total_tokens": 2}][: provider.await_count]
        assert parameters["_llm_batch_state"]["usage"] == usage
        # A resumed run reuses the saved responses and adds no usage.
        assert bots.SummaryBot().execute(parameters)["changes"] == result["changes"]
        assert parameters["_llm_batch_state"]["usage"] == usage


DECISIONS_USAGE = {"input_tokens": 80, "output_tokens": 1}


def test_classification_bot(stories, requests_mock):
    from worker import bots

    assert tuple(field.alias or name for name, field in ClassifyResponse.model_fields.items()) == CLASSIFICATION_CATEGORIES
    items = [dict(item, id=f"classified-{index}") for index, item in enumerate(stories[0]["news_items"][:1] * 4)]
    items[-1]["content"] = "  "
    items[-1]["attributes"] = [
        {"key": "classification", "value": "vulnerability"},
        {"key": "classification_scores", "value": '{"vulnerability": 1.0}'},
    ]
    selected = [{**stories[0], "news_items": items}]
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/stories", json=selected)
    endpoint = {
        "name": "Classification",
        "base_url": "https://llm.test/v1/systemone",
        "api_format": "systemone",
        "model": "classifier",
        "api_key": "classification-key",
        "timeout": 45,
    }
    scores = {category: 0.0 for category in CLASSIFICATION_CATEGORIES}
    scores.update({"security incident": 0.4, "general news": 0.6})
    state = {}
    parameters = {"llm_endpoint": endpoint, "_llm_batch_state": state, "CLASSIFICATION_THRESHOLD": 0.99}
    with patch.object(DecisionsClient, "create_decision_response", autospec=True) as provider:
        provider.return_value = {
            "answers": {"category": {"type": "choice", "choice": "general news", "probabilities": scores}},
            "usage": DECISIONS_USAGE,
        }
        result = bots.CyberSecClassifierBot().execute(parameters)
        assert provider.await_count == 3
        client = provider.call_args.args[0]
        assert (client.url, client.model, client.api_key, client.timeout) == (endpoint["base_url"], "classifier", "classification-key", 45)
        assert bots.CyberSecClassifierBot().execute(parameters) == result
        assert provider.await_count == 3
    assert state["usage"] == [DECISIONS_USAGE] * 3
    assert result["message"] == "Classified 3 news items"
    assert result["changes"]["story_attributes"] == {selected[0]["id"]: [{"key": "classification", "value": "general news"}]}
    for item in items[:-1]:
        attributes = {attr["key"]: attr["value"] for attr in result["changes"]["item_attributes"][item["id"]]}
        assert attributes["classification"] == "general news"
        assert json.loads(attributes["classification_scores"]) == scores
        assert "cybersecurity_bot" not in attributes
    assert result["changes"]["item_attributes"][items[-1]["id"]] == [
        {"key": "classification", "value": "none"},
        {"key": "classification_scores", "value": "{}"},
    ]


def test_sentiment_analysis_bot(stories, story_get_mock, requests_mock):
    from worker.llm import LLMTaskError

    endpoint = {"name": "Sentiment", "base_url": "https://llm.test/v1/systemone", "model": "sentiment-model", "api_format": "systemone"}
    items = [item for story in stories for item in story["news_items"] if item["content"].strip()]
    scores = [0.6 + index / 100 for index in range(len(items))]
    provider = requests_mock.post(
        endpoint["base_url"],
        [
            {
                "json": {
                    "answers": {
                        "sentiment": {
                            "type": "choice",
                            "choice": "neutral",
                            "probabilities": {"positive": 0.2, "neutral": score, "negative": 0.8 - score},
                        }
                    }
                }
            }
            for score in scores
        ],
    )
    bot = SentimentAnalysisBot()
    with pytest.raises(LLMTaskError, match="Select a realtime Decisions endpoint"):
        bot.execute({"llm_endpoint": {**endpoint, "base_url": "https://llm.test/v1", "api_format": "responses"}})
    assert not provider.called
    result = bot.execute({"llm_endpoint": endpoint})
    assert [request.json()["state"] for request in provider.request_history] == [item["content"] for item in items]
    assert all(request.json()["model"] == "sentiment-model" for request in provider.request_history)
    expected = {item["id"]: str(score) for item, score in zip(items, scores, strict=True)}
    assert len(result["changes"]["item_attributes"]) == len(expected)
    for item_id, score in expected.items():
        attributes = {attr["key"]: attr["value"] for attr in result["changes"]["item_attributes"][item_id]}
        assert attributes == {"sentiment_category": "neutral", "sentiment_score": score}


def test_image2text_processes_only_missing_captions_and_preserves_partial_success(requests_mock, caplog):
    from worker.bot_api import BotServiceUnavailableError

    bot = Image2TextBot()
    bot.pipeline_stories = [
        {
            "id": "public",
            "tlp_level": "green",
            "news_items": [
                {"images": [{"id": "first", "mime_type": "image/webp"}, {"id": "old", "description": "Existing caption"}]},
                {"images": [{"id": name, "mime_type": "image/jpeg"} for name in ("missing", "second", "unavailable")]},
            ],
        },
        {"id": "unclassified", "news_items": [{"images": [{"id": "restricted", "mime_type": "image/png"}]}]},
    ]
    webp = BytesIO()
    Image.new("RGB", (16, 16)).save(webp, "WEBP")
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/images/first", content=webp.getvalue())
    for image_id in ("missing", "second"):
        requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/images/{image_id}", content=b"stored jpeg")
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/images/unavailable", status_code=404)
    base_url = "https://miner.example/caption"
    login = requests_mock.post(f"{base_url}/login", [{"json": {"authenticated": False}}, {"json": {"authenticated": True}}])
    submit = requests_mock.post(
        f"{base_url}/modules/groundedsam/inference",
        [{"json": {"job_id": "batch"}}, {"status_code": 503}],
    )
    records = [
        {"name": name, "status": "success", "result": {"image_caption": caption, "tags": "ignore"}}
        for name, caption in [("second.jpg", " Second caption "), ("extra.jpg", "Unrequested"), ("first.png", "First caption")]
    ]
    requests_mock.get(
        f"{base_url}/job/get/batch",
        [
            {"json": {"status": "processing"}},
            {"json": {"status": "success", "j_metadata": {"groundedsam": {"model_results": [{"file_records": records}]}}}},
        ],
    )
    state = {}
    checkpoints = []
    parameters = {
        "CAPTIONING_API": "media_miner",
        "MEDIA_MINER_URL": base_url,
        "USERNAME": "test-user",
        "PASSWORD": "test-password",
        "_llm_batch_state": state,
        "_save_llm_batch_state": lambda: checkpoints.append(state["image_descriptions"].copy()),
    }
    with pytest.raises(Image2TextAuthenticationError):
        bot.execute(parameters)
    assert not submit.called
    result = bot.execute(parameters)
    assert login.last_request.text == "username=test-user&password=test-password"
    multipart = submit.last_request.body
    assert multipart.count(b'name="file"') == 3
    assert b'name="image_caption_class"' in multipart and b"Tag2Text" in multipart
    assert b'filename="first.png"' in multipart and b"image/png" in multipart and b"\x89PNG" in multipart
    assert b'filename="second.jpg"' in multipart and b"stored jpeg" in multipart
    assert result["changes"] == {"image_descriptions": {"first": "First caption", "second": "Second caption"}}
    assert result["errors"] == ["missing", "unavailable"]
    assert checkpoints == [result["changes"]["image_descriptions"]]
    assert "Image2Text failed for image unavailable (HTTPError)" in caplog.text

    requests_mock.reset_mock()
    with pytest.raises(BotServiceUnavailableError) as failure:
        bot.execute(parameters)
    assert failure.value.reason == "bot_service_unavailable" and failure.value.retryable
    assert state["image_descriptions"] == checkpoints[0]
    assert submit.call_count == 1 and submit.last_request.body.count(b'name="file"') == 1
    assert b'filename="missing.jpg"' in submit.last_request.body
    assert len(checkpoints) == 1


@pytest.mark.parametrize(("api_format", "batch"), [("chat_completions", False), ("responses", True)])
def test_image2text_uses_the_selected_llm_endpoint(requests_mock, mock_job, monkeypatch, api_format, batch):
    from base64 import b64encode

    mock_job.meta = {}
    monkeypatch.setattr("worker.bots.bot_tasks.get_current_job", lambda: mock_job)
    endpoint = {
        "name": "Vision",
        "base_url": "https://vision.test/v1",
        "api_key": "vision-key",
        "model": "vision-model",
        "api_format": api_format,
        "processing_mode": "openrouter_batch" if batch else "realtime",
    }
    config = {
        "id": "captions",
        "type": "image2text_bot",
        "parameters": {"ITEM_FILTER": "limit=0"},
        "llm_endpoint": endpoint,
        "llm_endpoint_id": "vision-id",
    }
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/bots/captions", json=config)
    images = [
        {"id": "invalid-caption", "mime_type": "image/png"},
        {"id": "diagram", "mime_type": "image/png"},
        {"id": "gone", "mime_type": "image/png"},
    ]
    if batch:
        images.append({"id": "kept", "description": "Existing caption"})
    else:
        images[1]["description"] = "Source caption"
    requests_mock.get(
        f"{Config.TARANIS_CORE_URL}/worker/stories" + ("" if batch else "?story_id=story&image_max_tlp=green"),
        complete_qs=not batch,
        json=[{"id": "story", "revision": 2, "tlp_level": "clear", "news_items": [{"images": images}]}],
    )
    png = BytesIO()
    Image.new("RGB", (1, 1)).save(png, "PNG")
    image_url = f"data:image/png;base64,{b64encode(png.getvalue()).decode('ascii')}"
    image = requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/images/diagram", content=png.getvalue())
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/images/invalid-caption", content=png.getvalue())
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/images/gone", status_code=404)
    submission = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"status": "SUCCESS"})
    caption = '{"description":" Caption "}'
    invalid = '{"description":""}'
    if batch:
        upload = requests_mock.post(f"{endpoint['base_url']}/batches", json={"id": "image-batch"})
        assert isinstance(bot_task("captions"), Retry)
        payload = upload.last_request.json()["requests"][0]["body"]
        assert {"type": "input_image", "image_url": image_url} in payload["input"][1]["content"]
        assert image_url not in json.dumps(mock_job.meta)
        requests_mock.get(
            f"{endpoint['base_url']}/batches/image-batch",
            json={
                "status": "completed",
                "results": [
                    {"custom_id": key, "response": {"status_code": 200, "body": {"output_text": output, "usage": {"total_tokens": int(key)}}}}
                    for key, output in [("1", caption), ("0", invalid)]
                ],
            },
        )
        result = bot_task("captions")
        assert upload.call_count == 1
    else:
        upload = requests_mock.post(
            f"{endpoint['base_url']}/chat/completions",
            [
                {"json": {"choices": [{"message": {"content": output}}], "usage": {"total_tokens": index}}}
                for index, output in enumerate((invalid, invalid, caption))
            ],
        )
        result = bot_task("captions", filter={"story_id": "story", "missing_image_description": False})
        payload = upload.last_request.json()
        assert {"type": "image_url", "image_url": {"url": image_url}} in payload["messages"][1]["content"]
        assert upload.call_count == 3
    assert payload["model"] == "vision-model"
    assert upload.last_request.headers["Authorization"] == "Bearer vision-key"
    assert image.call_count == 1
    assert result["changes"] == {"image_descriptions": {"diagram": "Caption"}}
    assert result["errors"] == ["invalid-caption", "gone"]
    stage = submission.last_request.json()["result"]["data"]["bot_stages"][0]
    assert stage["token_usage"] == {
        "llm_endpoint_id": "vision-id",
        "endpoint_name": "Vision",
        "model": "vision-model",
        "api_format": api_format,
        "calls": [{"total_tokens": index} for index in range(2 if batch else 3)],
    }
