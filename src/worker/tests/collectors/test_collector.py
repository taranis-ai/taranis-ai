import asyncio
import errno
from unittest.mock import Mock

import niquests as requests
import pytest
from models.worker_parameters import effective_parameter_values

from tests.testdata import news_items
from worker.config import Config
from worker.http_client import http_request, http_session_scope


def test_base_web_collector_conditional_request(base_web_collector_mock, base_web_collector, requests_mock, caplog):
    from worker.collectors.base_web_collector import NoChangeError

    response = base_web_collector.send_get_request("https://test.org/200")
    assert response.text == "200 OK"
    assert response.status_code == 200

    response = base_web_collector.send_get_request("https://test.org/no_content")
    assert response.status_code == 200
    assert response.text == ""

    last_attempted = base_web_collector.get_last_attempted({"last_attempted": "2020-03-20T14:00:00+02:00"})
    with pytest.raises(NoChangeError) as exception:
        response = base_web_collector.send_get_request("https://test.org/304", last_attempted)
    assert str(exception.value) == "https://test.org/304 was not modified"
    assert requests_mock.request_history[-1].headers["If-Modified-Since"] == "Fri, 20 Mar 2020 12:00:00 GMT"

    with pytest.raises(requests.exceptions.HTTPError) as exception:
        response = base_web_collector.send_get_request("https://test.org/429")
    assert str(exception.value) == "Got Response 429 Too Many Requests. Try decreasing REFRESH_INTERVAL."

    with pytest.raises(requests.exceptions.HTTPError) as exception:
        response = base_web_collector.send_get_request("https://test.org/404")
    assert str(exception.value) == "404 Client Error: None for url: https://test.org/404"

    for error_type in (
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
        requests.exceptions.ReadTimeout,
        requests.exceptions.ChunkedEncodingError,
    ):
        request = requests_mock.get("https://test.org/network-error", exc=error_type("technical-network-details"))
        caplog.clear()
        with caplog.at_level("INFO"), pytest.raises(requests.exceptions.RequestException) as failure:
            base_web_collector.send_get_request("https://test.org/network-error")

        assert str(failure.value) == (
            "The request to the source or proxy failed or timed out. "
            "Check DNS resolution and network access from the worker container, "
            "and verify the source's PROXY_SERVER setting if a proxy is required. See worker logs for technical details."
        )
        assert failure.value.__suppress_context__ is True
        assert failure.value.__cause__ is None
        assert request.call_count == 1
        assert any(record.levelname == "ERROR" and error_type.__name__ in record.message for record in caplog.records)
        assert "technical-network-details" not in caplog.text


@pytest.mark.parametrize("disable_http3", [False, True])
def test_base_web_collector_http3_config(base_web_collector_mock, base_web_collector, monkeypatch, disable_http3):
    session_class = requests.Session
    async_session_class = requests.AsyncSession
    session_options = []

    def create_session(**kwargs):
        session_options.append(kwargs)
        return session_class(**kwargs)

    def create_async_session(**kwargs):
        session_options.append(kwargs)
        return async_session_class(**kwargs)

    monkeypatch.setattr(Config, "DISABLE_HTTP3", disable_http3)
    monkeypatch.setattr(requests, "Session", create_session)
    monkeypatch.setattr(requests, "AsyncSession", create_async_session)

    with http_session_scope():
        base_web_collector.send_get_request("https://test.org/200")
        asyncio.run(base_web_collector._fetch_icon("https://test.org/200"))

    assert [options["disable_http3"] for options in session_options if options] == [disable_http3, disable_http3]


@pytest.mark.parametrize("error_type", [requests.exceptions.ChunkedEncodingError, requests.exceptions.ConnectionError])
def test_external_get_falls_back_to_tcp_on_emsgsize(base_web_collector, requests_mock, monkeypatch, error_type):
    url = "https://test.org/article"
    error = error_type("connection broken")
    error.__context__ = requests.packages.urllib3.exceptions.ProtocolError("connection broken")
    error.__context__.__cause__ = OSError(errno.EMSGSIZE, "Message too long")
    monkeypatch.setattr(Config, "DISABLE_HTTP3", False)
    sessions = Mock(wraps=requests.Session)
    monkeypatch.setattr(requests, "Session", sessions)
    post = requests_mock.post(url, exc=error)
    article = requests_mock.get(url, [{"exc": error}, {"text": "complete article"}, {"exc": error}])
    with http_session_scope():
        with pytest.raises(error_type):
            http_request("POST", url, external=True)
        assert post.call_count == 1
        assert base_web_collector.send_get_request(url).text == "complete article"
        with pytest.raises(requests.exceptions.RequestException):
            base_web_collector.send_get_request(url)

    assert article.call_count == 3
    assert [call.kwargs["disable_http3"] for call in sessions.call_args_list] == [False, True]


def test_malformed_last_modified_is_ignored(base_web_collector, requests_mock):
    url = "https://example.com/article"
    requests_mock.get(url, text="article", headers={"Last-Modified": "not a date"})

    assert base_web_collector.fetch_article_content(url) == ("article", None)


def test_rss_collector(rss_collector_mock, rss_collector):
    from tests.testdata import rss_collector_source_data

    result = rss_collector.collect(rss_collector_source_data)

    assert result is None


def test_collection_preserves_inherited_and_explicit_item_classification(rss_collector):
    from models.assess import NewsItem

    for source_tlp in (None, "clear", "red"):
        source = {"parameters": effective_parameter_values("RSS_COLLECTOR", {"FEED_URL": "https://example.test", "TLP_LEVEL": source_tlp})}
        inherited = NewsItem(title="Inherited", osint_source_id="source")
        explicit = NewsItem(title="Explicit", osint_source_id="source", attributes=[{"key": "TLP", "value": "amber"}])
        preview = rss_collector.preview([inherited, explicit], source)
        assert not preview[0].get("attributes")
        assert preview[1]["attributes"] == [{"key": "TLP", "value": "amber"}]


def test_rss_collector_get_feed(rss_collector_mock, rss_collector):
    from tests.testdata import (
        rss_collector_source_data_no_content,
        rss_collector_source_data_not_modified,
        rss_collector_url_not_modified,
    )
    from worker.collectors.base_web_collector import NoChangeError
    from worker.collectors.rss_collector import RSSCollectorError

    with pytest.raises(NoChangeError) as exception:
        rss_collector.collect(rss_collector_source_data_not_modified)
    assert str(exception.value) == f"{rss_collector_url_not_modified} was not modified"

    with pytest.raises(RSSCollectorError) as exception:
        rss_collector.collect(rss_collector_source_data_no_content)
    assert str(exception.value) == (
        f"No parseable RSS or Atom feed was detected at {rss_collector_source_data_no_content['parameters']['FEED_URL']}"
        ". Suggested feed URL: https://rss.example.com/feed.xml"
    )


def test_rss_published_date_uses_first_parseable_value(rss_collector):
    import datetime

    import feedparser

    entry = feedparser.FeedParserDict(
        published="not a date",
        pubDate="   ",
        created="",
        updated="2026-08-19T12:34:56+02:00",
        modified="2026-08-20T12:34:56Z",
    )

    assert rss_collector.get_published_date(entry) == datetime.datetime(2026, 8, 19, 10, 34, 56)


@pytest.mark.parametrize(("use_feed_content", "link"), [(True, "https://example.com/article"), (False, "")])
def test_rss_last_modified_published_fallback_applies_across_content_modes(rss_collector, use_feed_content, link):
    import datetime

    import feedparser

    rss_collector.feed_url = "https://example.com/feed"
    rss_collector.use_feed_content = use_feed_content
    rss_collector.xpath = ""
    rss_collector.http_validators = {"last_modified": "Tue, 11 Aug 2026 09:07:03 GMT"}
    item = rss_collector.parse_feed_entry(
        feedparser.FeedParserDict(title="Item", description="Feed content", link=link),
        {"id": "source-1", "parameters": {}},
    )

    assert item.published == datetime.datetime(2026, 8, 11, 9, 7, 3)


def test_rss_publish_error_propagates(rss_collector, requests_mock, monkeypatch):
    from unittest.mock import AsyncMock

    from models.assess import NewsItem
    from rq.timeouts import JobTimeoutException

    requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", status_code=500, text="failed")

    with pytest.raises(RuntimeError, match="Cannot add news items"):
        rss_collector.publish([NewsItem(osint_source_id="source-1", title="Item")], {"parameters": {}})

    requests_mock.post(
        f"{Config.TARANIS_CORE_URL}/worker/news-items",
        status_code=400,
        json={"error": "Later item failed", "story_ids": ["committed-story"]},
    )
    bots = requests_mock.put(f"{Config.TARANIS_CORE_URL}/worker/post-collection-bots", json={})
    with pytest.raises(RuntimeError, match="Cannot add news items"):
        rss_collector.publish([NewsItem(osint_source_id="source-1", title="Item")], {"id": "source-1", "parameters": {}})
    assert rss_collector.affected_story_ids == {"committed-story"}
    assert bots.call_count == 1
    assert bots.last_request.json()["story_ids"] == ["committed-story"]

    rss_collector.affected_story_ids.clear()
    saved = requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", json={"story_ids": ["first-story"]})
    monkeypatch.setattr(rss_collector, "_capture_images", AsyncMock(side_effect=[[], JobTimeoutException()]))
    items = [NewsItem(osint_source_id="source-1", title=title) for title in ("First", "Second")]
    with pytest.raises(RuntimeError, match="Cannot add news items"):
        rss_collector.publish(items, {"id": "source-1", "parameters": {"COLLECT_IMAGES": True}})
    assert saved.call_count == 1
    assert bots.call_count == 2
    assert bots.last_request.json()["story_ids"] == ["first-story"]


def test_primary_http_validator_lifecycle(base_web_collector, requests_mock):
    from worker.collectors.base_web_collector import NoChangeError

    url = "https://example.com/feed"
    validators = {
        "url": url,
        "etag": 'W/"opaque-etag"',
        "last_modified": "Tue, 11 Aug 2026 09:07:03 GMT",
    }
    requests_mock.get(
        url,
        [
            {"text": "feed", "headers": {"ETag": validators["etag"], "Last-Modified": validators["last_modified"]}},
            {"status_code": 304},
            {"text": "manual feed"},
        ],
    )

    base_web_collector.configure_primary_http_resource({}, url, manual=False)
    base_web_collector.send_get_request(url)
    assert base_web_collector.http_validators == validators

    next_collector = type(base_web_collector)()
    next_collector.configure_primary_http_resource({"http_validators": validators}, url, manual=False)
    with pytest.raises(NoChangeError):
        next_collector.send_get_request(url)

    request = requests_mock.request_history[-1]
    assert request.headers["If-None-Match"] == validators["etag"]
    assert request.headers["If-Modified-Since"] == validators["last_modified"]
    assert next_collector.http_validators == validators

    manual_collector = type(base_web_collector)()
    manual_collector.configure_primary_http_resource({"http_validators": validators}, url, manual=True)
    manual_collector.send_get_request(url)

    request = requests_mock.request_history[-1]
    assert "If-None-Match" not in request.headers
    assert "If-Modified-Since" not in request.headers


def test_rss_validators_are_not_sent_to_secondary_resources(rss_collector, requests_mock):
    feed_url = "https://example.com/feed"
    article_url = "https://example.com/article"
    icon_url = "https://example.com/favicon.ico"
    stored_validators = {
        "url": feed_url,
        "etag": 'W/"feed-only"',
        "last_modified": "Tue, 11 Aug 2026 09:07:03 GMT",
    }
    rss_collector.configure_primary_http_resource({"http_validators": stored_validators}, feed_url, manual=False)
    rss_collector.headers.update({"Authorization": "Bearer source-secret", "X-Api-Key": "source-secret"})
    requests_mock.get(article_url, text="<article>article</article>")
    requests_mock.get(icon_url, status_code=302, headers={"Location": "/icon-redirect"})
    requests_mock.get("https://example.com/icon-redirect", status_code=302, headers={"Location": "https://icons.example.org/icon.png"})
    requests_mock.get("https://icons.example.org/icon.png", status_code=302, headers={"Location": icon_url + "?returned=1"})
    requests_mock.get(icon_url + "?returned=1", content=b"icon", complete_qs=True)

    rss_collector.fetch_article_content(article_url)
    assert asyncio.run(rss_collector._fetch_icon(icon_url, source_url=feed_url)).content == b"icon"

    for request in requests_mock.request_history:
        assert "If-None-Match" not in request.headers
        assert "If-Modified-Since" not in request.headers
    for request in requests_mock.request_history[1:3]:
        assert request.headers["Authorization"] == "Bearer source-secret"
        assert request.headers["X-Api-Key"] == "source-secret"
    for request in requests_mock.request_history[3:]:
        assert "Authorization" not in request.headers
        assert "X-Api-Key" not in request.headers


def test_rss_discovers_apple_touch_icon_when_feed_image_fails(rss_collector, requests_mock, monkeypatch):
    import feedparser

    feed_url = "https://feeds.example.com/rss.xml"
    rss_collector.feed_url = feed_url
    validators = {"url": feed_url, "etag": '"feed-only"', "last_modified": None}
    rss_collector.configure_primary_http_resource({"http_validators": validators}, feed_url, manual=False)
    rss_collector.headers["Authorization"] = "Bearer source-secret"
    requests_mock.get("https://example.com/apple-touch-icon.png", status_code=404)
    requests_mock.get("https://example.com/apple-touch-icon-precomposed.png", status_code=404)
    requests_mock.get("https://example.com/favicon.ico", content=b"fallback", headers={"Content-Type": "image/png"})
    requests_mock.get(feed_url, status_code=302, headers={"Location": "https://example.com/feeds/rss.xml"})
    requests_mock.get(
        "https://example.com/feeds/rss.xml",
        text='<rss version="2.0"><channel><title>Feed</title><image><url>../image.png</url></image></channel></rss>',
        headers={"ETag": validators["etag"]},
    )
    feed = rss_collector.get_feed()
    image = requests_mock.get("https://example.com/image.png", status_code=404)
    requests_mock.get(
        "https://example.com/",
        text='<link rel="icon" href="/favicon.ico"><link rel="apple-touch-icon" href="icons/touch.png">',
    )
    requests_mock.get("https://example.com/icons/touch.png", content=b"touch-icon", headers={"Content-Type": "image/png"})
    upload = requests_mock.put(f"{Config.TARANIS_CORE_URL}/worker/osint-sources/source-1/icon", json={})

    rss_collector.update_favicon_from_feed(feedparser.FeedParserDict(feed.feed), "source-1")

    assert image.call_count == 1
    assert upload.call_count == 1
    assert b"touch-icon" in upload.last_request.body
    assert rss_collector.http_validators == validators
    for request in requests_mock.request_history[2:]:
        if request.method == "GET" and request.url.startswith("https://example.com/"):
            assert "Authorization" not in request.headers
            assert "If-None-Match" not in request.headers

    fetch_icon = rss_collector._fetch_icon

    async def slow_fallbacks(url, **kwargs):
        if url != "https://example.com/image.png":
            await asyncio.sleep(60)
        return await fetch_icon(url, **kwargs)

    monkeypatch.setattr(rss_collector, "_fetch_icon", slow_fallbacks)
    requests_mock.get("https://example.com/image.png", content=b"feed-icon", headers={"Content-Type": "image/png"})
    rss_collector.update_favicon_from_feed(feedparser.FeedParserDict(feed.feed), "source-1")

    assert upload.call_count == 2
    assert b"feed-icon" in upload.last_request.body


@pytest.mark.parametrize("entry_limit", [1, 3, 42])
def test_rss_collector_digest_splitting(rss_collector_mock, rss_collector, entry_limit):
    from copy import deepcopy

    from tests.testdata import rss_collector_source_data

    rss_collector_source_data = deepcopy(rss_collector_source_data)
    rss_collector_source_data["rss_collector_max_entries"] = entry_limit
    rss_collector_source_data["parameters"]["DIGEST_SPLITTING"] = True
    rss_collector_source_data["parameters"]["DIGEST_SPLITTING_LIMIT"] = 2
    result = rss_collector.collect(rss_collector_source_data)

    assert result is None
    assert rss_collector.skipped_entries == max(0, 3 - entry_limit)
    assert bool(rss_collector.entry_limit_warning) == (entry_limit < 3)


def test_rss_collector_with_additional_headers(rss_collector_mock, rss_collector):
    from tests.testdata import rss_collector_source_data

    rss_collector_source_data["parameters"]["ADDITIONAL_HEADERS"] = {"Authorization": "Bearer Token1234"}
    result = rss_collector.collect(rss_collector_source_data)

    assert result is None
    assert "Authorization" in rss_collector.headers
    assert rss_collector.headers["Authorization"] == "Bearer Token1234"


def test_rss_collector_initialization_with_additional_headers(rss_collector_mock, rss_collector):
    from tests.testdata import rss_collector_source_data

    rss_collector_source_data["parameters"]["ADDITIONAL_HEADERS"] = {"Authorization": "Bearer Token1234"}
    rss_collector.parse_source(rss_collector_source_data)

    assert "Authorization" in rss_collector.headers
    assert rss_collector.headers["Authorization"] == "Bearer Token1234"


def test_rss_collector_with_multiple_additional_headers(rss_collector_mock, rss_collector):
    from tests.testdata import rss_collector_source_data

    rss_collector_source_data["parameters"]["ADDITIONAL_HEADERS"] = {
        "Authorization": "Bearer Token1234",
        "X-Custom-Header": "CustomValue",
    }
    result = rss_collector.collect(rss_collector_source_data)

    assert result is None
    assert "Authorization" in rss_collector.headers
    assert rss_collector.headers["Authorization"] == "Bearer Token1234"
    assert "X-Custom-Header" in rss_collector.headers
    assert rss_collector.headers["X-Custom-Header"] == "CustomValue"


def test_rss_collector_with_complex(rss_collector_mock, rss_collector):
    from tests.testdata import rss_collector_source_data_complex

    result = rss_collector.collect(rss_collector_source_data_complex)

    assert result is None
    assert "User-Agent" in rss_collector.headers
    assert rss_collector.headers["User-Agent"] == "Mozilla/5.0"
    assert rss_collector.headers["Authorization"] == "Bearer Token1234"
    assert rss_collector.headers["X-API-KEY"] == "12345"
    assert rss_collector.headers["Cookie"] == "firstcookie=1234; second-cookie=4321"


def test_simple_web_collector_basic(simple_web_collector_mock, simple_web_collector, requests_mock):
    from tests.testdata import web_collector_source_data, web_collector_url

    requests_mock.head(web_collector_url, status_code=405)

    result = simple_web_collector.collect(web_collector_source_data)

    assert result is None
    assert any(request.method == "GET" and request.url == web_collector_url for request in requests_mock.request_history)
    assert all(request.method != "HEAD" for request in requests_mock.request_history)


def test_gather_news_items_uses_playwright(browser_web_collector_mock, browser_web_collector_instance):
    from models.assess import NewsItem

    from tests.testdata import web_collector_result_content, web_collector_result_title

    browser_web_collector_instance.web_url = "https://raw.example.com/testweb.html"
    last_modified = "Tue, 11 Aug 2026 09:07:03 GMT"
    browser_web_collector_instance.configure_primary_http_resource(
        {
            "http_validators": {
                "url": browser_web_collector_instance.web_url,
                "etag": None,
                "last_modified": last_modified,
            }
        },
        browser_web_collector_instance.web_url,
        manual=False,
    )
    browser_web_collector_instance.xpath = ""
    items = browser_web_collector_instance.gather_news_items()
    browser_web_collector_mock.fetch_content_with_js.assert_called_once_with(browser_web_collector_instance.web_url, "")
    browser_web_collector_mock.stop_playwright_if_needed.assert_called_once()
    assert "If-Modified-Since" not in browser_web_collector_mock.request_headers

    story = items[0]
    assert isinstance(items, list)
    assert len(items) == 1
    assert isinstance(items[0], NewsItem)
    assert story.title == web_collector_result_title
    assert story.content.startswith(web_collector_result_content)
    assert story.link == browser_web_collector_instance.web_url
    assert story.source == browser_web_collector_instance.web_url
    assert story.published.isoformat() == "2026-08-11T09:07:03"


def test_simple_web_collector_xpath(simple_web_collector_mock, simple_web_collector):
    from tests.testdata import web_collector_source_data, web_collector_source_xpath

    web_collector_source_data["parameters"]["XPATH"] = web_collector_source_xpath
    result = simple_web_collector.collect(web_collector_source_data)

    assert result is None


def test_simple_web_collector_with_additional_headers(simple_web_collector_mock, simple_web_collector):
    from tests.testdata import web_collector_source_data

    web_collector_source_data["parameters"]["ADDITIONAL_HEADERS"] = {"Authorization": "Bearer Token1234"}
    result = simple_web_collector.collect(web_collector_source_data)

    assert result is None
    assert "Authorization" in simple_web_collector.headers
    assert simple_web_collector.headers["Authorization"] == "Bearer Token1234"


def test_simple_web_collector_collect(simple_web_collector_mock, simple_web_collector, requests_mock):
    from tests.testdata import web_collector_result_content, web_collector_result_title, web_collector_url

    result_item = simple_web_collector.news_item_from_article(web_collector_url)

    assert result_item.title == web_collector_result_title
    # assert result_item.author == "John Doe"
    assert result_item.content.startswith(web_collector_result_content)

    requests_mock.get(web_collector_url, text='<nav><img src="/logo"></nav><article><img src="/chart.png" alt="Chart"></article>')
    simple_web_collector.collect_images = True
    item = simple_web_collector.news_item_from_article(web_collector_url)
    assert item.title == web_collector_url
    assert list(item.image_candidates.values()) == ["Chart"]


def test_simple_web_collector_digest_splitting(simple_web_collector_mock, simple_web_collector):
    from tests.testdata import web_collector_source_data

    web_collector_source_data["parameters"]["XPATH"] = "//*"
    web_collector_source_data["parameters"]["DIGEST_SPLITTING"] = True
    web_collector_source_data["parameters"]["DIGEST_SPLITTING_LIMIT"] = 2
    result = simple_web_collector.collect(web_collector_source_data)

    assert result is None


def test_rt_collector_collect(rt_mock, rt_collector, requests_mock):
    from tests.collectors import rt_testdata

    source = {
        **rt_testdata.rt_collector_source_data,
        "parameters": effective_parameter_values(
            "RT_COLLECTOR",
            {**rt_testdata.rt_collector_source_data["parameters"], "FIELDS_TO_INCLUDE": "Subject,Status"},
        ),
    }
    result = rt_collector.collect(source)
    assert result is None
    assert rt_collector.affected_story_ids == {"rt-story-1"}
    published = requests_mock.request_history[-1].json()
    assert published["attributes"] == [
        {"key": "Status", "value": "new"},
        {"key": "Subject", "value": "Test Ticket 1"},
        {"key": "rt_id", "value": "1/2024-01-01T12:00:00Z"},
    ]
    assert rt_collector.preview_collector(source)[0]["title"] == "attachment"

    source["parameters"].pop("FIELDS_TO_INCLUDE")
    source["parameters"] = effective_parameter_values("RT_COLLECTOR", source["parameters"])
    assert rt_collector.collect(source) is None
    published = requests_mock.request_history[-1].json()
    assert {attribute["key"] for attribute in published["attributes"]} >= {"Subject", "Status", "Created", "IP", "rt_id"}

    requests_mock.get(rt_testdata.rt_attachment_1_url, exc=requests.exceptions.ConnectionError("connection failed"))
    assert rt_collector.get_attachment_values(rt_testdata.rt_attachment_1_url) == {}
    requests_mock.get(rt_testdata.rt_ticket_attachments_url, exc=requests.exceptions.ReadTimeout("read timed out"))
    assert rt_collector.get_ticket_attachments(1) == []
    requests_mock.get(rt_testdata.rt_ticket_url, exc=requests.exceptions.ConnectTimeout("connect timed out"))
    assert rt_collector.get_ticket(1) == {}
    assert rt_collector.collect(source) is None


def test_rt_collector_no_tickets_error(rt_mock, rt_collector):
    from tests.collectors import rt_testdata

    # query did not return tickets
    error_msg = f"No tickets available for {rt_testdata.rt_base_url}"

    with pytest.raises(RuntimeError) as exception:
        _ = rt_collector.collect(rt_testdata.rt_collector_no_tickets_source_data)
    assert str(exception.value) == error_msg


def test_rt_collector_malformed_json_error(rt_mock, rt_collector):
    import json

    from tests.collectors import rt_testdata

    # query response contains malformed json
    error_msg = "Expecting ':' delimiter: line 1 column 13 (char 12)"

    with pytest.raises((json.decoder.JSONDecodeError, requests.exceptions.JSONDecodeError)) as exception:
        _ = rt_collector.collect(rt_testdata.rt_malformed_json_source_data)
    assert str(exception.value) == error_msg


def test_misp_collector_collect(misp_collector_mock, misp_collector):
    from tests.misp_collector_test_data import source

    result = misp_collector.collect(source)

    assert result is None
    assert misp_collector.affected_story_ids == {"misp-story-1"}


@pytest.mark.parametrize("input_news_items", [news_items, news_items[2:], news_items[:: len(news_items) - 1], [news_items[-1]]])
def test_filter_by_word_list_empty_wordlist(rss_collector, input_news_items):
    emptylist_results = rss_collector.filter_by_word_list(input_news_items, [])

    assert emptylist_results == input_news_items


def test_filter_by_word_list_matches_title_content_boundary(rss_collector):
    from models.assess import NewsItem

    item = NewsItem(osint_source_id="source-1", title="foo", content="bar")
    word_lists = [{"usage": ["COLLECTOR_INCLUDELIST"], "entries": [{"value": "bar"}]}]

    assert rss_collector.filter_by_word_list([item], word_lists) == [item]


@pytest.mark.parametrize(
    "input_news_items,expected_news_items",
    [(news_items, news_items[:2]), (news_items[2:], []), (news_items[:: len(news_items) - 1], [news_items[0]]), ([news_items[-1]], [])],
)
def test_filter_by_word_list_include_list(rss_collector, input_news_items, expected_news_items):
    from tests.testdata import include_list

    include_list_results = rss_collector.filter_by_word_list(input_news_items, include_list)

    assert include_list_results == expected_news_items


@pytest.mark.parametrize(
    "input_news_items,expected_news_items",
    [
        (news_items, news_items[:: len(news_items) - 1]),
        (news_items[2:], [news_items[-1]]),
        (news_items[:: len(news_items) - 1], news_items[:: len(news_items) - 1]),
        ([news_items[-1]], [news_items[-1]]),
    ],
)
def test_filter_by_word_list_exclude_list(rss_collector, input_news_items, expected_news_items):
    from tests.testdata import exclude_list

    exclude_list_results = rss_collector.filter_by_word_list(input_news_items, exclude_list)

    assert exclude_list_results == expected_news_items


@pytest.mark.parametrize(
    "input_news_items,expected_news_items",
    [(news_items, news_items[:2]), (news_items[2:], []), (news_items[:: len(news_items) - 1], [news_items[0]]), ([news_items[-1]], [])],
)
def test_filter_by_word_list_include_multiple_list(rss_collector, input_news_items, expected_news_items):
    from tests.testdata import include_multiple_list

    include_list_results = rss_collector.filter_by_word_list(input_news_items, include_multiple_list)

    assert include_list_results == expected_news_items


@pytest.mark.parametrize(
    "input_news_items,expected_news_items",
    [
        (news_items, news_items[:: len(news_items) - 1]),
        (news_items[2:], [news_items[-1]]),
        (news_items[:: len(news_items) - 1], news_items[:: len(news_items) - 1]),
        ([news_items[-1]], [news_items[-1]]),
    ],
)
def test_filter_by_word_list_exclude_multiple_list(rss_collector, input_news_items, expected_news_items):
    from tests.testdata import exclude_multiple_list

    exclude_list_results = rss_collector.filter_by_word_list(input_news_items, exclude_multiple_list)

    assert exclude_list_results == expected_news_items


@pytest.mark.parametrize(
    "input_news_items,expected_news_items",
    [(news_items, [news_items[0]]), (news_items[2:], []), (news_items[:: len(news_items) - 1], [news_items[0]]), ([news_items[-1]], [])],
)
def test_filter_by_word_list_include_exclude_list(rss_collector, input_news_items, expected_news_items):
    from tests.testdata import include_exclude_list

    include_exclude_list_results = rss_collector.filter_by_word_list(input_news_items, include_exclude_list)

    assert include_exclude_list_results == expected_news_items


@pytest.mark.parametrize(
    "input_news_items,expected_news_items",
    [(news_items, [news_items[0]]), (news_items[2:], []), (news_items[:: len(news_items) - 1], [news_items[0]]), ([news_items[-1]], [])],
)
def test_filter_by_word_list_include_exclude_multiple_lists(rss_collector, input_news_items, expected_news_items):
    from tests.testdata import multiple_include_exclude_list

    include_exclude_list_results = rss_collector.filter_by_word_list(input_news_items, multiple_include_exclude_list)

    assert include_exclude_list_results == expected_news_items


@pytest.mark.parametrize(
    "parameters,expected,expected_timeout",
    [
        # Happy path: all fields present, typical values
        (
            {
                "URL": "https://example.com",
                "API_KEY": "secret",
                "PROXY_SERVER": "http://proxy:8080",
                "ADDITIONAL_HEADERS": {"User-Agent": "TaranisAI/1.0", "X-Test": "1"},
                "SSL_CHECK": True,
                "SHARING_GROUP_ID": 42,
                "ORGANISATION_ID": "org-123",
                "REQUEST_TIMEOUT": 15,
                "DAYS_WITHOUT_CHANGE": 7,
            },
            {
                "url": "https://example.com",
                "api_key": "secret",
                "proxies": {"ftp": "http://proxy:8080", "http": "http://proxy:8080", "https": "http://proxy:8080"},
                "headers": {"User-Agent": "TaranisAI/1.0", "X-Test": "1"},
                "ssl": True,
                "sharing_group_id": 42,
                "org_id": "org-123",
                "days_without_change": 7,
            },
            15,
        ),
        # Happy path: minimal required fields, others default
        (
            {"URL": "u", "API_KEY": "k"},
            {
                "url": "u",
                "api_key": "k",
                "proxies": None,
                "headers": {"User-Agent": "TaranisAI/1.0"},
                "ssl": False,
                "sharing_group_id": None,
                "org_id": "",
                "days_without_change": None,
            },
            Config.REQUESTS_TIMEOUT,
        ),
        (
            {"URL": "u", "API_KEY": "k", "SHARING_GROUP_ID": 99},
            {
                "url": "u",
                "api_key": "k",
                "proxies": None,
                "headers": {"User-Agent": "TaranisAI/1.0"},
                "ssl": False,
                "sharing_group_id": 99,
                "org_id": "",
                "days_without_change": None,
            },
            Config.REQUESTS_TIMEOUT,
        ),
    ],
    ids=[
        "all_fields_typical",
        "minimal_required",
        "sharing_group_id",
    ],
)
def test_parse_parameters_happy_and_edge(parameters, expected, expected_timeout):
    from worker.collectors.misp_collector import MispCollector

    collector = MispCollector()

    collector.parse_parameters(parameters)

    assert collector.url == expected["url"]
    assert collector.api_key == expected["api_key"]
    assert collector.proxies == expected["proxies"]
    assert collector.headers == expected["headers"]
    assert collector.ssl == expected["ssl"]
    assert collector.sharing_group_id == expected["sharing_group_id"]
    assert collector.org_id == expected["org_id"]
    assert collector.days_without_change == expected["days_without_change"]
    assert collector.core_api.timeout == expected_timeout


@pytest.mark.parametrize(
    "parameters,missing_field,expected_message",
    [
        # Error: missing URL
        ({"API_KEY": "k"}, "URL", "Missing URL parameter"),
        # Error: missing API_KEY
        ({"URL": "u"}, "API_KEY", "Missing API_KEY parameter"),
        # Error: both missing
        ({}, "URL", "Missing URL parameter"),
        # Error: URL present but empty string
        ({"URL": "", "API_KEY": "k"}, "URL", "Missing URL parameter"),
        # Error: API_KEY present but empty string
        ({"URL": "u", "API_KEY": ""}, "API_KEY", "Missing API_KEY parameter"),
    ],
    ids=["missing_url", "missing_api_key", "missing_both", "url_empty_string", "api_key_empty_string"],
)
def test_parse_parameters_error_cases(parameters, missing_field, expected_message):
    from worker.collectors.misp_collector import MispCollector

    collector = MispCollector()

    with pytest.raises(ValueError) as excinfo:
        collector.parse_parameters(parameters)
    assert expected_message in str(excinfo.value)


def test_article_capture_follows_selected_content_and_checks_redirects(rss_collector, monkeypatch, requests_mock):
    import base64
    from functools import partial
    from io import BytesIO
    from unittest.mock import AsyncMock, MagicMock

    import feedparser
    from aiodns import DNSResolver
    from PIL import Image, ImageDraw

    from worker.collectors.news_images import download_image

    url = "https://feed.example/articles/1"
    entry = feedparser.FeedParserDict(
        link="https://[broken/article",
        title="A diagram",
        description='<base href="/assets/"><aside><img src="/logo"></aside><main>Example<img src="/v2/cover.png" alt=" Cover &amp; key "><img src="chart.png" alt="   "></main>',
        links=[{"rel": "enclosure", "type": "image/png", "href": "cover.png"}],
    )
    source = {"id": "source", "parameters": {"FEED_URL": url, "XPATH": "//main", "USE_FEED_CONTENT": True}}
    rss_collector.parse_source(source)
    assert not rss_collector.parse_feed_entry(entry, source).image_candidates
    source["parameters"]["COLLECT_IMAGES"] = True
    rss_collector.parse_source(source)
    redirected_url = "https://feed.example/v2/rss.xml"
    requests_mock.get(url, status_code=302, headers={"Location": redirected_url})
    requests_mock.get(redirected_url, text='<rss version="2.0"><channel><title>Feed</title></channel></rss>')
    rss_collector.get_feed()
    item = rss_collector.parse_feed_entry(entry, source)
    cover_url = "https://feed.example/v2/cover.png"
    chart_url = "https://feed.example/assets/chart.png"
    assert item.image_candidates == {cover_url: "Cover & key", chart_url: None}
    monkeypatch.setattr("worker.collectors.news_images.get_environ_proxies", lambda _: {})
    original_resolve = DNSResolver.getaddrinfo
    monkeypatch.setattr(
        DNSResolver,
        "getaddrinfo",
        lambda dns, host, **kwargs: original_resolve(dns, "1.1.1.1" if host == "feed.example" else host, **kwargs),
    )

    picture = Image.linear_gradient("L").resize((500, 334)).convert("RGB")
    ImageDraw.Draw(picture).ellipse((50, 75, 310, 210), fill="navy")
    thumbnail = picture.resize((154, 87), Image.Resampling.LANCZOS, box=(0, 0, 500, 282))

    async def chunks(data, _size):
        yield data

    files = {}
    responses = {}
    for image_url, image, quality in ((cover_url, picture, 88), (chart_url, thumbnail, 50)):
        buffer = BytesIO()
        image.save(buffer, format="JPEG", quality=quality)
        files[image_url] = buffer.getvalue()
        response = MagicMock(spec=requests.AsyncResponse)
        response.status_code = 200
        response.headers = {}
        response.is_redirect = False
        response.iter_content.side_effect = partial(chunks, files[image_url])
        responses[image_url] = response
    send = AsyncMock(side_effect=lambda request, **kwargs: responses[request.url])
    monkeypatch.setattr(requests.adapters.AsyncHTTPAdapter, "send", send)
    lookup = f"{Config.TARANIS_CORE_URL}/worker/news-items/known-images"
    requests_mock.post(lookup, json={"urls": {}, "at_capacity": False})
    published = requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", json={"story_ids": ["story"]})
    assert rss_collector.publish([item], source) == "Collected 1 stories"
    (captured,) = published.last_request.json()[0]["captured_images"]
    assert (captured["source_url"], captured["aliases"], captured["alt_text"]) == (cover_url, [chart_url], "Cover & key")
    assert base64.b64decode(captured["data"]) == files[cover_url]
    response = responses[chart_url]
    response.is_redirect = True
    response.headers = {"Location": "http://localhost/private"}
    with pytest.raises(ValueError, match="not public"):
        asyncio.run(download_image(chart_url))
    assert send.await_count == 3

    async def stalled_chunks(_size):
        yield b"incomplete"
        await asyncio.Event().wait()

    response.is_redirect = False
    response.iter_content.side_effect = stalled_chunks
    response.__aexit__.reset_mock()
    monkeypatch.setattr("worker.collectors.news_images.IMAGE_TIMEOUT_SECONDS", 0.1)
    assert asyncio.run(rss_collector._capture_images({chart_url: None}, None, 1024)) == []
    assert rss_collector.skipped_images == 1
    response.__aexit__.assert_awaited_once()

    stored = requests_mock.post(lookup, json={"urls": {cover_url: "stored-id"}, "at_capacity": False})
    rss_collector.skipped_images = 0
    send.reset_mock()
    assert rss_collector.publish([item], source) == "Collected 1 stories. Skipped 1 images"
    assert stored.called and send.await_count == 1
    assert send.await_args.args[0].url == chart_url
    assert published.last_request.json()[0]["known_image_descriptions"] == {"stored-id": "Cover & key"}
    assert published.last_request.json()[0]["captured_images"] == []
    requests_mock.post(lookup, json={"urls": {cover_url: "stored-id"}, "at_capacity": True})
    rss_collector.skipped_images = 0
    send.reset_mock()
    assert rss_collector.publish([item], source) == "Collected 1 stories. Skipped 1 at the per-item image limit"
    send.assert_not_awaited()
    assert published.last_request.json()[0]["known_image_descriptions"] == {"stored-id": "Cover & key"}
    requests_mock.post(lookup, json={"urls": {cover_url: "stored-id"}, "at_capacity": False})

    requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", json={"story_ids": ["story"], "news_item_ids": ["item"]})
    rss_collector.skipped_images = 0
    source["parameters"]["PROXY_SERVER"] = "http://proxy.example"
    send.reset_mock()
    result = rss_collector.publish_with_images([item], source)
    assert result == {
        "message": "Collected 1 stories. Skipped 1 images (1 required a proxy)",
        "story_ids": ["story"],
        "news_item_ids": ["item"],
    }
    send.assert_not_awaited()


def test_publish_with_stalled_image_dns(rss_collector, monkeypatch, requests_mock):
    import socket
    from functools import partial
    from time import monotonic

    from aiodns import DNSResolver

    from worker.collectors import news_images

    item = news_items[0].model_copy(update={"image_candidates": {"https://stalled.example./image.png": None}})
    source = {"id": item.osint_source_id, "parameters": {"COLLECT_IMAGES": True}}
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items/known-images", json={"urls": {}, "at_capacity": False})
    published = requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", json={"story_ids": ["story"]})
    monkeypatch.setattr(news_images, "IMAGE_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(news_images, "get_environ_proxies", lambda _: {})
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as silent_dns:
        silent_dns.bind(("127.0.0.1", 0))
        silent_dns.setblocking(False)
        monkeypatch.setattr(news_images, "DNSResolver", partial(DNSResolver, nameservers=["127.0.0.1"], udp_port=silent_dns.getsockname()[1]))

        started = monotonic()
        assert rss_collector.publish([item], source) == "Collected 1 stories. Skipped 1 images"
        assert monotonic() - started < 1
        assert silent_dns.recv(512)
    assert published.last_request.json()[0]["captured_images"] == []
