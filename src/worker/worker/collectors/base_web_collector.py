import asyncio
import datetime
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from functools import cache
from typing import Any, Literal, cast
from urllib.parse import urldefrag, urljoin, urlparse

import dateutil.parser as dateparser
import lxml.html
import niquests as requests
from bs4 import BeautifulSoup, Tag
from models.assess import NewsItem
from niquests.cookies import RequestsCookieJar
from trafilatura import extract, extract_metadata

from worker.collectors.base_collector import BaseCollector, CollectedArticle, ImageSelection, LinkedArticleFetchError, NoChangeError
from worker.collectors.news_images import markup_images, read_http_image
from worker.collectors.playwright_manager import BrowserHTTPError, PlaywrightManager
from worker.config import Config
from worker.core_api import IconFile
from worker.http_client import http_request, http_session_scope
from worker.log import logger


def parse_datetime(value: str) -> datetime.datetime | None:
    try:
        parsed = dateparser.parse(value)
    except (TypeError, ValueError, OverflowError):
        logger.info("Could not parse datetime value")
        return None
    if isinstance(parsed, datetime.datetime):
        return NewsItem.normalize_datetime(parsed)
    return None


class HTTPNotModifiedError(NoChangeError):
    status_code = 304

    def __init__(self, url: str, primary_resource: bool):
        super().__init__("Source was not modified")
        self.url = url
        self.primary_resource = primary_resource


class CollectorRequestError(requests.exceptions.RequestException):
    public_message = (
        "The request to the source or proxy failed or timed out. "
        "Check DNS resolution and network access from the worker container, "
        "and verify the source's PROXY_SERVER setting if a proxy is required. See worker logs for technical details."
    )

    def __init__(self):
        super().__init__(self.public_message)


class CollectorRateLimitError(CollectorRequestError, requests.exceptions.HTTPError):
    status_code = 429
    public_message = "Got Response 429 Too Many Requests. Schedule collection less frequently."


class BaseWebCollector(BaseCollector):
    def __init__(self):
        super().__init__()
        self.type: str = "BASE_WEB_COLLECTOR"
        self.name: str = "Base Web Collector"
        self.description: str = "Base abstract type for all collectors that use web scraping"

        self.proxies: dict | None = None
        self.timeout: int = 60
        self.last_attempted: datetime.datetime | None = None
        self.headers: dict[str, str] = {"User-Agent": "TaranisAI/1.0"}
        self.osint_source_id: str

        self.digest_splitting_limit: int
        self.digest_splitting = False
        self.split_digest_urls: list = []
        self.failed_articles = 0

        self.source_cookies: RequestsCookieJar | None = None
        self.playwright_manager: PlaywrightManager | None = None
        self.collect_images = False
        self.article_base_url = ""
        self.browser_mode = False
        self.web_url: str = ""
        self.http_validators: dict[str, str | None] | None = None
        self.use_conditional_requests = False

    @contextmanager
    def open_source(self, source: dict):
        self.parse_source(source)
        with http_session_scope(), ExitStack() as stack:
            self.source_cookies = RequestsCookieJar() if self.collect_images else None
            if self.browser_mode:
                self.playwright_manager = PlaywrightManager(self.proxies, self._request_headers(""), self.collect_images)
                stack.callback(self.playwright_manager.stop_playwright_if_needed)
            try:
                yield
            finally:
                self.source_cookies = self.playwright_manager = None

    def fetch_image(self, url: str) -> bytes | None:
        if self.playwright_manager and self.playwright_manager.page:
            return self.playwright_manager.image_bytes(url)
        return read_http_image(self._source_get, url, user_agent=self.headers.get("User-Agent"))

    def _source_get(self, url: str, **kwargs) -> requests.Response:
        return http_request("GET", url, external=True, proxies=self.proxies, source_cookies=self.source_cookies, **kwargs)

    def configure_primary_http_resource(self, source: dict, url: str, manual: bool) -> None:
        self.http_validators = {"url": url, "etag": None, "last_modified": None}
        stored_validators = source.get("http_validators")
        if isinstance(stored_validators, dict) and stored_validators.get("url") == url:
            for key in ("etag", "last_modified"):
                value = stored_validators.get(key)
                if value is None or isinstance(value, str):
                    self.http_validators[key] = value
        self.use_conditional_requests = not manual

    def _request_headers(self, url: str, modified_since: datetime.datetime | None = None) -> dict:
        request_headers = self.headers.copy()
        if modified_since:
            request_headers["If-Modified-Since"] = modified_since.strftime("%a, %d %b %Y %H:%M:%S GMT")

        if self.http_validators is not None and self.use_conditional_requests and self.http_validators["url"] == url:
            if etag := self.http_validators.get("etag"):
                request_headers["If-None-Match"] = etag
            if last_modified := self.http_validators.get("last_modified"):
                request_headers["If-Modified-Since"] = last_modified
        return request_headers

    def send_get_request(self, url: str, modified_since: datetime.datetime | None = None) -> requests.Response:
        http_validators = self.http_validators
        primary_request = http_validators is not None and http_validators["url"] == url

        try:
            response = self._source_get(url, headers=self._request_headers(url, modified_since), timeout=self.timeout)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout, requests.exceptions.ChunkedEncodingError) as exc:
            logger.error(f"Collector HTTP request failed ({type(exc).__name__})")
            raise CollectorRequestError() from None
        if http_validators is not None and primary_request and response.status_code == 200:
            http_validators["etag"] = response.headers.get("ETag")
            http_validators["last_modified"] = response.headers.get("Last-Modified")
        if response.status_code == 200 and not response.content:
            logger.info("Collector HTTP request returned 200 with no content")
        if response.status_code == 304:
            raise HTTPNotModifiedError(url, primary_resource=primary_request)
        if response.status_code == 429:
            raise CollectorRateLimitError()
        response.raise_for_status()

        return response

    def parse_source(self, source: dict):
        self.failed_articles = 0
        self.digest_splitting = source["parameters"].get("DIGEST_SPLITTING", False)
        self.digest_splitting_limit = source["parameters"].get("DIGEST_SPLITTING_LIMIT", 30)
        self.xpath = source["parameters"].get("XPATH", "")
        self.set_proxies(source["parameters"].get("PROXY_SERVER", None))
        if additional_headers := source["parameters"].get("ADDITIONAL_HEADERS", None):
            self.update_headers(additional_headers)
        if user_agent := source["parameters"].get("USER_AGENT", None):
            self.headers.update({"User-Agent": user_agent})
        self.collect_images = source["parameters"].get("COLLECT_IMAGES", False)
        self.browser_mode = source["parameters"].get("BROWSER_MODE", False)

        self.osint_source_id = str(source["id"])

    @property
    def collection_warning(self) -> tuple[str, str] | None:
        if self.failed_articles:
            return LinkedArticleFetchError.reason, f"Some linked articles could not be fetched ({self.failed_articles} skipped)."
        return None

    def set_proxies(self, proxy_server: str | None):
        self.proxies = {"http": proxy_server, "https": proxy_server, "ftp": proxy_server} if proxy_server else None

    def update_headers(self, headers: dict[str, Any]):
        self.headers.update(headers)

    def get_last_modified(self, response: requests.Response) -> datetime.datetime | None:
        if last_modified := response.headers.get("Last-Modified", None):
            return parse_datetime(last_modified)
        return None

    def get_last_attempted(self, source: dict) -> datetime.datetime | None:
        if last_attempted := source.get("last_attempted"):
            return parse_datetime(last_attempted)
        return None

    async def _fetch_icon(self, icon_url: str, source_url: str | None = None) -> requests.Response:
        source_origin = urlparse(source_url or icon_url)[:2]

        def strip_source_headers(request: requests.PreparedRequest | requests.Response) -> None:
            if request.headers is not None and urlparse(request.url or "")[:2] != source_origin:
                for name in self.headers:
                    if name.lower() not in {"user-agent", "accept", "accept-language"}:
                        request.headers.pop(name, None)

        async with requests.AsyncSession(retries=0, disable_http3=Config.DISABLE_HTTP3) as session:
            session.max_redirects = 5
            return await session.get(
                icon_url, headers=self.headers, proxies=self.proxies, timeout=5, hooks={"pre_request": [strip_source_headers]}
            )

    def update_favicon(self, web_url: str, osint_source_id: str, icon_urls: list[str] | None = None):
        for icon_content in asyncio.run(self._discover_icons(web_url, icon_urls or [])):
            if self.core_api.update_osint_source_icon(osint_source_id, icon_content) is not None:
                return

    async def _discover_icons(self, web_url: str, icon_urls: list[str]) -> list[IconFile]:
        source_url = (self.http_validators or {}).get("url") or web_url
        attempted: set[str] = set()
        icons: dict[str, IconFile] = {}
        supplied_icons: list[str] = []
        page_icons: list[str] = []
        defaults: list[str] = []
        default_paths = ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png", "/favicon.ico")
        slots = asyncio.Semaphore(4)

        async def download_icon(icon_url: str) -> None:
            try:
                async with slots:
                    response = await self._fetch_icon(icon_url, source_url=source_url)
                if response.status_code != 200 or not response.content:
                    return
                content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if content_type == "image/svg+xml" or (
                    content_type and not content_type.startswith("image/") and content_type != "application/octet-stream"
                ):
                    return
                filename = urlparse(icon_url).path.rsplit("/", 1)[-1] or "favicon.ico"
                icons[icon_url] = {"file": (filename, response.content)}
            except (ValueError, requests.exceptions.RequestException):
                logger.exception("Could not gather source icon")

        def schedule_icons(urls: list[str]) -> list[str]:
            candidates = []
            for url in urls:
                try:
                    icon_url = urldefrag(url)[0]
                    candidates.append(icon_url)
                    if icon_url not in attempted:
                        attempted.add(icon_url)
                        tasks.create_task(download_icon(icon_url))
                except ValueError:
                    logger.warning("Ignoring invalid source icon URL")
            return candidates

        async def discover_page() -> None:
            apple_icons: list[str] = []
            other_icons: list[str] = []
            page_url = web_url
            try:
                async with slots:
                    response = await self._fetch_icon(web_url, source_url=source_url)
                if response.status_code == 200 and (content := response.content):
                    page_url = response.url or web_url
                    soup = BeautifulSoup(content, "html.parser")
                    base = soup.find("base", href=True)
                    base_url = urljoin(page_url, str(base.get("href"))) if isinstance(base, Tag) else page_url
                    for link in soup.find_all("link", href=True):
                        rels = {rel.lower() for rel in link.get_attribute_list("rel")}
                        try:
                            icon_url = urljoin(base_url, str(link.get("href")))
                        except ValueError:
                            continue
                        if rels & {"apple-touch-icon", "apple-touch-icon-precomposed"}:
                            apple_icons.append(icon_url)
                        elif "icon" in rels:
                            other_icons.append(icon_url)
            except (ValueError, requests.exceptions.RequestException):
                logger.exception("Could not discover source icons from web page")

            page_icons.extend(schedule_icons((apple_icons + other_icons)[:8] + [urljoin(page_url, path) for path in default_paths]))

        try:
            async with asyncio.timeout(5):
                async with asyncio.TaskGroup() as tasks:
                    supplied_icons.extend(schedule_icons(icon_urls[:3]))
                    tasks.create_task(discover_page())
                    defaults.extend(schedule_icons([urljoin(web_url, path) for path in default_paths]))
        except TimeoutError:
            logger.info("Source icon discovery reached its time budget")
        return [icons[url] for url in dict.fromkeys(supplied_icons + page_icons + defaults) if url in icons]

    def fetch_article_content(
        self, web_url: str, xpath: str = "", allow_missing_xpath: bool = False
    ) -> tuple[str, datetime.datetime | None] | tuple[Literal[""], None]:
        if self.browser_mode and self.playwright_manager:
            try:
                web_content, last_modified = self.playwright_manager.fetch_content_with_js(web_url, xpath, allow_missing_xpath)
            except BrowserHTTPError as exc:
                if exc.status_code == CollectorRateLimitError.status_code:
                    raise CollectorRateLimitError() from None
                raise
            self.article_base_url = self.playwright_manager.page.url if self.playwright_manager.page else web_url
            published_date = parse_datetime(last_modified) if last_modified else None
            return web_content, published_date

        modified_since = None if self.http_validators is not None else self.last_attempted
        response = self.send_get_request(web_url, modified_since)

        self.article_base_url = response.url or web_url
        if not response.text:
            return "", None

        published_date = self.get_last_modified(response)
        return response.text, published_date

    def xpath_extraction(self, html_content: str, xpath: str, get_content: bool = True) -> str | None:
        logger.info(f"Attempting extraction for xpath: {xpath}")
        document = lxml.html.fromstring(html_content)
        if not document.xpath(xpath):
            logger.error(f"No content found for XPath: {xpath}")
            return None
        first_element = document.xpath(xpath)[0]
        if get_content:
            return first_element.text_content()

        return cast(bytes, lxml.html.tostring(first_element)).decode()

    def clean_url(self, url: str) -> str:
        return url.split("?")[0].split("#")[0]

    def extract_meta(self, web_content: str, web_url: str) -> tuple[str, str]:
        metadata = extract_metadata(web_content, default_url=web_url)
        if metadata is None:
            return "", ""

        author = metadata.as_dict().get("author")
        title = metadata.as_dict().get("title")

        return author or "", title or ""

    def news_item_from_article(
        self,
        web_url: str,
        xpath: str = "",
        published_fallback: datetime.datetime | None = None,
    ) -> NewsItem:
        web_content = self.extract_web_content(web_url, xpath)
        return CollectedArticle(
            osint_source_id=self.osint_source_id,
            author=web_content["author"],
            title=web_content["title"],
            content=web_content["content"],
            link=web_url,
            source=self.web_url or web_url,
            published=web_content["published_date"] or published_fallback,
            language=web_content["language"],
            review=web_content["review"],
            select_images=web_content["select_images"],
        )

    def extract_web_content(
        self, web_url: str, xpath: str = "", enclosures: Callable[[], dict[str, str | None]] | None = None, allow_missing_xpath: bool = False
    ) -> dict[str, Any]:
        web_content, published_date = self.fetch_article_content(web_url, xpath, allow_missing_xpath)
        content = ""
        if xpath and web_content:
            content = self.xpath_extraction(web_content, xpath)
        elif web_content:
            content = extract(web_content, url=web_url)

        article_base = self.article_base_url or web_url

        @cache
        def article_images() -> ImageSelection:
            markup, displayed = web_content, None
            if self.playwright_manager and self.playwright_manager.page and self.playwright_manager.page.url == article_base:
                markup, displayed = self.playwright_manager.image_markup()
            return markup_images(markup, article_base, xpath, enclosures() if enclosures else None, displayed)

        select_images = article_images if self.collect_images and (web_content or enclosures) else None
        # Image-only pages need a candidate to qualify as articles in the first place.
        has_text = bool(content and content.strip())
        if not has_text and not (select_images and select_images()[0]):
            return {"author": "", "title": "", "content": "", "published_date": None, "language": "", "review": "", "select_images": None}

        author, title = self.extract_meta(web_content, web_url) if web_content else ("", "")
        return {
            "author": author,
            "title": title or (web_url if not has_text and select_images else ""),
            "select_images": select_images,
            "content": content,
            "published_date": published_date,
            "language": "",
            "review": "",
        }

    def get_urls(self, collector_url: str, html_content: str) -> list:
        soup = BeautifulSoup(html_content, "html.parser")
        urls = [a["href"] for a in soup.find_all("a", href=True) if isinstance(a, Tag) and a.has_attr("href")]
        return [urljoin(collector_url, url) for url in urls if isinstance(url, str)]

    def parse_digests(
        self,
        published_fallback: datetime.datetime | None = None,
        *,
        entry_limit_warning: str | None = None,
        count_unusable: bool = False,
    ) -> Iterator[NewsItem]:
        has_articles = False
        max_elements = min(len(self.split_digest_urls), self.digest_splitting_limit)
        for split_digest_url in self.split_digest_urls[:max_elements]:
            try:
                item = self.news_item_from_article(split_digest_url, published_fallback=published_fallback)
            except (requests.exceptions.RequestException, HTTPNotModifiedError) as e:
                self.failed_articles += 1
                logger.warning(f"Failed to fetch linked digest article ({type(e).__name__})")
            except ValueError as e:
                if count_unusable:
                    self.failed_articles += 1
                logger.warning(f"Failed to parse digest ({type(e).__name__})")
            except Exception as e:
                logger.error(f"Failed digest splitting ({type(e).__name__})")
                raise
            else:
                has_articles = True
                yield item

        if self.failed_articles and not has_articles:
            if count_unusable:
                raise LinkedArticleFetchError(self.failed_articles, entry_limit_warning, message="No usable articles remained in the digest")
            raise LinkedArticleFetchError(self.failed_articles, entry_limit_warning)
