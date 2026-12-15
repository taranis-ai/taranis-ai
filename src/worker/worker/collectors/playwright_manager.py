from urllib.parse import urlparse

from models.news_image import MAX_IMAGE_BYTES
from niquests.exceptions import HTTPError, RequestException, Timeout
from playwright.sync_api import (
    Browser,
    BrowserContext,
    CDPSession,
    Error,
    Page,
    Playwright,
    ProxySettings,
    Request,
    TimeoutError,
    sync_playwright,
)

from worker.collectors.news_images import IMAGE_TIMEOUT_SECONDS
from worker.log import logger


class BrowserHTTPError(HTTPError):
    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"Browser navigation returned HTTP {status_code}")


class PlaywrightManager:
    def __init__(self, proxies: dict | None = None, headers: dict | None = None, collect_images: bool = False) -> None:
        self.proxies = proxies
        self.headers = headers if headers and None not in headers.values() else {}
        self.playwright: Playwright | None = None
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.collect_images = collect_images
        self._loaded_images: dict[str, Request] = {}
        self._cdp: CDPSession | None = None
        self._article_headers = {k.lower(): v for k, v in self.headers.items() if k.lower() != "user-agent"}

    def _ensure_started(self) -> None:
        if self.page and not self.page.is_closed():
            return

        if self.context is None:
            self.playwright = sync_playwright().start()
            self.browser = self.playwright.chromium.launch(proxy=self.parse_proxies(self.proxies))
            self.context = self.browser.new_context(user_agent=self.headers.get("User-Agent"))
        self.page = self.context.new_page()
        if self.collect_images:
            self._cdp = self.context.new_cdp_session(self.page)
            # Negotiate a storable rendition from image servers that also offer AVIF.
            self._cdp.send("Emulation.setDisabledImageTypes", {"imageTypes": ["avif"]})
            self.page.on("requestfinished", self._remember_image)
            if self._article_headers:
                self._cdp.on("Fetch.requestPaused", self._apply_article_headers)

    def _apply_article_headers(self, event: dict) -> None:
        # Chromium checks the origin pattern again on each redirect hop.
        assert self._cdp is not None
        params = {"requestId": event["requestId"]}
        if event["resourceType"] != "Image":
            headers = {k.lower(): v for k, v in event["request"]["headers"].items()}
            headers.update(self._article_headers)
            params["headers"] = [{"name": k, "value": v} for k, v in headers.items()]
        self._cdp.send("Fetch.continueRequest", params)

    def _remember_image(self, request: Request) -> None:
        if request.resource_type != "image" or self.page is None or request.frame != self.page.main_frame:
            return
        response = request.existing_response
        if response is None or 300 <= response.status < 400:
            return
        original = request
        while original.redirected_from:
            original = original.redirected_from
        self._loaded_images[original.url] = request

    def parse_proxies(self, proxies: dict | None = None) -> ProxySettings | None:
        http_proxy = proxies.get("http") if proxies else None
        if not http_proxy:
            return None
        parsed_url = urlparse(http_proxy)
        username = parsed_url.username or ""
        password = parsed_url.password or ""
        return {"server": parsed_url.geturl(), "username": username, "password": password}

    def stop_playwright_if_needed(self) -> None:
        if self.context:
            self.context.close()
            logger.debug("Playwright context closed")
        else:
            logger.debug("No Playwright context to close")

        if self.browser:
            self.browser.close()
            logger.debug("Playwright browser closed")
        else:
            logger.debug("No Playwright browser to close")

        if self.playwright:
            self.playwright.stop()
            logger.debug("Playwright context stopped")
        else:
            logger.debug("No Playwright to stop")

    def image_bytes(self, url: str) -> bytes | None:
        page = self.page
        assert page is not None and self._cdp is not None

        try:
            request = self._loaded_images.get(url)
            if request is None:
                # Lazy images and feed enclosures may never have loaded in this page.
                with page.expect_event(
                    "requestfinished", predicate=lambda req: self._loaded_images.get(url) is req, timeout=IMAGE_TIMEOUT_SECONDS * 1000
                ) as loaded:
                    page.evaluate("url => { new Image().src = url }", url)
                request = loaded.value
            response = request.existing_response
            if response is None or response.status != 200 or response.headers.get("content-encoding", "identity") != "identity":
                return None
            size = request.sizes()["responseBodySize"]
            if size <= 0:
                # Cache hits have no network transfer. Chromium records the body size in the frame's resources.
                resources = self._cdp.send("Page.getResourceTree")["frameTree"]["resources"]
                size = max((r.get("contentSize", 0) for r in resources if r["url"] == url and r["type"] == "Image"), default=0)
            if 0 < size <= MAX_IMAGE_BYTES:
                body = response.body()
                return body if 0 < len(body) <= MAX_IMAGE_BYTES else None
        except Error:
            pass
        return None

    def fetch_content_with_js(self, url: str, xpath: str = "", allow_missing_xpath: bool = False) -> tuple[str, str | None]:
        self._ensure_started()
        page = self.page
        if page is None:
            raise RuntimeError("Playwright page is not started")
        last_modified = None
        try:
            self._loaded_images.clear()
            if self._cdp and self._article_headers:
                # Never send source headers to an image host chosen by the article.
                origin = urlparse(url)
                self._cdp.send("Fetch.enable", {"patterns": [{"urlPattern": f"{origin.scheme}://{origin.netloc}/*"}]})
            elif not self.collect_images:
                page.context.set_extra_http_headers(self.headers)
            response = page.goto(url, wait_until="domcontentloaded")
            if response:
                if response.status == 304 or response.status >= 400:
                    page.close()
                    raise BrowserHTTPError(response.status)
                last_modified = response.header_value("Last-Modified")

            if xpath:
                try:
                    page.locator(f"xpath={xpath}").first.wait_for(state="attached")
                except TimeoutError:
                    if not allow_missing_xpath:
                        raise
                    return page.content() or "", last_modified
            try:
                page.wait_for_load_state("networkidle")
            except TimeoutError:
                logger.debug("Browser did not reach network idle before content extraction")
            return page.content() or "", last_modified
        except TimeoutError:
            page.close()
            logger.error("Browser fetch timed out. Check the source and configured XPath.")
            raise Timeout("The browser request timed out. See worker logs for details.") from None
        except Error as exc:
            page.close()
            logger.error(f"Browser fetch failed ({type(exc).__name__})")
            raise RequestException("The browser could not load the page. See worker logs for details.") from None

    def image_markup(self) -> tuple[str, list[str | None]]:
        assert self.page is not None
        # Match currentSrc to the exact DOM snapshot used for image selection.
        return self.page.evaluate("""() => [
            document.documentElement.outerHTML,
            Array.from(document.images, img =>
                img.naturalWidth > 1 && img.naturalHeight > 1 && /^https?:/.test(img.currentSrc) ? img.currentSrc : null)
        ]""")
