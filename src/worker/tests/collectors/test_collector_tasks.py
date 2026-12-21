from copy import deepcopy
from unittest.mock import MagicMock

import fakeredis
import pytest
from models.queue_suspension import QueueState, suspension_key, write_queue_state
from models.task import FAILURE_MESSAGES
from niquests.exceptions import ReadTimeout
from rq.timeouts import JobTimeoutException

from worker.collectors import collector_tasks
from worker.collectors.playwright_manager import BrowserHTTPError
from worker.config import Config


@pytest.fixture
def current_job(monkeypatch, mock_job):
    mock_job.connection = fakeredis.FakeRedis()
    write_queue_state(mock_job.connection, "collectors", QueueState(stopped=False, resumed_at=0))
    mock_job.meta = {}
    mock_job.save_meta = lambda: None
    monkeypatch.setattr(collector_tasks, "get_current_job", lambda: mock_job)
    return mock_job


@pytest.mark.parametrize("state", [QueueState(stopped=True, resumed_at=0), QueueState(stopped=False, resumed_at=1), None])
def test_url_fetch_checks_collector_stop_before_contacting_source(current_job, requests_mock, state):
    if state is None:
        current_job.connection.delete(suspension_key("collectors"))
    else:
        write_queue_state(current_job.connection, "collectors", state)
    url = "https://example.com/article"
    article = requests_mock.get(url, text="Article")
    error, status = collector_tasks.fetch_single_news_item({"parameters": {"WEB_URL": url}})
    assert status == (503 if state is None else 409)
    assert error["error"]
    assert not article.called


def test_collector_task_missing_source_is_recorded_as_failure(current_job, requests_mock):
    requests_mock.get(
        f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-missing",
        status_code=404,
        json={"error": "not found"},
    )
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    result = collector_tasks.collector_task("source-missing", False)

    assert result == "Error: Source with id source-missing not found"
    assert current_job.meta["status"] == "FAILURE"
    assert current_job.meta["message"] == result

    put_calls = [req for req in requests_mock.request_history if req.method == "POST" and req.url.endswith("/tasks")]
    assert len(put_calls) == 1
    assert put_calls[0].json() == {
        "id": "test-job-123",
        "task": "collector_task",
        "worker_id": "source-missing",
        "worker_type": "collector_task",
        "result": {
            "message": result,
            "reason": "source_not_found",
            "retryable": False,
            "data": {"source_id": "source-missing", "manual": False},
        },
        "status": "FAILURE",
    }


@pytest.mark.parametrize(
    ("response", "message", "browser_mode"),
    [
        ({"exc": ReadTimeout("private connection details")}, "Check DNS resolution", False),
        ({"status_code": 429, "reason": "private connection details"}, "Schedule collection less frequently.", False),
        ({"status_code": 429}, "Schedule collection less frequently.", True),
        ({"status_code": 500, "reason": "private connection details"}, "Source collection failed", False),
    ],
)
def test_collector_task_persists_safe_http_failure_message(
    current_job, requests_mock, caplog, browser_web_collector_mock, response, message, browser_mode
):
    source_id = "source-1"
    url = "https://example.test/source"
    source = {"id": source_id, "last_attempted": "2026-08-11T09:00:00"}
    if browser_mode:
        source.update(type="simple_web_collector", parameters={"WEB_URL": url, "BROWSER_MODE": True})
        browser_web_collector_mock.fetch_content_with_js.side_effect = BrowserHTTPError(response["status_code"])
    else:
        source.update(type="rss_collector", parameters={"FEED_URL": url})
        requests_mock.get(url, **response)
    requests_mock.get(
        f"{Config.TARANIS_CORE_URL}/worker/osint-sources/{source_id}",
        json=source,
    )
    tasks = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    with caplog.at_level("DEBUG"), pytest.raises(RuntimeError, match=message) as error:
        collector_tasks.collector_task(source_id)

    payload = tasks.last_request.json()
    assert payload["status"] == "FAILURE"
    assert payload["result"]["message"] == str(error.value)
    if response.get("status_code") == 429:
        assert payload["result"]["message"] == "Got Response 429 Too Many Requests. Schedule collection less frequently."
    assert "private connection details" not in payload["result"]["message"]
    assert "private connection details" not in caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.parametrize("task", [collector_tasks.collector_task, collector_tasks.collector_preview])
def test_collector_job_timeout_reaches_failure_bridge(current_job, requests_mock, task):
    source_id = "source-1"
    feed_url = "https://example.test/feed"
    requests_mock.get(
        f"{Config.TARANIS_CORE_URL}/worker/osint-sources/{source_id}",
        json={"id": source_id, "type": "rss_collector", "parameters": {"FEED_URL": feed_url}},
    )
    timeout = JobTimeoutException("private timeout details")
    requests_mock.get(feed_url, exc=timeout)
    tasks = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    with pytest.raises(JobTimeoutException) as error:
        task(source_id)

    assert error.value is timeout
    assert not tasks.called


def test_mastodon_failure_result_uses_curated_message_and_recovers(current_job, requests_mock, monkeypatch):
    instance_url = "https://mastodon.example"
    cursor = {"timeline": f"{instance_url}|hashtag|security", "last_status_id": "123"}
    source = {
        "id": "source-1",
        "name": "Mastodon source",
        "type": "mastodon_collector",
        "mastodon_cursor": cursor,
        "parameters": {
            "INSTANCE_URL": instance_url,
            "TIMELINE": "hashtag",
            "HASHTAG": "security",
            "ACCESS_TOKEN": "secret-token-value",
        },
    }
    monkeypatch.setattr(collector_tasks.Collector, "get_source", lambda self, osint_source_id: source)
    requests_mock.get(
        f"{instance_url}/api/v1/timelines/tag/security",
        [
            {"status_code": 401, "json": {"error": "secret-token-value was rejected"}},
            {"json": []},
        ],
    )
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    write_queue_state(current_job.connection, "collectors", QueueState(stopped=False, resumed_at=1))
    for run in (collector_tasks.collector_task, collector_tasks.collector_preview):
        assert run("source-1")[1] == 409
    assert not requests_mock.called
    current_job.meta["collector_resumed_at"] = 1.0
    with pytest.raises(RuntimeError, match="Mastodon authentication failed or access was denied"):
        collector_tasks.collector_task("source-1", False)

    payload = next(request.json() for request in requests_mock.request_history if request.url.endswith("/tasks"))
    assert payload["status"] == "FAILURE"
    assert payload["result"]["reason"] == "mastodon_authentication_failed"
    assert payload["result"]["message"] == "Mastodon authentication failed or access was denied"
    assert payload["result"]["data"]["mastodon_cursor"] == cursor
    assert "secret-token-value" not in str(payload)

    source["status"] = {"status": payload["status"], "result": payload["result"]}
    result = collector_tasks.collector_task("source-1", False)

    assert result == "No changes: No new Mastodon statuses"
    payloads = [request.json() for request in requests_mock.request_history if request.url.endswith("/tasks")]
    assert payloads[-1]["status"] == "NOT_MODIFIED"
    assert payloads[-1]["result"]["reason"] == "collector_not_modified"
    assert payloads[-1]["result"]["data"]["mastodon_cursor"] == cursor
    assert collector_tasks.collector_preview("source-1") == []

    source["parameters"]["COLLECT_IMAGES"] = True
    posts = [{"id": str(i), "url": f"{instance_url}/@alice/{i}", "content": "New post"} for i in (125, 124)]
    requests_mock.get(f"{instance_url}/api/v1/timelines/tag/security", [{"json": posts}, {"json": []}])
    requests_mock.post(
        f"{Config.TARANIS_CORE_URL}/worker/news-items",
        [{"json": {"story_ids": ["story-1"], "news_item_ids": ["item-1"]}}, {"status_code": 503, "json": {}}],
    )
    requests_mock.put(f"{Config.TARANIS_CORE_URL}/worker/post-collection-bots", json={})
    tasks = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={})
    with pytest.raises(collector_tasks.CollectionPublishError):
        collector_tasks.collector_task("source-1")
    failure = tasks.last_request.json()
    assert failure["status"] == "FAILURE"
    assert failure["result"]["data"] == {
        "source_id": "source-1",
        "manual": False,
        "mastodon_cursor": cursor,
        "story_ids": ["story-1"],
        "news_item_ids": ["item-1"],
    }


@pytest.mark.parametrize(
    ("collector_type", "url_parameter", "previous_failure"),
    [
        ("rss_collector", "FEED_URL", None),
        ("simple_web_collector", "WEB_URL", None),
        ("rss_collector", "FEED_URL", "legacy"),
        ("simple_web_collector", "WEB_URL", "curated"),
        ("rss_collector", "FEED_URL", "timeout"),
    ],
)
def test_collector_task_persists_http_not_modified_result(current_job, requests_mock, collector_type, url_parameter, previous_failure):
    source_url = "https://example.com/source?signature=private-source"
    validators = {"url": source_url, "etag": 'W/"opaque-etag"', "last_modified": "Tue, 11 Aug 2026 09:07:03 GMT"}
    source = {
        "id": "source-1",
        "type": collector_type,
        "parameters": {url_parameter: source_url},
        "http_validators": validators,
    }
    status, reason, expected_message = "NOT_MODIFIED", "collector_not_modified", "No changes: Source was not modified"
    if previous_failure:
        status, reason = "FAILURE", "collection_failed"
        expected_message = "Got Response 429 Too Many Requests. Schedule collection less frequently."
        previous_message = expected_message
        if previous_failure == "legacy":
            previous_message = f"Error: Request failed for {source_url}"
            expected_message = FAILURE_MESSAGES[reason]
        if previous_failure == "timeout":
            reason = "job_timeout"
            previous_message = expected_message = FAILURE_MESSAGES[reason]
        source["status"] = {"status": status, "result": {"reason": reason, "message": previous_message}}
        if previous_failure == "timeout":
            source["status"]["result"]["retryable"] = True
    requests_mock.get(
        f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-1",
        json=source,
    )
    requests_mock.get(source_url, status_code=304)
    tasks = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    result = collector_tasks.collector_task("source-1", False)

    assert result == current_job.meta["message"] == expected_message
    assert current_job.meta["status"] == status

    assert tasks.call_count == 1
    assert tasks.last_request.json() == {
        "id": "test-job-123",
        "task": "collector_task",
        "worker_id": "source-1",
        "worker_type": collector_type,
        "result": {
            "message": result,
            "reason": reason,
            "retryable": previous_failure == "timeout",
            "data": {
                "source_id": "source-1",
                "manual": False,
                "http_validators": validators,
            },
        },
        "status": status,
    }


def test_empty_rss_feed_result_is_preserved_after_not_modified_response(current_job, requests_mock, monkeypatch):
    feed_url = "https://example.com/feed?signature=private-feed"
    empty_feed = "<rss version='2.0'><channel><title>Empty</title><link>https://example.com/</link></channel></rss>"
    validators = {
        "url": feed_url,
        "etag": '"empty-feed"',
        "last_modified": "Mon, 17 Aug 2026 10:00:00 GMT",
    }
    source = {
        "id": "source-1",
        "name": "Source 1",
        "type": "rss_collector",
        "parameters": {"FEED_URL": feed_url},
    }

    monkeypatch.setattr(collector_tasks.Collector, "get_source", lambda self, osint_source_id: source)
    requests_mock.get(
        feed_url,
        [
            {
                "text": empty_feed,
                "headers": {"ETag": validators["etag"], "Last-Modified": validators["last_modified"]},
            },
            {"status_code": 304},
        ],
    )
    for path in ("", "apple-touch-icon.png", "apple-touch-icon-precomposed.png", "favicon.ico"):
        requests_mock.get(f"https://example.com/{path}", status_code=404)
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    result = collector_tasks.collector_task("source-1", False)
    first_payload = [request.json() for request in requests_mock.request_history if request.method == "POST"][-1]
    source["status"] = {
        "status": first_payload["status"],
        "last_success": "2026-08-18T10:00:00",
        "result": {**first_payload["result"], "message": f"RSS feed {feed_url} is valid but currently contains no entries"},
    }
    source["http_validators"] = first_payload["result"]["data"]["http_validators"]

    unchanged_result = collector_tasks.collector_task("source-1", False)

    payloads = [request.json() for request in requests_mock.request_history if request.method == "POST"]
    expected_message = "RSS feed is valid but currently contains no entries"
    assert result == unchanged_result == expected_message
    assert [payload["status"] for payload in payloads] == ["NOT_MODIFIED", "NOT_MODIFIED"]
    assert [payload["result"]["reason"] for payload in payloads] == ["rss_feed_empty", "rss_feed_empty"]
    assert [payload["result"]["message"] for payload in payloads] == [expected_message, expected_message]
    assert payloads[0]["result"]["data"]["http_validators"] == validators
    assert payloads[1]["result"]["data"]["http_validators"] == validators

    feed_requests = [request for request in requests_mock.request_history if request.method == "GET" and request.url == feed_url]
    assert feed_requests[-1].headers["If-None-Match"] == validators["etag"]


@pytest.mark.parametrize(
    ("publish_message", "result_prefix", "recovered_status", "expected_bot_runs"),
    [
        ("News items added", "'Source 1': News items added", "SUCCESS", 1),
        ("0 created, 2 updated", "'Source 1': 0 created, 2 updated", "SUCCESS", 1),
        ("All news items were skipped", "No changes: All news items were skipped", "NOT_MODIFIED", 0),
        (None, "'Source 1': Collection completed", "SUCCESS", 0),
    ],
)
@pytest.mark.parametrize("skipped_entries", [1, 2])
def test_rss_entry_limit_warning_and_recovery(
    current_job, requests_mock, publish_message, result_prefix, recovered_status, expected_bot_runs, skipped_entries
):
    feed_url = "https://example.com/feed"
    source = {
        "id": "source-1",
        "name": "Source 1",
        "type": "rss_collector",
        "rss_collector_max_entries": 2,
        "parameters": {"FEED_URL": feed_url, "USE_FEED_CONTENT": True},
    }
    if publish_message is None:
        source["word_lists"] = [{"usage": ["COLLECTOR_INCLUDELIST"], "entries": [{"value": "absent", "category": "misc"}]}]
    entries = "".join(f"<item><title>Item {i}</title><description>Content {i}</description></item>" for i in range(2 + skipped_entries))
    feed = f"<rss version='2.0'><channel><title>Feed</title>{entries}</channel></rss>"
    requests_mock.get(
        feed_url,
        [{"text": feed, "headers": {"ETag": '"feed"'}}, {"status_code": 304}, {"status_code": 304}, {"text": feed}],
    )
    for path in ("", "apple-touch-icon.png", "apple-touch-icon-precomposed.png", "favicon.ico"):
        requests_mock.get(f"https://example.com/{path}", status_code=404)
    source_endpoint = f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-1"
    requests_mock.get(source_endpoint, json=source)
    requests_mock.post(
        f"{Config.TARANIS_CORE_URL}/worker/news-items",
        json={"message": publish_message, "story_ids": ["story-1"] if expected_bot_runs else []},
    )
    bots = requests_mock.put(f"{Config.TARANIS_CORE_URL}/worker/post-collection-bots", json={})
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    warning = (
        "Only 2 entries were considered, in the order provided by the feed (starting at the top). "
        f"{skipped_entries} additional entries were skipped."
    )
    expected_message = f"{result_prefix} {warning}"
    assert collector_tasks.collector_task("source-1") == expected_message
    payload = requests_mock.request_history[-1].json()
    assert payload["status"] == current_job.meta["status"] == "WARNING"
    assert payload["result"]["reason"] == "rss_entry_limit"
    assert payload["result"]["retryable"] is False
    published = [request.json() for request in requests_mock.request_history if request.url.endswith("/worker/news-items")]
    if publish_message is None:
        assert published == []
    else:
        assert [item["title"] for item in published[0]] == ["Item 0", "Item 1"]
    assert bots.call_count == expected_bot_runs
    if expected_bot_runs:
        assert bots.last_request.json()["story_ids"] == ["story-1"]

    source["rss_collector_max_entries"] = 2 + skipped_entries
    for _ in range(2):
        source["status"] = payload
        source["http_validators"] = payload["result"]["data"]["http_validators"]
        requests_mock.get(source_endpoint, json=source)
        assert collector_tasks.collector_task("source-1") == expected_message
        payload = requests_mock.request_history[-1].json()
        assert payload["status"] == "WARNING"

    source["status"] = payload
    requests_mock.get(source_endpoint, json=source)
    collector_tasks.collector_task("source-1", manual=True)
    payload = requests_mock.request_history[-1].json()
    assert payload["status"] == recovered_status
    assert payload["result"]["reason"] != "rss_entry_limit"
    assert warning not in payload["result"]["message"]
    assert bots.call_count == expected_bot_runs * 2

    feed_requests = [request for request in requests_mock.request_history if request.url == feed_url]
    assert feed_requests[1].headers["If-None-Match"] == '"feed"'
    assert feed_requests[2].headers["If-None-Match"] == '"feed"'
    assert "If-None-Match" not in feed_requests[3].headers


@pytest.mark.parametrize(
    ("publish_message", "has_empty_entry", "failed_status"),
    [("News items added", True, 404), ("All news items were skipped", False, 404), (None, True, 404), ("News items added", False, 304)],
)
def test_rss_article_failures(current_job, requests_mock, caplog, publish_message, has_empty_entry, failed_status):
    feed_url = "https://example.com/feed"
    article_url = "https://example.com/article/"
    source = {
        "id": "source-1",
        "type": "rss_collector",
        "parameters": {"FEED_URL": feed_url},
        "rss_collector_max_entries": 4 if has_empty_entry else 3,
        "http_validators": {"url": feed_url},
    }
    entries = "".join(f"<item><title>Item {i}</title><link>{article_url}{i}?signature=private-article</link></item>" for i in range(4))
    if has_empty_entry:
        entries = '<item><guid isPermaLink="false">blank</guid></item>' + entries
    requests_mock.get(feed_url, text=f"<rss version='2.0'><channel>{entries}</channel></rss>", headers={"ETag": '"feed"'})
    failed_article = requests_mock.get(f"{article_url}1", status_code=failed_status, reason="private upstream text")
    for index in (0, 2):
        if publish_message is None:
            requests_mock.get(f"{article_url}{index}", exc=ReadTimeout("private upstream text"))
        else:
            requests_mock.get(f"{article_url}{index}", text="<p>Article content</p>")
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-1", json=source)
    story_ids = ["story-1"] if publish_message == "News items added" else []
    publish = requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", json={"message": publish_message, "story_ids": story_ids})
    bots = requests_mock.put(f"{Config.TARANIS_CORE_URL}/worker/post-collection-bots", json={})
    tasks = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    caplog.set_level("DEBUG")
    if publish_message is None:
        with pytest.raises(RuntimeError, match="Could not fetch any linked articles"):
            collector_tasks.collector_task("source-1")
        assert publish.call_count == 0
        assert tasks.last_request.json()["status"] == "FAILURE"
    else:
        collector_tasks.collector_task("source-1")
        assert [item["title"] for item in publish.last_request.json()] == ["Item 0", "Item 2"]
        assert tasks.last_request.json()["status"] == "WARNING"
    assert bots.call_count == len(story_ids)
    assert failed_article.call_count == 1
    result = tasks.last_request.json()["result"]
    assert result["reason"] == "rss_article_fetch_failed"
    if has_empty_entry:
        assert "Skipped 1 RSS entry with no title or body." in result["message"]
        assert ("(1 skipped)" if publish_message else "(3 failed)") in result["message"]
    assert "1 additional entries were skipped" in result["message"]
    assert "private upstream text" not in result["message"]
    entry_logs = [record.message for record in caplog.records if record.levelname == "DEBUG" and "linked RSS article" in record.message]
    failed_index = 3 if has_empty_entry else 2
    assert any(f"entry {failed_index} (" in message and f"HTTP {failed_status}" in message for message in entry_logs)
    assert all("https://" not in message and "private upstream text" not in message for message in entry_logs)
    assert result["data"]["http_validators"]["etag"] == '"feed"'

    if publish_message is not None:
        warning_task = tasks.last_request.json()
        source.update(status=warning_task, http_validators=result["data"]["http_validators"])
        requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-1", json=source)
        unchanged_feed = requests_mock.get(feed_url, status_code=304)

        collector_tasks.collector_task("source-1")

        assert tasks.last_request.json() == warning_task
        assert unchanged_feed.last_request.headers["If-None-Match"] == '"feed"'
        assert publish.call_count == failed_article.call_count == 1


@pytest.fixture
def digest_source(request, requests_mock):
    digest_url = "https://example.com/digest"
    links = '<a href="/first">First</a><a href="/broken">Broken</a><a href="/last">Last</a>'
    source = {
        "id": "source-1",
        "type": request.param,
        "http_validators": {"url": digest_url},
        "parameters": {"DIGEST_SPLITTING": True},
    }
    if request.param == "rss_collector":
        source["parameters"]["FEED_URL"] = digest_url
        source["rss_collector_max_entries"] = 1
        body = (
            f"<rss version='2.0'><channel><item><description><![CDATA[{links}]]></description></item>"
            "<item><title>Beyond the entry limit</title></item></channel></rss>"
        )
    else:
        source["parameters"].update(WEB_URL=digest_url, XPATH="//main")
        body = f"<main>{links}</main>"
    requests_mock.get(digest_url, text=body, headers={"ETag": '"digest"'})
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-1", json=source)
    return source


@pytest.mark.parametrize(
    ("digest_source", "core_message"),
    [
        ("rss_collector", "News items added"),
        ("simple_web_collector", "News items added"),
        ("simple_web_collector", "All news items were skipped"),
    ],
    indirect=["digest_source"],
)
def test_digest_publishes_usable_articles_and_warns(current_job, requests_mock, digest_source, core_message):
    first = "https://example.com/first"
    last = "https://example.com/last"
    requests_mock.get(first, text="<html><title>First</title><p>First article</p></html>")
    requests_mock.get("https://example.com/broken", status_code=404)
    requests_mock.get(last, text="<html><title>Last</title><p>Last article</p></html>")
    publish = requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", json={"message": core_message})
    tasks = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    collector_tasks.collector_task(digest_source["id"])

    assert publish.call_count == 1
    assert [article["link"] for article in publish.last_request.json()] == [first, last]
    task = tasks.last_request.json()
    assert task["status"] == current_job.meta["status"] == "WARNING"
    message = task["result"]["message"]
    assert core_message in message
    if digest_source["type"] == "rss_collector":
        assert "Some RSS digest entries or linked articles could not be collected (1 skipped)." in message
        assert "1 additional entries were skipped." in message
    else:
        assert "Some linked articles could not be fetched (1 skipped)." in message

    validators = task["result"]["data"]["http_validators"]
    digest_source.update(status=task, http_validators=validators)
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-1", json=digest_source)
    unchanged_digest = requests_mock.get(validators["url"], status_code=304)

    collector_tasks.collector_task(digest_source["id"])

    assert tasks.last_request.json() == task
    assert unchanged_digest.last_request.headers["If-None-Match"] == '"digest"'
    assert publish.call_count == 1


@pytest.mark.parametrize(
    ("digest_source", "collect_images"), [("simple_web_collector", False), ("rss_collector", True)], indirect=["digest_source"]
)
def test_digest_fails_without_publishing_when_every_link_fails(current_job, requests_mock, digest_source, collect_images):
    digest_source["parameters"]["COLLECT_IMAGES"] = collect_images
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-1", json=digest_source)
    requests_mock.get("https://example.com/first", exc=ReadTimeout("private upstream detail"))
    requests_mock.get("https://example.com/broken", status_code=404, reason="private upstream detail")
    requests_mock.get("https://example.com/last", status_code=304)
    publish = requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", json={})
    tasks = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    message = "No usable articles remained in the digest (3 failed)."
    with pytest.raises(RuntimeError) as error:
        collector_tasks.collector_task(digest_source["id"])

    assert publish.call_count == 0
    task = tasks.last_request.json()
    assert task["status"] == "FAILURE"
    assert task["result"]["message"] == str(error.value)
    assert task["result"]["message"].startswith(message)
    assert "private upstream detail" not in task["result"]["message"]


def test_rss_digest_counts_missing_summary_once(current_job, requests_mock):
    feed_url = "https://example.com/digest"
    source = {
        "id": "source-1",
        "type": "rss_collector",
        "http_validators": {"url": feed_url},
        "parameters": {"FEED_URL": feed_url, "DIGEST_SPLITTING": True},
    }
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-1", json=source)
    requests_mock.get(feed_url, text="<rss version='2.0'><channel><item><title>Missing summary</title></item></channel></rss>")
    publish = requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", json={})
    tasks = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    with pytest.raises(RuntimeError) as error:
        collector_tasks.collector_task(source["id"])

    assert not publish.called
    task = tasks.last_request.json()
    assert task["status"] == "FAILURE"
    assert task["result"]["reason"] == "digest_article_fetch_failed"
    assert task["result"]["message"] == str(error.value) == "No usable articles remained in the digest (1 failed)."


@pytest.mark.parametrize("preview", [False, True])
def test_rss_digest_with_only_text_returns_empty_result(current_job, requests_mock, preview):
    feed_url = "https://example.com/digest"
    source = {
        "id": "source-1",
        "type": "rss_collector",
        "http_validators": {"url": feed_url},
        "parameters": {"FEED_URL": feed_url, "DIGEST_SPLITTING": True},
    }
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-1", json=source)
    feed = requests_mock.get(
        feed_url,
        text=(
            "<rss version='2.0'><channel>"
            "<item><description><![CDATA[<p>Text only.</p><a href=''>Empty link</a>]]></description></item>"
            "</channel></rss>"
        ),
    )
    publish = requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", json={})
    tasks = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={})

    if preview:
        assert collector_tasks.collector_preview(source["id"]) == []
    else:
        assert "Collection completed" in collector_tasks.collector_task(source["id"])

    assert feed.call_count == 1
    assert not publish.called
    task = tasks.last_request.json()
    assert task["status"] == ("PREVIEW" if preview else "SUCCESS")
    assert task["result"]["reason"] is None


def test_web_digest_skips_malformed_href_and_honors_limit(current_job, requests_mock):
    url = "https://example.com/index"
    source = {
        "id": "source-1",
        "type": "simple_web_collector",
        "http_validators": {"url": url},
        "parameters": {"WEB_URL": url, "XPATH": "//main", "DIGEST_SPLITTING": True, "DIGEST_SPLITTING_LIMIT": 3},
    }
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-1", json=source)
    digest = requests_mock.get(
        url,
        text=(
            '<main><a href="/first">First</a><a href="">Empty</a><a href="https://[broken">Malformed</a>'
            '<a href="/last">Last</a><a href="/beyond">Beyond the limit</a></main>'
        ),
        headers={"ETag": '"digest"'},
    )
    articles = ["https://example.com/first", "https://example.com/last"]
    for article in articles:
        requests_mock.get(article, text="<html><title>Article</title><p>Article body</p></html>")
    beyond_limit = requests_mock.get("https://example.com/beyond", status_code=404)
    publish = requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", json={"message": "News items added"})
    tasks = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={})

    collector_tasks.collector_task(source["id"])

    assert digest.call_count == 1
    assert not beyond_limit.called
    assert [item["link"] for item in publish.last_request.json()] == articles
    task = tasks.last_request.json()
    assert task["status"] == "WARNING"
    assert task["result"]["reason"] == "digest_article_fetch_failed"
    assert "(1 skipped)" in task["result"]["message"]


def test_rss_digest_skips_incomplete_entries_and_articles(current_job, requests_mock):
    feed_url = "https://example.com/digest"
    good_url = "https://example.com/good"
    links = (
        '<a href="/empty">Empty article</a><a href="/blank">Blank article</a><a href="/broken">Broken link</a>'
        '<a href="/good"><img src="/image.png" alt=""></a>'
    )
    requests_mock.get(good_url, text="<html><title>Usable article</title><p>Usable article body.</p></html>")
    source = {
        "id": "source-1",
        "type": "rss_collector",
        "http_validators": {"url": feed_url},
        "parameters": {"FEED_URL": feed_url, "DIGEST_SPLITTING": True},
    }
    requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-1", json=source)
    requests_mock.get(
        feed_url,
        text=(
            "<rss version='2.0'><channel>"
            "<item><title>Missing summary</title></item>"
            "<item><title>Blank summary</title><description>  </description></item>"
            "<item><description><![CDATA[<p>&nbsp;</p>]]></description></item>"
            "<item><description><![CDATA[<p>Text without an article link.</p>]]></description></item>"
            f"<item><description><![CDATA[{links}]]></description></item>"
            "</channel></rss>"
        ),
    )
    empty_article = requests_mock.get("https://example.com/empty", text="<html><body></body></html>")
    requests_mock.get("https://example.com/blank", text="<html><body><p>&lt;span&gt; &lt;/span&gt;</p></body></html>")
    requests_mock.get("https://example.com/broken", status_code=404)
    publish = requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", json={"message": "News items added"})
    tasks = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    collector_tasks.collector_task(source["id"])

    assert publish.call_count == 1
    assert [item["link"] for item in publish.last_request.json()] == [good_url]
    assert empty_article.call_count == 1
    task = tasks.last_request.json()
    assert task["status"] == "WARNING"
    assert task["result"]["reason"] == "digest_article_fetch_failed"
    assert "Some RSS digest entries or linked articles could not be collected (6 skipped)." in task["result"]["message"]


@pytest.mark.parametrize(
    ("publish_message", "collect_images", "expected_status"),
    [
        ("News items added", False, "WARNING"),
        ("All news items were skipped", False, "WARNING"),
        (None, False, "FAILURE"),
        (None, True, "FAILURE"),
    ],
)
def test_rss_empty_entries(current_job, requests_mock, publish_message, collect_images, expected_status):
    feed_url = "https://example.com/feed"
    source = {
        "id": "source-1",
        "name": "Source 1",
        "type": "rss_collector",
        "rss_collector_max_entries": 2,
        "parameters": {"FEED_URL": feed_url, "USE_FEED_CONTENT": True, "COLLECT_IMAGES": collect_images},
    }
    empty_entry = "<item><title>   </title><description><![CDATA[<p>&nbsp;</p>]]></description></item>"
    usable_entry = "<item><title>Usable article</title><description>Article body</description></item>"
    second_entry = usable_entry if publish_message else empty_entry
    feed = f"<rss version='2.0'><channel><title>Feed</title>{empty_entry}{second_entry}{second_entry}</channel></rss>"
    requests_mock.get(feed_url, [{"text": feed, "headers": {"ETag": '"feed"'}}, {"status_code": 304}])
    for path in ("", "apple-touch-icon.png", "apple-touch-icon-precomposed.png", "favicon.ico"):
        requests_mock.get(f"https://example.com/{path}", status_code=404)
    source_endpoint = f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-1"
    requests_mock.get(source_endpoint, json=source)
    published = requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", json={"message": publish_message})
    tasks = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    message = collector_tasks.collector_task("source-1")
    payload = tasks.last_request.json()
    assert payload["status"] == current_job.meta["status"] == expected_status
    assert payload["result"]["reason"] == "rss_empty_entries"
    skipped = "1 RSS entry" if publish_message else "2 RSS entries"
    assert f"Skipped {skipped} with no title or body." in message
    assert "1 additional entries were skipped." in message
    if publish_message:
        assert published.call_count == 1
        assert [item["title"] for item in published.last_request.json()] == ["Usable article"]
        assert publish_message in message
    else:
        expected_message = (
            "'Source 1': No usable RSS entries were found. Skipped 2 RSS entries with no title or body. "
            "Only 2 entries were considered, in the order provided by the feed (starting at the top). 1 additional entries were skipped."
        )
        assert message == payload["result"]["message"] == expected_message
        assert not published.called

    source["status"] = payload
    source["http_validators"] = payload["result"]["data"]["http_validators"]
    requests_mock.get(source_endpoint, json=source)
    assert collector_tasks.collector_task("source-1") == message
    assert tasks.last_request.json()["status"] == expected_status
    assert published.call_count == (1 if publish_message else 0)

    if expected_status == "FAILURE" and not collect_images:
        requests_mock.get(feed_url, text=feed)
        assert collector_tasks.collector_preview("source-1") == []
        preview = tasks.last_request.json()
        assert preview["status"] == "PREVIEW"
        assert preview["result"]["data"] == []


def test_rss_parse_failure_cleans_up_persists_failure_and_skips_bots(
    current_job, requests_mock, monkeypatch, rss_collector_mock, rss_collector
):
    from tests.testdata import rss_collector_source_data

    source = deepcopy(rss_collector_source_data)
    source |= {"name": "Source 1", "type": "rss_collector", "rss_collector_max_entries": 1}
    source["parameters"] |= {"BROWSER_MODE": "true", "DIGEST_SPLITTING": "false"}
    playwright_manager = MagicMock()
    monkeypatch.setattr("worker.collectors.base_web_collector.PlaywrightManager", lambda *_: playwright_manager)
    monkeypatch.setattr(rss_collector, "parse_feed_entry", MagicMock(side_effect=ValueError("RSS parsing failed")))
    monkeypatch.setattr(collector_tasks.Collector, "get_source", lambda self, osint_source_id: source)
    monkeypatch.setattr(collector_tasks.Collector, "get_collector", lambda self, source_data: rss_collector)
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    with pytest.raises(RuntimeError, match="Source collection failed"):
        collector_tasks.collector_task(source["id"], False)

    task_requests = [request for request in requests_mock.request_history if request.url.endswith("/tasks")]
    assert len(task_requests) == 1
    assert task_requests[0].json()["status"] == "FAILURE"
    assert "RSS parsing failed" not in task_requests[0].json()["result"]["message"]
    playwright_manager.stop_playwright_if_needed.assert_called_once_with()
    assert all(not request.url.endswith("/worker/post-collection-bots") for request in requests_mock.request_history)


@pytest.mark.parametrize("alternate_feed", [False, True])
def test_rss_parse_failure_is_not_reclassified_as_not_modified(current_job, requests_mock, monkeypatch, alternate_feed):
    feed_url = "https://example.com/not-a-feed?signature=private-feed"
    source = {
        "id": "source-1",
        "name": "Invalid RSS source",
        "type": "rss_collector",
        "parameters": {"FEED_URL": feed_url},
    }

    monkeypatch.setattr(collector_tasks.Collector, "get_source", lambda self, osint_source_id: source)
    alternate_link = '<link rel="alternate" type="application/rss+xml" href="/alternate?signature=private-alternate">'
    html = f"<html><head>{alternate_link if alternate_feed else ''}</head><body>Not a feed</body></html>"
    feed = requests_mock.get(
        feed_url,
        [
            {"text": html, "headers": {"ETag": '"invalid-feed"', "Content-Type": "text/html"}},
            {"status_code": 304},
        ],
    )
    tasks = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    with pytest.raises(RuntimeError, match="No parseable RSS or Atom feed was detected"):
        collector_tasks.collector_task("source-1", False)

    first_result = tasks.last_request.json()
    assert first_result["status"] == "FAILURE"
    expected_message = "No parseable RSS or Atom feed was detected"
    if alternate_feed:
        expected_message += ". An alternate feed was detected."
    assert first_result["result"]["message"] == expected_message
    assert first_result["result"]["reason"] == "collection_failed"
    assert first_result["result"]["data"]["http_validators"]["etag"] == '"invalid-feed"'

    previous_message = f"No parseable RSS or Atom feed was detected at {feed_url}"
    if alternate_feed:
        previous_message = f"Error: {previous_message}. Suggested feed URL: https://example.com/alternate?signature=private-alternate"
    source["http_validators"] = first_result["result"]["data"]["http_validators"]
    source["status"] = {"status": "FAILURE", "result": {**first_result["result"], "message": previous_message}}

    assert collector_tasks.collector_task("source-1", False) == expected_message

    assert feed.last_request.headers["If-None-Match"] == '"invalid-feed"'
    retained = tasks.last_request.json()
    assert retained["status"] == current_job.meta["status"] == "FAILURE"
    assert retained["result"] == first_result["result"]
    assert current_job.meta["message"] == expected_message

    source["parameters"]["USE_FEED_CONTENT"] = True
    requests_mock.get(
        feed_url,
        text="<rss version='2.0'><channel><title>Recovered</title><item><title>Existing item</title></item></channel></rss>",
    )
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", json={"message": "All news items were skipped"})

    collector_tasks.collector_task("source-1", manual=True)

    recovered = tasks.last_request.json()
    assert recovered["status"] == "NOT_MODIFIED"
    assert recovered["result"]["reason"] == "collector_not_modified"
    assert recovered["result"]["message"] == "No changes: All news items were skipped"


@pytest.mark.parametrize("browser_mode", [False, "false", True, "true"])
def test_fetch_single_news_item_accepts_simple_web_source_payload_and_persists_success_result(
    current_job, requests_mock, web_collector_url_mock, browser_web_collector_mock, browser_mode
):
    from tests.testdata import web_collector_result_title, web_collector_url

    requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})
    published = requests_mock.post(
        f"{Config.TARANIS_CORE_URL}/worker/news-items", json={"story_ids": ["story-1"], "news_item_ids": ["item-1"]}
    )
    result = collector_tasks.fetch_single_news_item(
        {
            "id": "manual",
            "type": "simple_web_collector",
            "parameters": {
                "WEB_URL": web_collector_url,
                "BROWSER_MODE": browser_mode,
                "DIGEST_SPLITTING": "false",
                "XPATH": "",
                "ADDITIONAL_HEADERS": '{"X-Test": "normalization"}',
                "TLP_LEVEL": "green",
            },
        }
    )
    assert result["story_ids"] == ["story-1"]
    (item,) = published.last_request.json()
    assert item["title"] == web_collector_result_title
    assert item["link"] == web_collector_url
    assert item["attributes"] == [{"key": "TLP", "value": "green"}]
    if browser_mode in (True, "true"):
        browser_web_collector_mock.fetch_content_with_js.assert_called_once_with(web_collector_url, "")
        browser_web_collector_mock.stop_playwright_if_needed.assert_called_once()
        assert browser_web_collector_mock.request_headers["X-Test"] == "normalization"
    else:
        browser_web_collector_mock.fetch_content_with_js.assert_not_called()
        article_request = next(req for req in requests_mock.request_history if req.url == web_collector_url)
        assert article_request.headers["X-Test"] == "normalization"
    post_calls = [req for req in requests_mock.request_history if req.method == "POST" and req.url.endswith("/tasks")]
    assert len(post_calls) == 1
    saved = post_calls[0].json()
    assert saved["status"] == "SUCCESS"
    assert saved["worker_id"] == web_collector_url
    assert saved["result"]["data"] == result


@pytest.mark.parametrize("linked", [False, True])
def test_fetch_single_news_item_persists_failure_result(current_job, requests_mock, linked):
    url = "https://example.com/story"
    parameters = {"WEB_URL": url}
    if linked:
        parameters.update(DIGEST_SPLITTING=True, XPATH="//main")
        requests_mock.get(url, text="<main>No links</main>")
    else:
        requests_mock.get(url, status_code=500, reason="private connection details")
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})
    expected_message = "No usable articles remained in the digest" if linked else "Failed to fetch news items"
    with pytest.raises(RuntimeError, match=expected_message) as error:
        collector_tasks.fetch_single_news_item({"id": "manual", "type": "simple_web_collector", "parameters": parameters})
    assert "private connection details" not in str(error.value)
    post_calls = [req for req in requests_mock.request_history if req.method == "POST" and req.url.endswith("/tasks")]
    assert len(post_calls) == 1
    saved = post_calls[0].json()
    assert saved["status"] == "FAILURE"
    assert saved["result"]["reason"] == ("digest_article_fetch_failed" if linked else "collection_failed")
    assert saved["result"]["message"] == str(error.value)
    if linked:
        assert saved["result"]["message"] == "No usable articles remained in the digest (no articles were attempted)."
    assert saved["result"]["data"] == {"source_id": "https://example.com/story"}


@pytest.mark.parametrize("usable", [True, False])
def test_manual_digest_reports_skipped_articles(current_job, requests_mock, usable):
    url = "https://example.com/index"
    parameters = {"WEB_URL": url, "DIGEST_SPLITTING": True, "XPATH": "//main"}
    source = {"id": "manual", "type": "simple_web_collector", "parameters": parameters}
    requests_mock.get(url, text='<main><a href="/broken">Broken</a><a href="/article">Article</a></main>')
    requests_mock.get("https://example.com/broken", status_code=404)
    requests_mock.get(
        "https://example.com/article", text="<html><title>First</title><p>First article</p></html>" if usable else "<html></html>"
    )
    publish = requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", json={"story_ids": ["story"], "news_item_ids": ["item"]})
    tasks = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={})

    if usable:
        result = collector_tasks.fetch_single_news_item(source)
        assert publish.call_count == 1
        assert result["story_ids"] == ["story"]
        assert result["news_item_ids"] == ["item"]
        assert "1 skipped" in result["warning"]
        assert result["warning"] in result["message"]
        task = tasks.last_request.json()
        assert task["status"] == "WARNING"
        assert task["result"]["data"] == result
    else:
        with pytest.raises(RuntimeError, match="2 failed"):
            collector_tasks.fetch_single_news_item(source)
        assert not publish.called
        task = tasks.last_request.json()
        assert task["status"] == "FAILURE"
        assert task["result"]["reason"] == "digest_article_fetch_failed"


@pytest.mark.parametrize(("from_url", "image_timeout"), [(False, False), (False, True), (True, True)])
def test_image_collection_keeps_progress_when_publication_stops(current_job, requests_mock, from_url, image_timeout):
    url = "https://example.com/index"
    parameters = {"COLLECT_IMAGES": True}
    if from_url:
        parameters |= {"WEB_URL": url, "DIGEST_SPLITTING": True, "XPATH": "//main"}
        requests_mock.get(url, text='<main><a href="/first">First</a><a href="/second">Second</a></main>')
        for title, image in (("First", ""), ("Second", '<img src="/chart.png">')):
            requests_mock.get(
                f"https://example.com/{title.lower()}",
                text=f"<html><head><title>{title}</title></head><body><article><p>Article body for {title}.</p>{image}</article></body></html>",
            )
    else:
        parameters |= {"FEED_URL": url, "USE_FEED_CONTENT": True}
        source = {
            "id": "source-1",
            "name": "Source 1",
            "type": "rss_collector",
            "parameters": parameters,
            "http_validators": {"url": url, "etag": '"accepted"', "last_modified": None},
        }
        requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-1", json=source)
        second_summary = '<description><![CDATA[<img src="/chart.png">]]></description>' if image_timeout else ""
        feed = (
            "<rss version='2.0'><channel><title>Feed</title><item><title>First</title></item>"
            f"<item><title>Second</title>{second_summary}</item></channel></rss>"
        )
        feed_request = requests_mock.get(url, text=feed, headers={"ETag": '"accepted"'})

    if image_timeout:
        interrupted = requests_mock.get("https://example.com/chart.png", exc=JobTimeoutException)
    prepare_url = f"{Config.TARANIS_CORE_URL}/worker/news-items/prepare"
    requests_mock.post(prepare_url, json={"needs_images": [0]})
    published = requests_mock.post(
        f"{Config.TARANIS_CORE_URL}/worker/news-items",
        [{"json": {"story_ids": ["first-story"], "news_item_ids": ["first-item"]}}, {"status_code": 500}],
    )
    bots = requests_mock.put(f"{Config.TARANIS_CORE_URL}/worker/post-collection-bots", [{"exc": JobTimeoutException}, {"json": {}}])
    tasks = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    if from_url:
        result = collector_tasks.fetch_single_news_item({"id": "manual", "type": "simple_web_collector", "parameters": parameters})
        assert interrupted.called and published.call_count == 1
        assert "before all articles were saved" in result["warning"]
        assert "bot scheduling" in result["warning"]
        assert tasks.last_request.json()["status"] == "WARNING"
    else:
        error_type = JobTimeoutException if image_timeout else collector_tasks.CollectionPublishError
        message = FAILURE_MESSAGES["job_timeout"] if image_timeout else "Cannot add news items"
        with pytest.raises(error_type) as error:
            collector_tasks.collector_task("source-1")
        assert message in str(error.value)
        task = tasks.last_request.json()
        assert task["status"] == "FAILURE"
        assert task["result"]["reason"] == ("job_timeout" if image_timeout else "collection_failed")
        assert task["result"]["retryable"] is image_timeout
        result = task["result"]["data"]
        assert result["http_validators"] == {"url": url, "etag": None, "last_modified": None}
        assert feed_request.last_request.headers["If-None-Match"] == '"accepted"'
        assert published.call_count == (1 if image_timeout else 2)
        if image_timeout:
            assert interrupted.called

    assert result["story_ids"] == ["first-story"]
    assert result["news_item_ids"] == ["first-item"]
    assert bots.call_count == 1
    assert bots.last_request.json()["story_ids"] == ["first-story"]
    if not from_url:
        if image_timeout:
            requests_mock.get("https://example.com/chart.png", status_code=404)
        source["http_validators"] = result["http_validators"]
        requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-1", json=source)
        requests_mock.post(prepare_url, [{"json": {"counts": {"unchanged": 1}}}, {"json": {"needs_images": [0]}}])
        retry_publish = requests_mock.post(
            f"{Config.TARANIS_CORE_URL}/worker/news-items", json={"story_ids": ["second-story"], "news_item_ids": ["second-item"]}
        )
        bots = requests_mock.put(f"{Config.TARANIS_CORE_URL}/worker/post-collection-bots", exc=JobTimeoutException)
        message = collector_tasks.collector_task("source-1")
        assert "Collected 1 stories" in message and "Could not confirm post-collection bot scheduling" in message
        assert bots.call_count == 1
        task = tasks.last_request.json()
        assert task["status"] == "WARNING"
        assert task["result"]["data"]["story_ids"] == ["second-story"]
        assert retry_publish.call_count == 1
        (retried_article,) = retry_publish.last_request.json()
        assert retried_article["title"] == "Second"
        assert "If-None-Match" not in feed_request.last_request.headers
        assert bots.last_request.json()["story_ids"] == ["second-story"]

        source["status"] = task
        source["http_validators"] = task["result"]["data"]["http_validators"]
        requests_mock.get(f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-1", json=source)
        unchanged = requests_mock.get(url, status_code=304)
        submissions = tasks.call_count
        assert collector_tasks.collector_task("source-1") == message
        assert tasks.call_count == submissions + 1
        assert unchanged.last_request.headers["If-None-Match"] == '"accepted"'
        retained = tasks.last_request.json()
        assert retained["status"] == "WARNING"
        assert retained["result"]["reason"] == "bot_scheduling_unconfirmed"
        assert retained["result"]["data"]["story_ids"] == ["second-story"]
        assert bots.call_count == 1


@pytest.mark.parametrize("preview_items", [[{"title": "Item 1"}, {"title": "Item 2"}], []])
def test_collector_preview_persists_with_preview_status(current_job, requests_mock, monkeypatch, preview_items):
    source = {
        "id": "source-1",
        "name": "Source 1",
        "type": "rss_collector",
        "parameters": {"FEED_URL": "https://example.test/feed"},
    }

    class FakeCollector:
        name = "RSS Collector"

        def preview_collector(self, source_data):
            return preview_items

    monkeypatch.setattr(collector_tasks.Collector, "get_source", lambda self, osint_source_id: source)
    monkeypatch.setattr(collector_tasks.Collector, "get_collector", lambda self, source_data: FakeCollector())
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    result = collector_tasks.collector_preview("source-1")

    assert result == preview_items

    post_calls = [req for req in requests_mock.request_history if req.method == "POST" and req.url.endswith("/tasks")]
    assert len(post_calls) == 1
    assert post_calls[0].json() == {
        "id": "test-job-123",
        "task": "collector_preview",
        "worker_id": "source-1",
        "result": {
            "message": "Preview for source source-1 collected",
            "reason": None,
            "retryable": False,
            "data": preview_items,
        },
        "status": "PREVIEW",
    }


def test_collector_preview_persists_failure_on_exception(current_job, requests_mock, monkeypatch):
    source = {
        "id": "source-1",
        "name": "Source 1",
        "type": "rss_collector",
        "parameters": {"FEED_URL": "https://example.test/feed"},
    }

    class FakeCollector:
        name = "RSS Collector"

        def preview_collector(self, source_data):
            raise ValueError("connection refused")

    monkeypatch.setattr(collector_tasks.Collector, "get_source", lambda self, osint_source_id: source)
    monkeypatch.setattr(collector_tasks.Collector, "get_collector", lambda self, source_data: FakeCollector())
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"message": "saved"})

    with pytest.raises(RuntimeError):
        collector_tasks.collector_preview("source-1")

    post_calls = [req for req in requests_mock.request_history if req.method == "POST" and req.url.endswith("/tasks")]
    assert len(post_calls) == 1
    assert post_calls[0].json()["status"] == "FAILURE"
    assert post_calls[0].json()["task"] == "collector_preview"
    assert post_calls[0].json()["result"] == {
        "message": "Source preview failed. Check source configuration and connectivity.",
        "reason": "preview_failed",
        "retryable": False,
        "data": {"source_id": "source-1"},
    }
