import datetime
import logging
from typing import cast
from urllib.parse import urljoin, urlparse

import feedparser
import niquests as requests
from bs4 import BeautifulSoup
from models.assess import NewsItem

from worker.collectors.base_web_collector import BaseWebCollector, HTTPNotModifiedError, LinkedArticleFetchError, parse_datetime
from worker.collectors.playwright_manager import PlaywrightManager
from worker.log import logger


class RSSCollectorError(Exception):
    """Custom exception for RSSCollector errors."""

    def __init__(self, message: str = "Error parsing RSS feed"):
        super().__init__(message)
        logger.info(message)


class EmptyRSSFeedError(RSSCollectorError):
    def __init__(self, feed_url: str):
        self.feed_url = feed_url
        super().__init__(f"RSS feed {feed_url} returned no news items")


class RSSArticleFetchError(LinkedArticleFetchError):
    reason = "rss_article_fetch_failed"


class RSSCollector(BaseWebCollector):
    def __init__(self):
        super().__init__()
        self.type: str = "RSS_COLLECTOR"
        self.name: str = "RSS Collector"
        self.description: str = "Collector for gathering data from RSS feeds"

        self.news_items: list[NewsItem] = []
        self.feed_url: str = ""
        self.feed_content: requests.Response
        self.language: str = ""
        self.use_feed_content: bool = False
        self.max_entries: int = 42
        self.skipped_entries: int | None = None

        logger_trafilatura: logging.Logger = logging.getLogger("trafilatura")
        logger_trafilatura.setLevel(logging.WARNING)

    def _determine_use_feed_content(self, params: dict) -> bool:
        return params.get("USE_FEED_CONTENT", False)

    def parse_source(self, source: dict):
        self.news_items = []
        self.skipped_entries = None
        super().parse_source(source)
        params = source.get("parameters", {})

        self.feed_url = source["parameters"].get("FEED_URL", "")
        if not self.feed_url:
            raise ValueError("No FEED_URL set in source")

        self.use_feed_content = self._determine_use_feed_content(params)
        self.max_entries = source.get("rss_collector_max_entries", 42)

    @property
    def entry_limit_warning(self) -> str | None:
        if self.skipped_entries:
            return (
                f"Only {self.max_entries} entries were considered, in the order provided by the feed (starting at the top). "
                f"{self.skipped_entries} additional entries were skipped."
            )
        return None

    @property
    def collection_warning(self) -> tuple[str, str] | None:
        entry_limit = self.entry_limit_warning
        if warning := super().collection_warning:
            reason, message = warning
            if self.digest_splitting:
                message = f"Some RSS digest entries or linked articles could not be collected ({self.failed_articles} skipped)."
            if entry_limit:
                message = f"{message} {entry_limit}"
            return reason if self.digest_splitting else RSSArticleFetchError.reason, message
        if entry_limit:
            return "rss_entry_limit", entry_limit
        return None

    def collect(self, source: dict, manual: bool = False):
        self.parse_source(source)
        return self.rss_collector(source, manual)

    @staticmethod
    def extract_icon_url(icon) -> str | None:
        def from_mapping(m) -> str | None:
            href = m.get("href") or m.get("url")
            if isinstance(href, str) and href.strip():
                return href.strip()
            if isinstance(href, list):
                for item in href:
                    if isinstance(item, str) and item.strip():
                        return item.strip()
            return None

        if isinstance(icon, (feedparser.FeedParserDict, dict)):
            return from_mapping(icon)

        if isinstance(icon, str):
            return icon.strip() or None

        if isinstance(icon, list):
            for item in icon:
                if isinstance(item, str) and item.strip():
                    return item.strip()
                if isinstance(item, (feedparser.FeedParserDict, dict)):
                    url = from_mapping(item)
                    if url:
                        return url
            return None

        return None

    def extract_content_from_feed(
        self,
        feed_entry: feedparser.FeedParserDict,
        source: dict,
    ) -> str:
        params = source.get("parameters", {})
        custom_location = params.get("CONTENT_LOCATION")

        locations: list[str] = []

        if isinstance(custom_location, str) and custom_location.strip():
            locations.append(custom_location.strip())

        locations += ["content", "content:encoded", "summary", "description"]

        for location in locations:
            if location not in feed_entry:
                continue

            value = feed_entry[location]

            if isinstance(value, list) and value:
                first = value[0]
                if isinstance(first, dict) and "value" in first and (content := str(first["value"]).strip()):
                    return content

            if isinstance(value, str) and (content := value.strip()):
                return content

        return ""

    def get_published_date(self, feed_entry: feedparser.FeedParserDict) -> datetime.datetime | None:
        for field in ("published", "pubDate", "created", "updated", "modified", "dc:date"):
            if not (published := str(feed_entry.get(field) or "").strip()):
                continue
            if parsed := parse_datetime(published):
                return parsed

        logger.info("Could not parse published date from feed")
        return None

    def link_transformer(self, link: str, transform_str: str = "") -> str:
        parsed_url = urlparse(link)
        segments = [parsed_url.netloc, *parsed_url.path.strip("/").split("/")]
        transformed_segments = [
            operation.replace("{}", segment) for segment, operation in zip(segments, transform_str.split("/"), strict=False)
        ]
        return f"{parsed_url.scheme}://{'/'.join(transformed_segments)}"

    def parse_feed_entry(
        self,
        feed_entry: feedparser.FeedParserDict,
        source,
        feed_updated: datetime.datetime | None = None,
    ) -> NewsItem:
        author: str = str(feed_entry.get("author", ""))
        title: str = str(feed_entry.get("title", ""))
        description: str = str(feed_entry.get("description", ""))
        link: str = str(feed_entry.get("link", ""))

        if link_transformer := source["parameters"].get("LINK_TRANSFORMER", None):
            link = self.link_transformer(link, link_transformer)

        published = self.get_published_date(feed_entry)
        content = ""

        if self.use_feed_content:
            content = self.extract_content_from_feed(feed_entry, source)

            if self.xpath and content and (extracted := self.xpath_extraction(content, self.xpath)):
                content = extracted
        elif link:
            web_content = self.extract_web_content(link, self.xpath)
            content = str(web_content.get("content"))
            author = author or str(web_content.get("author"))
            title = title or str(web_content.get("title"))
            published = published or web_content.get("published_date")

        else:
            logger.warning(f"No content could be extracted for RSS entry {feed_entry.get('id', link or title)}")

        validator_date = self.http_validators.get("last_modified") if self.http_validators else None
        published = published or feed_updated or (parse_datetime(validator_date) if validator_date else None)

        if content == description:
            description = ""

        return NewsItem(
            osint_source_id=str(source["id"]),
            author=author,
            title=title,
            source=self.feed_url,
            content=content,
            link=link,
            published=published,
            language=self.language,
        )

    def update_favicon_from_feed(self, feed: feedparser.FeedParserDict, source_id: str):
        logger.info(f"RSS-Feed {self.feed_url} initial gather, get meta info about source like image icon and language")
        response = getattr(self, "feed_content", None)
        feed_url = (response.url if response is not None else None) or self.feed_url
        icon_urls: list[str] = []
        for key in ("icon", "image", "logo"):
            if url := self.extract_icon_url(feed.get(key)):
                try:
                    icon_urls.append(urljoin(feed_url, url))
                except ValueError:
                    logger.warning("Ignoring invalid feed icon URL")
        homepage = feed.get("link")
        try:
            page_url = urljoin(feed_url, homepage if isinstance(homepage, str) and homepage.strip() else "/")
        except ValueError:
            page_url = urljoin(feed_url, "/")
        self.update_favicon(page_url, source_id, icon_urls=icon_urls)

    def parse_feed(
        self,
        feed_entries: list[feedparser.FeedParserDict],
        source: dict,
        feed_updated: datetime.datetime | None = None,
    ) -> list[NewsItem]:
        for feed_entry in feed_entries:
            try:
                self.news_items.append(self.parse_feed_entry(feed_entry, source, feed_updated))
            except (requests.exceptions.RequestException, HTTPNotModifiedError) as exc:
                self.failed_articles += 1
                logger.warning(f"Failed to fetch linked RSS article {feed_entry.get('link', '')}: {exc}")
        if self.failed_articles and not self.news_items:
            raise RSSArticleFetchError(self.failed_articles, self.entry_limit_warning)
        return self.news_items

    def gather_news_items(self, feed: feedparser.FeedParserDict, source: dict) -> list[NewsItem]:
        if self.browser_mode:
            self.playwright_manager = PlaywrightManager(self.proxies, self._request_headers(""))
        try:
            self.news_items = self.collect_news(feed, source)
        finally:
            if self.playwright_manager:
                self.playwright_manager.stop_playwright_if_needed()
        return self.news_items

    def collect_news(self, feed: feedparser.FeedParserDict, source: dict) -> list[NewsItem]:
        feed_metadata = cast(feedparser.FeedParserDict, feed["feed"])
        updated = str(feed_metadata.get("updated") or "").strip()
        feed_updated = parse_datetime(updated) if updated else None
        feed_entries = feed["entries"][: self.max_entries]
        self.skipped_entries = len(feed["entries"]) - len(feed_entries)

        if self.digest_splitting:
            return self.handle_digests(feed_entries, feed_updated)

        return self.parse_feed(feed_entries, source, feed_updated)

    def handle_digests(
        self,
        feed_entries: list[feedparser.FeedParserDict],
        feed_updated: datetime.datetime | None = None,
    ) -> list[NewsItem]:
        self.split_digest_urls = self.get_digest_url_list(feed_entries)
        logger.info(f"RSS-Feed {self.feed_url} returned {len(self.split_digest_urls)} available URLs")

        validator_date = self.http_validators.get("last_modified") if self.http_validators else None
        published_fallback = feed_updated or (parse_datetime(validator_date) if validator_date else None)
        return self.parse_digests(published_fallback, entry_limit_warning=self.entry_limit_warning, count_unusable=True)

    def get_digest_url_list(self, feed_entries: list[feedparser.FeedParserDict]) -> list[str]:
        urls = []
        for entry in feed_entries:
            summary = entry.get("summary")
            if isinstance(summary, str) and summary.strip():
                urls.extend(self.get_urls(self.feed_url, summary))
            else:
                self.failed_articles += 1
                logger.warning(f"Skipping RSS digest entry with missing or blank summary: {entry.get('id') or entry.get('title')}")
        return urls

    def get_feed(self) -> feedparser.FeedParserDict:
        """Send GET request to URL of RSS feed."""

        self.feed_content = self.send_get_request(self.feed_url)

        feed_content = self.feed_content.content
        feed = feedparser.parse(feed_content)
        if not feed.get("version"):
            logger.info(f"Could not parse RSS or Atom feed: {feed.get('bozo_exception')}")
            suggestion = ""
            if feed_content and "html" in self.feed_content.headers.get("content-type", "").lower():
                html = BeautifulSoup(feed_content, "html.parser")
                for link in html.find_all("link", rel="alternate"):
                    feed_type = link.get("type")
                    href = link.get("href")
                    if (
                        isinstance(feed_type, str)
                        and feed_type.strip().lower()
                        in {
                            "application/rss+xml",
                            "application/atom+xml",
                        }
                        and isinstance(href, str)
                        and href.strip()
                    ):
                        base_url = str(self.feed_content.url or self.feed_url)
                        suggestion = f". Suggested feed URL: {urljoin(base_url, href.strip())}"
                        break
            raise RSSCollectorError(f"No parseable RSS or Atom feed was detected at {self.feed_url}{suggestion}")
        return feed

    def preview_collector(self, source: dict):
        self.parse_source(source)
        self.configure_primary_http_resource(source, self.feed_url, manual=True)
        feed = self.get_feed()
        self.news_items = self.gather_news_items(feed, source)
        return self.preview(self.news_items, source)

    def rss_collector(self, source: dict, manual: bool = False):
        self.last_attempted = self.get_last_attempted(source)
        self.configure_primary_http_resource(source, self.feed_url, manual=manual)
        feed = self.get_feed()
        self.language = feed.feed.get("language", feed.feed.get("lang", ""))  # type: ignore

        if not self.last_attempted and not source.get("http_validators"):
            self.update_favicon_from_feed(feed.feed, source["id"])  # type: ignore

        logger.info(f"RSS-Feed {self.feed_url} returned feed with {len(feed['entries'])} entries")

        if not feed["entries"]:
            raise EmptyRSSFeedError(self.feed_url)
        self.news_items = self.gather_news_items(feed, source)

        return self.publish(self.news_items, source)
