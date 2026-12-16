import datetime
import logging
from collections.abc import Iterable
from functools import cache, partial
from typing import Literal, cast
from urllib.parse import urljoin, urlparse

import feedparser
import niquests as requests
from bs4 import BeautifulSoup
from models.assess import NEWS_ITEM_MISSING_TEXT, NewsItem
from pydantic import ValidationError

from worker.collectors.base_collector import (
    DIGEST_ARTICLE_FETCH_FAILED,
    RSS_ARTICLE_FETCH_FAILED,
    CollectedArticle,
    ImageSelection,
    LinkedArticleFetchError,
)
from worker.collectors.base_web_collector import (
    BaseWebCollector,
    CollectorRateLimitError,
    HTTPNotModifiedError,
    parse_datetime,
)
from worker.collectors.news_images import markup_images, resolve_candidates
from worker.collectors.playwright_manager import BrowserHTTPError
from worker.log import logger


RSS_INVALID_FEED_MESSAGE = "No parseable RSS or Atom feed was detected"
RSS_ALTERNATE_FEED_MESSAGE = ". An alternate feed was detected."


class RSSCollectorError(Exception):
    """Custom exception for RSSCollector errors."""

    def __init__(self, message: str = "Error parsing RSS feed"):
        self.public_message = message
        super().__init__(message)


class EmptyRSSFeedError(RSSCollectorError):
    public_message = "RSS feed is valid but currently contains no entries"

    def __init__(self):
        super().__init__(self.public_message)


class RSSCollector(BaseWebCollector):
    def __init__(self):
        super().__init__()
        self.type: str = "RSS_COLLECTOR"
        self.name: str = "RSS Collector"
        self.description: str = "Collector for gathering data from RSS feeds"

        self.feed_url: str = ""
        self.feed_content: requests.Response
        self.language: str = ""
        self.use_feed_content: bool = False
        self.max_entries: int = 42
        self.skipped_entries: int | None = None
        self.considered_entries = 0
        self.empty_entries = 0

        logger_trafilatura: logging.Logger = logging.getLogger("trafilatura")
        logger_trafilatura.setLevel(logging.WARNING)

    def _determine_use_feed_content(self, params: dict) -> bool:
        return params.get("USE_FEED_CONTENT", False)

    def parse_source(self, source: dict):
        self.skipped_entries = None
        self.empty_entries = 0
        super().parse_source(source)
        params = source.get("parameters", {})

        self.feed_url = source["parameters"].get("FEED_URL", "")
        if not self.feed_url:
            raise ValueError("No FEED_URL set in source")

        self.use_feed_content = self._determine_use_feed_content(params)
        self.max_entries = source.get("rss_collector_max_entries", 42)

    @property
    def final_feed_url(self) -> str:
        response = getattr(self, "feed_content", None)
        return (response.url if response is not None else None) or self.feed_url

    @property
    def entry_limit_warning(self) -> str | None:
        if self.skipped_entries:
            return (
                f"Only {self.max_entries} entries were considered, in the order provided by the feed (starting at the top). "
                f"{self.skipped_entries} additional entries were skipped."
            )
        return None

    @property
    def empty_entries_warning(self) -> str | None:
        if self.empty_entries:
            entry_label = "entry" if self.empty_entries == 1 else "entries"
            return f"Skipped {self.empty_entries} RSS {entry_label} with no title or body."
        return None

    @property
    def collection_outcome(self) -> tuple[Literal["WARNING", "FAILURE"], str, str] | None:
        entry_limit = self.entry_limit_warning
        empty_warning = self.empty_entries_warning
        status: Literal["WARNING", "FAILURE"] = "WARNING"
        summary = None
        if self.failed_articles:
            if self.digest_splitting:
                reason = DIGEST_ARTICLE_FETCH_FAILED
                summary = f"Some RSS digest entries or linked articles could not be collected ({self.failed_articles} skipped)."
            else:
                reason = RSS_ARTICLE_FETCH_FAILED
                summary = f"Some linked articles could not be fetched ({self.failed_articles} skipped)."
        elif empty_warning:
            reason = "rss_empty_entries"
            if self.empty_entries == self.considered_entries:
                status = "FAILURE"
                summary = "No usable RSS entries were found."
        elif entry_limit:
            reason = "rss_entry_limit"
        else:
            return None
        return status, reason, " ".join(filter(None, (summary, empty_warning, entry_limit)))

    def collect(self, source: dict, manual: bool = False):
        with self.open_source(source):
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
    ) -> tuple[str, str]:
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

            if isinstance(value, list) and value and isinstance(value[0], dict):
                detail = value[0]
                value = detail.get("value")
            else:
                detail = feed_entry.get(f"{location}_detail")

            if isinstance(value, str) and (content := value.strip()):
                base = detail.get("base") if isinstance(detail, dict) else None
                return content, base if isinstance(base, str) else ""

        return "", ""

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

        image_base = self.final_feed_url if self.collect_images else self.feed_url
        try:
            image_base = urljoin(image_base, link)
        except ValueError:
            pass  # Relative images can still resolve against the feed itself.

        def enclosures() -> dict[str, str | None]:
            candidates = []
            for media in [*(feed_entry.get("enclosures") or []), *(feed_entry.get("media_content") or [])]:
                media_url = media.get("href") or media.get("url")
                if media_url and (media.get("medium") == "image" or str(media.get("type", "")).startswith("image/")):
                    candidates.append((str(media_url), media.get("alt")))
            return resolve_candidates(image_base, candidates, limit=len(candidates))

        @cache
        def feed_images() -> ImageSelection:
            raw_markup = feed_entry.get("_image_markup")
            markup, base = raw_markup() if callable(raw_markup) else ("", "")
            if not markup:
                markup, base = self.extract_content_from_feed(feed_entry, source)
            try:
                base = urljoin(self.final_feed_url, base) if base else image_base
            except ValueError:
                base = image_base
            return markup_images(markup, base, self.xpath, enclosures())

        select_images = None
        if self.use_feed_content:
            content, _ = self.extract_content_from_feed(feed_entry, source)
            select_images = feed_images if self.collect_images else None

            if self.xpath and content and (extracted := self.xpath_extraction(content, self.xpath)):
                content = extracted
        elif link:
            web_content = self.extract_web_content(link, self.xpath, enclosures)
            select_images = web_content["select_images"]
            content = str(web_content.get("content") or "")
            author = author or str(web_content.get("author"))
            title = title if title.strip() else str(web_content.get("title"))
            published = published or web_content.get("published_date")

        else:
            logger.warning("No content could be extracted for the RSS entry")
            select_images = feed_images if self.collect_images else None

        validator_date = self.http_validators.get("last_modified") if self.http_validators else None
        published = published or feed_updated or (parse_datetime(validator_date) if validator_date else None)

        if content == description:
            description = ""

        if (
            select_images
            and not any(BeautifulSoup(value, "lxml").get_text(strip=True) for value in (title, content) if value)
            and (image_candidates := select_images()[0])
        ):
            title = link or next(iter(image_candidates))

        return CollectedArticle(
            osint_source_id=str(source["id"]),
            author=author,
            title=title,
            source=self.feed_url,
            select_images=select_images,
            content=content,
            link=link,
            published=published,
            language=self.language,
        )

    def update_favicon_from_feed(self, feed: feedparser.FeedParserDict, source_id: str):
        logger.info(f"Gathering feed metadata for source {source_id}")
        feed_url = self.final_feed_url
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

    def collect_news(self, feed: feedparser.FeedParserDict, source: dict) -> Iterable[NewsItem]:
        feed_metadata = cast(feedparser.FeedParserDict, feed["feed"])
        updated = str(feed_metadata.get("updated") or "").strip()
        feed_updated = parse_datetime(updated) if updated else None
        feed_entries = feed["entries"][: self.max_entries]
        self.considered_entries = len(feed_entries)
        self.skipped_entries = len(feed["entries"]) - self.considered_entries

        if self.digest_splitting:
            yield from self.handle_digests(feed_entries, feed_updated)
            return

        for index, entry in enumerate(feed_entries, start=1):
            try:
                item = self.parse_feed_entry(entry, source, feed_updated)
            except (requests.exceptions.RequestException, HTTPNotModifiedError) as exc:
                self.failed_articles += 1
                status_code = None
                if isinstance(exc, (BrowserHTTPError, CollectorRateLimitError, HTTPNotModifiedError)):
                    status_code = exc.status_code
                elif exc.response is not None:
                    status_code = exc.response.status_code
                status = f", HTTP {status_code}" if status_code is not None else ""
                logger.debug(f"Failed to fetch linked RSS article for entry {index} ({type(exc).__name__}{status})")
                continue
            except ValidationError as exc:
                if exc.error_count() != 1 or exc.errors(include_input=False)[0]["type"] != NEWS_ITEM_MISSING_TEXT:
                    raise
                self.empty_entries += 1
                logger.warning(f"Skipping RSS entry {index} with no title or body")
                continue
            yield item
        if self.failed_articles and self.failed_articles + self.empty_entries == self.considered_entries:
            skipped_details = " ".join(filter(None, (self.empty_entries_warning, self.entry_limit_warning)))
            raise LinkedArticleFetchError(RSS_ARTICLE_FETCH_FAILED, self.failed_articles, skipped_details)

    def handle_digests(
        self,
        feed_entries: list[feedparser.FeedParserDict],
        feed_updated: datetime.datetime | None = None,
    ) -> Iterable[NewsItem]:
        self.split_digest_urls = self.get_digest_url_list(feed_entries)
        logger.info(f"RSS feed returned {len(self.split_digest_urls)} digest URLs")
        if not self.split_digest_urls and not self.failed_articles:
            return []

        validator_date = self.http_validators.get("last_modified") if self.http_validators else None
        published_fallback = feed_updated or (parse_datetime(validator_date) if validator_date else None)
        return self.parse_digests(published_fallback, entry_limit_warning=self.entry_limit_warning)

    def get_digest_url_list(self, feed_entries: list[feedparser.FeedParserDict]) -> list[str]:
        urls = []
        for index, entry in enumerate(feed_entries, start=1):
            summary = entry.get("summary")
            summary = summary if isinstance(summary, str) else ""
            entry_urls = self.get_urls(self.feed_url, summary) if summary else []
            if not entry_urls and not BeautifulSoup(summary, "html.parser").get_text(strip=True):
                self.failed_articles += 1
                logger.debug(f"Skipping RSS digest entry {index} with a missing or blank summary")
            urls.extend(entry_urls)
        return urls

    def get_feed(self, source: dict) -> feedparser.FeedParserDict:
        """Send GET request to URL of RSS feed."""

        self.feed_content = self.send_get_request(self.feed_url)

        feed_content = self.feed_content.content
        feed = feedparser.parse(feed_content)
        if not feed.get("version"):
            logger.info("Could not parse RSS or Atom feed")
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
                        suggestion = RSS_ALTERNATE_FEED_MESSAGE
                        break
            raise RSSCollectorError(f"{RSS_INVALID_FEED_MESSAGE}{suggestion}")
        if self.collect_images and self.use_feed_content and not self.digest_splitting:
            # Feedparser strips responsive and lazy attributes. Only the image selector sees raw markup.
            @cache
            def raw_entries():
                return feedparser.parse(feed_content, sanitize_html=False).entries[: self.max_entries]

            def raw_markup(index: int):
                entries = raw_entries()
                return self.extract_content_from_feed(entries[index], source) if index < len(entries) else ("", "")

            for index, entry in enumerate(feed.entries[: self.max_entries]):
                entry["_image_markup"] = partial(raw_markup, index)
        return feed

    def preview_collector(self, source: dict):
        with self.open_source(source):
            self.configure_primary_http_resource(source, self.feed_url, manual=True)
            return self.preview(self.collect_news(self.get_feed(source), source), source)

    def rss_collector(self, source: dict, manual: bool = False):
        self.last_attempted = self.get_last_attempted(source)
        self.configure_primary_http_resource(source, self.feed_url, manual=manual)
        feed = self.get_feed(source)
        self.language = feed.feed.get("language", feed.feed.get("lang", ""))

        if not self.last_attempted and not source.get("http_validators"):
            self.update_favicon_from_feed(feed.feed, source["id"])

        logger.info(f"RSS feed returned {len(feed['entries'])} entries")

        if not feed["entries"]:
            raise EmptyRSSFeedError()
        return self.publish(self.collect_news(feed, source), source)
