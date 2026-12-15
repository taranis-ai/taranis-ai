import asyncio
import errno
from unittest.mock import Mock
from urllib.parse import quote, urljoin

import niquests as requests
import pytest
from models.worker_parameters import effective_parameter_values

from tests import testdata
from tests.testdata import news_items
from worker.collectors.playwright_manager import BrowserHTTPError, PlaywrightManager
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
    assert str(exception.value) == "Source was not modified"
    assert requests_mock.request_history[-1].headers["If-Modified-Since"] == "Fri, 20 Mar 2020 12:00:00 GMT"

    with pytest.raises(requests.exceptions.HTTPError) as exception:
        response = base_web_collector.send_get_request("https://test.org/429")
    assert str(exception.value) == "Got Response 429 Too Many Requests. Schedule collection less frequently."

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
@pytest.mark.parametrize("capture", [False, True])
def test_external_get_falls_back_to_tcp_on_emsgsize(base_web_collector, requests_mock, monkeypatch, error_type, capture):
    url = "https://test.org/article"
    error = error_type("connection broken")
    error.__context__ = requests.packages.urllib3.exceptions.ProtocolError("connection broken")
    error.__context__.__cause__ = OSError(errno.EMSGSIZE, "Message too long")
    monkeypatch.setattr(Config, "DISABLE_HTTP3", False)
    sessions = Mock(wraps=requests.Session)
    monkeypatch.setattr(requests, "Session", sessions)
    post = requests_mock.post(url, exc=error)
    article = requests_mock.get(url, [{"exc": error}, {"text": "complete article"}, {"exc": error}])
    with base_web_collector.open_source({"id": "source", "parameters": {"COLLECT_IMAGES": capture}}):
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
    )
    from worker.collectors.base_web_collector import NoChangeError
    from worker.collectors.rss_collector import RSSCollectorError

    with pytest.raises(NoChangeError) as exception:
        rss_collector.collect(rss_collector_source_data_not_modified)
    assert str(exception.value) == "Source was not modified"

    with pytest.raises(RSSCollectorError) as exception:
        rss_collector.collect(rss_collector_source_data_no_content)
    assert str(exception.value) == "No parseable RSS or Atom feed was detected. An alternate feed was detected."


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


def test_rss_publish_error_propagates(rss_collector, requests_mock):
    from models.assess import NewsItem

    from worker.collectors.base_collector import CollectionPublishError

    requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", status_code=500, text="failed")

    with pytest.raises(RuntimeError, match="Cannot add news items"):
        rss_collector.publish([NewsItem(osint_source_id="source-1", title="Item")], {"parameters": {}})

    requests_mock.post(
        f"{Config.TARANIS_CORE_URL}/worker/news-items",
        status_code=400,
        json={"error": "Later item failed", "story_ids": ["committed-story"]},
    )
    with pytest.raises(CollectionPublishError) as failure:
        rss_collector.publish([NewsItem(osint_source_id="source-1", title="Item")], {"id": "source-1", "parameters": {}})
    assert rss_collector.affected_story_ids == {"committed-story"}
    assert failure.value.story_ids == ["committed-story"]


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
    feed = rss_collector.get_feed({})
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
def test_rss_collector_digest_splitting(rss_collector_mock, rss_collector, requests_mock, entry_limit):
    from copy import deepcopy

    from tests.testdata import rss_collector_source_data, rss_collector_targets, rss_collector_url

    body = "The research team published its findings after reviewing the data collected throughout the year."
    article_url = rss_collector_targets[0]
    feed = (
        "<rss version='2.0'><channel><title>Digest feed</title><link>https://cert.at/</link>"
        f"<item><description><![CDATA[<a href='{article_url}'>Article</a>]]></description></item>"
        "<item><title>Digest without a summary</title></item>"
        "<item><description>Third digest</description></item></channel></rss>"
    )
    requests_mock.get(rss_collector_url, text=feed)
    requests_mock.get(article_url, text=f"<html><body><article><p>{body}</p></article></body></html>")
    published = requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", json={"message": "News items added"})
    rss_collector_source_data = deepcopy(rss_collector_source_data)
    rss_collector_source_data["rss_collector_max_entries"] = entry_limit
    rss_collector_source_data["parameters"]["DIGEST_SPLITTING"] = True
    rss_collector_source_data["parameters"]["DIGEST_SPLITTING_LIMIT"] = 2
    result = rss_collector.collect(rss_collector_source_data)

    assert result == "News items added"
    assert published.call_count == 1
    assert [(item["title"], item["content"]) for item in published.last_request.json()] == [("", body)]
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

    from tests.testdata import web_collector_result_content, web_collector_result_title, web_collector_source_xpath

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
    source = {
        "id": "browser",
        "parameters": {"WEB_URL": browser_web_collector_instance.web_url, "BROWSER_MODE": True, "XPATH": web_collector_source_xpath},
    }
    with browser_web_collector_instance.open_source(source):
        items = list(browser_web_collector_instance.collect_news())
    browser_web_collector_mock.fetch_content_with_js.assert_called_once_with(
        browser_web_collector_instance.web_url, web_collector_source_xpath
    )
    browser_web_collector_mock.stop_playwright_if_needed.assert_called_once()
    assert "If-Modified-Since" not in browser_web_collector_mock.request_headers

    story = items[0]
    assert isinstance(items, list)
    assert len(items) == 1
    assert isinstance(items[0], NewsItem)
    assert story.title == web_collector_result_title
    assert story.content.lstrip().startswith(web_collector_result_content)
    assert story.link == browser_web_collector_instance.web_url
    assert story.source == browser_web_collector_instance.web_url
    assert story.published.isoformat() == "2026-08-11T09:07:03"


def test_simple_web_collector_xpath(simple_web_collector_mock, simple_web_collector):
    from tests.testdata import web_collector_source_data, web_collector_source_xpath

    web_collector_source_data["parameters"]["XPATH"] = web_collector_source_xpath
    result = simple_web_collector.collect(web_collector_source_data)

    assert result is None


@pytest.mark.parametrize("xpath", ["//article[1]", "//article"], ids=["single-match", "multiple-matches"])
def test_browser_xpath_collects_first_match(simple_web_collector, xpath):
    html = """
        <script>
          setTimeout(() => {
            document.body.innerHTML = '<article hidden>First article</article><article>Second article</article>';
          }, 250);
        </script>
    """
    source = {
        "id": "test_source",
        "parameters": {
            "WEB_URL": f"data:text/html,{quote(html)}",
            "BROWSER_MODE": True,
            "XPATH": xpath,
        },
    }

    [item] = simple_web_collector.preview_collector(source)

    assert item["content"] == "First article"


def test_browser_xpath_timeout_extracts_loaded_page():
    manager = PlaywrightManager()
    try:
        manager._ensure_started()
        assert manager.page is not None
        manager.page.set_default_timeout(1_000)

        html, _ = manager.fetch_content_with_js("data:text/html,<article>Loaded article</article>", "//main")

        assert "Loaded article" in html

        url = "https://example.test/stalled"
        manager.page.route(url, lambda route: None)
        with pytest.raises(requests.exceptions.Timeout):
            manager.fetch_content_with_js(url, "//main")
    finally:
        manager.stop_playwright_if_needed()


def test_rss_browser_xpath_miss_keeps_feed_title(rss_collector, requests_mock, monkeypatch):
    feed_url = "https://example.test/feed"
    article_url = "https://example.test/article"
    source = {
        "id": "test_source",
        "last_attempted": "2026-08-11T09:00:00",
        "parameters": {"FEED_URL": feed_url, "BROWSER_MODE": True, "XPATH": "//article"},
    }
    requests_mock.get(
        feed_url,
        text=f'<rss version="2.0"><channel><item><title>Feed title</title><link>{article_url}</link></item></channel></rss>',
    )
    published = requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/news-items", json={"message": "News items added"})
    manager = PlaywrightManager()
    try:
        manager._ensure_started()
        assert manager.page is not None
        manager.page.set_default_timeout(1_000)
        manager.page.route(article_url, lambda route: route.fulfill(content_type="text/html", body="<p>Outside XPath</p>"))
        monkeypatch.setattr("worker.collectors.base_web_collector.PlaywrightManager", lambda *_: manager)

        assert rss_collector.collect(source) == "News items added"
        [item] = published.last_request.json()
        assert item["title"] == "Feed title"
        assert not item["content"]
    finally:
        if manager.page and not manager.page.is_closed():
            manager.stop_playwright_if_needed()


@pytest.mark.parametrize("xpath", ["", "//article"], ids=["no-xpath", "xpath"])
def test_browser_fetch_returns_loaded_article_when_network_stays_busy(caplog, xpath):
    url = "https://example.test/article"
    pending_url = "https://example.test/pending"
    last_modified = "Tue, 11 Aug 2026 09:07:03 GMT"
    manager = PlaywrightManager()
    try:
        manager._ensure_started()
        page = manager.page
        assert page is not None
        page.set_default_timeout(7_000 if xpath else 2_000)
        body = '<article>Loaded article</article><img src="/pending">'
        if xpath:
            body += "<script>setTimeout(() => { document.querySelector('article').textContent = 'Delayed article'; }, 5500);</script>"
        page.route(
            url,
            lambda route: route.fulfill(
                content_type="text/html",
                headers={"Last-Modified": last_modified},
                body=body,
            ),
        )
        page.route(pending_url, lambda route: None)

        with caplog.at_level("DEBUG"), page.expect_request(pending_url):
            html, modified = manager.fetch_content_with_js(url, xpath)

        assert ("<article>Delayed article</article>" if xpath else "<article>Loaded article</article>") in html
        assert modified == last_modified
        assert "Browser did not reach network idle" in caplog.text
    finally:
        manager.stop_playwright_if_needed()


def test_browser_fetch_rechecks_http_status_for_fragment_after_error():
    url = "https://example.test/missing"
    manager = PlaywrightManager(collect_images=True, headers={"X-Test": "value"})
    try:
        manager._ensure_started()
        assert manager.context is not None
        manager.context.route(url, lambda route: route.fulfill(status=404, content_type="text/html", body="<article>Page missing</article>"))

        for link in (url, f"{url}#article"):
            with pytest.raises(BrowserHTTPError) as error:
                manager.fetch_content_with_js(link)
            assert error.value.status_code == 404
    finally:
        manager.stop_playwright_if_needed()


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
    assert result_item.content.startswith(web_collector_result_content)

    # Image-only gallery with a hidden slide and repeated thumbnails.
    requests_mock.get(
        web_collector_url,
        text='<nav><img src="/logo"></nav><article>'
        + '<img src=" ">' * 8
        + """
          <img src="/cover-crop.jpg">
          <a data-src="/lead.jpg"><img src="/cover-crop.jpg" srcset="/cover-large.jpg 960w" alt="Cover photo"></a>
          <div aria-hidden="true" data-thumb-src="/small.jpg" data-src="/lead.jpg"><img src="/small.jpg"></div>
          <div data-thumb-src="/second-small.jpg" data-src="/second.jpg"><img src="/second-small.jpg"></div>
          <button><img src="/small.jpg"></button>
        </article>""",
    )
    simple_web_collector.collect_images = True
    item = simple_web_collector.news_item_from_article(web_collector_url)
    assert item.title == web_collector_url
    assert item.select_images()[0] == {
        urljoin(web_collector_url, "/lead.jpg"): "Cover photo",
        urljoin(web_collector_url, "/second.jpg"): None,
    }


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
    assert published["news_items"][0]["attributes"] == [{"key": "rt_attachment_id", "value": "1"}]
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


def test_misp_partial_import_dispatches_committed_stories(misp_collector_mock, misp_collector, requests_mock):
    from tests.misp_collector_test_data import source

    requests_mock.post(
        f"{Config.TARANIS_CORE_URL}/worker/misp/stories",
        status_code=409,
        json={"error": "Some stories could not be added", "details": {"story_ids": ["committed-story"]}},
    )
    bots = requests_mock.put(f"{Config.TARANIS_CORE_URL}/worker/post-collection-bots", json={})
    with pytest.raises(RuntimeError, match="Cannot import MISP stories"):
        misp_collector.collect(source)
    assert bots.call_count == 1
    assert bots.last_request.json()["story_ids"] == ["committed-story"]


def test_misp_collector_collect(misp_collector_mock, misp_collector, requests_mock):
    from tests.misp_collector_test_data import source

    result = misp_collector.collect(source)

    assert result is None
    assert misp_collector.affected_story_ids == {"misp-story-1"}
    articles = requests_mock.last_request.json()[0]["news_items"]
    assert articles[0]["hash"] == "446f77f9a65c7d45f31dd813d5da4589541a2cf9013373897910dc84fc148d53"
    assert articles[0]["osint_source_id"] == source["id"]


def test_filter_by_word_list_matches_title_content_boundary(rss_collector):
    from models.assess import NewsItem

    item = NewsItem(osint_source_id="source-1", title="foo", content="bar")
    word_lists = [{"usage": ["COLLECTOR_INCLUDELIST"], "entries": [{"value": "bar"}]}]

    assert list(rss_collector.filter_by_word_list([item], word_lists)) == [item]


@pytest.mark.parametrize(
    ("word_lists", "expected"),
    [
        ([], news_items),
        (testdata.include_list, news_items[:2]),
        (testdata.include_multiple_list, news_items[:2]),
        (testdata.exclude_list, [news_items[0], news_items[-1]]),
        (testdata.exclude_multiple_list, [news_items[0], news_items[-1]]),
        (testdata.include_exclude_list, news_items[:1]),
        (testdata.multiple_include_exclude_list, news_items[:1]),
    ],
    ids=["empty", "include", "multiple-includes", "exclude", "multiple-excludes", "combined", "multiple-combined"],
)
def test_filter_by_word_list(rss_collector, word_lists, expected):
    assert list(rss_collector.filter_by_word_list(iter(news_items), word_lists)) == expected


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


def test_article_capture_follows_selected_content(rss_collector, requests_mock, caplog, monkeypatch):
    import base64
    from io import BytesIO

    import feedparser
    from PIL import Image, ImageFile

    url = "https://feed.example/articles/1"
    entry = feedparser.FeedParserDict(
        link="https://[broken/article",
        title="A diagram",
        description='<base href="/assets/"><aside><img src="/logo"></aside><main>Example<img src="/v2/cover.png" alt=" Cover &amp; key "><img src="chart.png" alt="   "></main>',
        links=[{"rel": "enclosure", "type": "image/png", "href": "cover.png"}],
    )
    source = {"id": "source", "parameters": {"FEED_URL": url, "XPATH": "//main", "USE_FEED_CONTENT": True}}
    rss_collector.parse_source(source)
    assert rss_collector.parse_feed_entry(entry, source).select_images is None
    source["parameters"]["COLLECT_IMAGES"] = True
    rss_collector.parse_source(source)
    redirected_url = "https://feed.example/v2/rss.xml"
    requests_mock.get(url, status_code=302, headers={"Location": redirected_url})
    requests_mock.get(redirected_url, text='<rss version="2.0"><channel><title>Feed</title></channel></rss>')
    rss_collector.get_feed(source)
    item = rss_collector.parse_feed_entry(entry, source)
    cover_url = "https://feed.example/v2/cover.png"
    chart_url = "https://feed.example/assets/chart.png"
    assert item.select_images()[0] == {cover_url: "Cover & key", chart_url: None}

    entry.update(link="", title="", description=entry["description"].replace("Example", "&nbsp;"))
    (item,) = rss_collector.collect_news(feedparser.FeedParserDict(feed={}, entries=[entry]), source)
    assert item.title == cover_url
    assert not item.content

    files = {}
    for image_url, color in ((cover_url, "navy"), (chart_url, "red")):
        buffer = BytesIO()
        Image.new("RGB", (2, 3), color).save(buffer, "PNG" if image_url == cover_url else "JPEG")
        files[image_url] = buffer.getvalue()
        requests_mock.get(image_url, content=files[image_url])
    endpoint = f"{Config.TARANIS_CORE_URL}/worker/news-items"
    requests_mock.post(f"{endpoint}/prepare", json={"needs_images": [0]})
    published = requests_mock.post(endpoint, json={"story_ids": ["story"]})
    with rss_collector.open_source(source):
        assert rss_collector.publish([item], source) == "Collected 1 stories"
        assert published.call_count == 1
        captures = published.last_request.json()[0]["captured_images"]
        assert [(c["source_url"], c["alt_text"]) for c in captures] == [(cover_url, "Cover & key"), (chart_url, None)]
        assert all(base64.b64decode(c["data"]) == files[c["source_url"]] for c in captures)

        duplicate = requests_mock.post(endpoint, json={"counts": {"unchanged": 1}, "images_on_duplicates": 2})
        result = rss_collector.publish_articles([item], source)
        assert duplicate.called and "Skipped 2 images from duplicate articles" in result["warning"]

        # Simulate the PDF presenter's Pillow setting even when running this test alone.
        monkeypatch.setattr(ImageFile, "LOAD_TRUNCATED_IMAGES", True)
        png = files[cover_url]
        requests_mock.get(cover_url, content=png[: png.index(b"IDAT") + 5])
        published = requests_mock.post(endpoint, json={"story_ids": ["story"]})
        rss_collector.publish([item], source)
        assert ImageFile.LOAD_TRUNCATED_IMAGES
        assert rss_collector.skipped_images == 1
        assert [c["source_url"] for c in published.last_request.json()[0]["captured_images"]] == [chart_url]
        assert cover_url in caplog.text

        # An unchanged article completes in one POST, before even selecting an image.
        repeat = requests_mock.post(f"{endpoint}/prepare", json={"counts": {"unchanged": 1}})
        item.select_images = Mock(side_effect=AssertionError("Selected images for an unchanged article"))
        assert rss_collector.publish_articles([item], source)["news_item_ids"] == []
        assert repeat.call_count == 1
        assert published.call_count == 1
        assert "captured_images" not in repeat.last_request.json()[0]

    source["parameters"]["USE_FEED_CONTENT"] = False
    entry.update(link="https://feed.example/v2/empty", title="A diagram")
    requests_mock.get(entry["link"], content=b"")
    with rss_collector.open_source(source):
        assert rss_collector.parse_feed_entry(entry, source).select_images()[0] == {cover_url: None}


def test_article_selects_declared_renditions_before_downloading(simple_web_collector, requests_mock):
    page = "https://news.example/article"
    requests_mock.get(
        page,
        text="""
        <nav><article><img src="/teaser"></article></nav><main><article><h1>Figures</h1>
        <div aria-hidden="true"><img src="/blur"></div><img width="1" height="1" src="/pixel">
        <div aria-label="Authors"><img src="/portrait.jpg" srcset="/portrait-small.jpg 48w, /portrait.jpg 96w"></div>
        <div><img src="/portrait-small.jpg" alt=""></div>
        <a href="/subscribe"><img src="/brand-logo.png">Subscribe</a><div class="comments"><img src="/profile.jpg"></div>
        <img src="/waiting.png" aria-label="image unavailable"><img src="/small.jpg"><figure>
        <img src="/placeholder" data-srcset="/small.jpg 150w, /cdn/w_960,q_80/chart.jpg 960w, /large.jpg 2000w">
        <noscript><img src="/fallback.jpg" alt="Figure 1"></noscript>
        </figure><noscript><img src="/only.jpg"></noscript>
        <img src="/plot.jpg">
        <picture><source type="image/webp" srcset="/plot.webp"><img src="/plot.jpg" alt="Plot"></picture>
        <img alt="Forecast" src="/chart?value=12"><img alt="Forecast" src="/chart?value=13">
        <a href="/detail.jpg"><img src="/thumb.jpg"></a><img src="/detail.jpg">
        <img src="/_next/image?url=%2Fphoto.jpg&amp;w=120&amp;q=75">
        <img src="/_next/image?url=%2Fphoto.jpg&amp;w=960&amp;q=75">
        <img src="/t-chart.png" data-full-url="/original.png"><img src="/m-chart.png" data-full-url="/original.png">
        <aside><img src="/recommendation"></aside></article></main>""",
    )
    simple_web_collector.collect_images = True
    item = simple_web_collector.news_item_from_article(page)
    candidates, fallbacks = item.select_images()
    assert fallbacks["https://news.example/cdn/w_960,q_80/chart.jpg"] == "https://news.example/fallback.jpg"
    assert candidates == {
        "https://news.example/cdn/w_960,q_80/chart.jpg": "Figure 1",
        "https://news.example/only.jpg": None,
        "https://news.example/plot.webp": "Plot",
        "https://news.example/chart?value=12": "Forecast",
        "https://news.example/chart?value=13": "Forecast",
        "https://news.example/detail.jpg": None,
        "https://news.example/_next/image?url=%2Fphoto.jpg&w=960&q=75": None,
        "https://news.example/original.png": None,
    }


def test_rss_thumbnail_and_article_photo_share_a_versioned_asset(rss_collector, requests_mock):
    cdn = "https://cdn.example.org/images"
    photo = "8923267/46-201279356.jpg?versionId=first"
    thumbnail = f"{cdn}/cfs_square_160/{photo}"
    full = f"{cdn}/cfs_landscape_932w_524h/{photo}"
    changed = full.replace("=first", "=second")
    source = {
        "id": "source",
        "parameters": {"FEED_URL": "https://cdn.example.org/feeds/news.xml", "COLLECT_IMAGES": True, "USE_FEED_CONTENT": True},
    }
    requests_mock.get(
        source["parameters"]["FEED_URL"],
        text=f"""
        <rss version="2.0"><channel><title>Feed</title><item><title>Charts</title><link>https://news.example/story</link>
        <enclosure url="{thumbnail}" type="image/jpeg" length="100"/>
        <description xml:base="../images/"><![CDATA[<p>Report</p><script>hidden</script><img src="/placeholder" data-src="{full.removeprefix(cdn + "/")}" alt="Chart">
        <img src="/placeholder" data-srcset="{changed} 932w" alt="Chart">]]></description>
        </item></channel></rss>""",
    )
    rss_collector.parse_source(source)
    (item,) = rss_collector.collect_news(rss_collector.get_feed(source), source)
    assert item.content.strip() == "Report"
    assert item.select_images()[0] == {full: "Chart", changed: "Chart"}


@pytest.mark.parametrize("browser", [False, True])
def test_article_and_image_share_cookies(simple_web_collector, monkeypatch, browser):
    from io import BytesIO
    from threading import Event, Thread

    from PIL import Image
    from werkzeug import Request, Response
    from werkzeug.serving import make_server
    from werkzeug.utils import redirect

    picture = BytesIO()
    Image.new("RGB", (32, 32)).save(picture, "PNG")
    image = picture.getvalue()
    gif_buffer = BytesIO()
    Image.new("RGB", (16, 16)).save(gif_buffer, "GIF")
    placeholder = gif_buffer.getvalue()
    release_slow_image = Event()
    slow_body_started = Event()
    slow_body_completed = Event()

    def slow_body():
        yield image[:16]
        slow_body_started.set()
        release_slow_image.wait(timeout=2)
        slow_body_completed.set()
        yield image[16:]

    requested = []

    @Request.application
    def article(request):
        requested.append(request.path)
        if request.path == "/article":
            if request.headers.get("X-Article-Only") != "article header":
                return Response(status=403)
            response = Response(
                '<nav><img src="/logo"></nav><article><p>Article body</p>'
                '<img sizes="300px" srcset="/chart 320w, /large 960w" src="/large">'
                '<picture><source type="image/gif" srcset="/screen"><img src="/fallback"></picture>'
                '<img src="/placeholder" data-src="/lazy-chart"></article>',
                mimetype="text/html",
            )
            response.set_cookie("article", "read")
            return response
        if request.cookies.get("article") != "read" or "X-Article-Only" in request.headers:
            return Response(status=403)
        if request.path in {"/chart", "/large", "/enclosure"}:
            if "image/avif" in request.headers.get("Accept", ""):
                return Response(placeholder, mimetype="image/gif")
            response = redirect("/image.png")
            response.cache_control.max_age = 60
            return response
        if request.path == "/slow.png":
            return Response(slow_body(), mimetype="image/png", headers={"Content-Length": str(len(image))})
        if request.path in {"/screen", "/placeholder"}:
            return Response(placeholder, mimetype="image/gif")
        if request.path in {"/image.png", "/logo", "/fallback", "/lazy-chart"}:
            response = Response(image, mimetype="image/png")
            response.cache_control.max_age = 60
            return response
        return Response(status=404)

    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    with make_server("127.0.0.1", 0, article, threaded=True) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            origin = f"http://127.0.0.1:{server.server_port}"
            source = {
                "id": "source",
                "parameters": {"WEB_URL": f"{origin}/article", "COLLECT_IMAGES": True, "BROWSER_MODE": browser, "XPATH": "//article"},
            }
            source["parameters"]["ADDITIONAL_HEADERS"] = {"X-Article-Only": "article header"}
            with simple_web_collector.open_source(source):
                (item,) = simple_web_collector.collect_news()
                chosen = "/chart" if browser else "/large"
                preferred = "/screen" if browser else "/fallback"
                assert list(item.select_images()[0]) == [f"{origin}{path}" for path in (chosen, preferred, "/lazy-chart")]
                if browser:
                    assert "/logo" in requested and requested.count("/chart") == 1 and "/large" not in requested
                else:
                    assert requested == ["/article"]
                assert simple_web_collector.fetch_image(f"{origin}{chosen}") == image
                assert requested.count(chosen) == requested.count("/image.png") == 1
                captures = simple_web_collector._capture_images(item.select_images(), 1024 * 1024)
                assert [capture["source_url"] for capture in captures] == [f"{origin}{path}" for path in (chosen, "/fallback", "/lazy-chart")]
                assert simple_web_collector.skipped_images == 0
                if browser:
                    # The next navigation renders the same rendition from Chromium's HTTP cache.
                    (item,) = simple_web_collector.collect_news()
                    assert simple_web_collector.fetch_image(next(iter(item.select_images()[0]))) == image
                    assert requested.count(chosen) == requested.count("/image.png") == 1
                assert simple_web_collector.fetch_image(f"{origin}/enclosure") == image
                slow_url = f"{origin}/slow.png"
                if browser:
                    monkeypatch.setattr("worker.collectors.playwright_manager.IMAGE_TIMEOUT_SECONDS", 0.1)
                else:
                    monkeypatch.setattr("worker.collectors.news_images.IMAGE_TIMEOUT_SECONDS", 0.1)
                assert simple_web_collector.fetch_image(slow_url) is None
                assert slow_body_started.is_set()
                assert not slow_body_completed.is_set()
        finally:
            release_slow_image.set()
            server.shutdown()
            thread.join()
