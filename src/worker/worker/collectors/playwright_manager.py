from urllib.parse import urlparse

from models.news_image import MAX_IMAGE_BYTES
from playwright.sync_api import Browser, BrowserContext, Error, Page, Playwright, Request, Route, TimeoutError, sync_playwright

from worker.collectors.news_images import IMAGE_TIMEOUT_SECONDS
from worker.log import logger


class PlaywrightManager:
    def __init__(self, proxies: dict | None = None, headers: dict | None = None, select_images: bool = False) -> None:
        self.proxies = proxies
        self.headers = headers if headers and None not in headers.values() else {}
        self.playwright: Playwright | None = None
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.select_images = select_images
        self.selected_image: str | None = None

    def _ensure_started(self) -> None:
        if self.playwright and self.browser and self.context and self.page:
            return

        self.playwright = sync_playwright().start()
        self.browser = self.playwright.chromium.launch(proxy=self.parse_proxies(self.proxies))  # type: ignore
        self.context = self.browser.new_context(
            user_agent=self.headers.get("User-Agent"), service_workers="block" if self.select_images else "allow"
        )
        if self.select_images:
            self.context.route("**/*", self._route_article_request)
        self.page = self.context.new_page()

    def _route_article_request(self, route: Route) -> None:
        if route.request.resource_type == "image" and route.request.url != self.selected_image:
            route.abort()
        else:
            route.continue_()

    def parse_proxies(self, proxies: dict | None = None) -> dict | None:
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
        assert page is not None

        def matches(request: Request) -> bool:
            if request.resource_type != "image" or request.redirected_to or request.failure:
                return False
            original = request
            while original.redirected_from:
                original = original.redirected_from
            if original.url != url:
                return False
            response = request.existing_response
            return response is None or not 300 <= response.status < 400

        try:
            self.selected_image = url
            page.context.set_extra_http_headers({})
            with page.expect_event("requestfinished", predicate=matches, timeout=IMAGE_TIMEOUT_SECONDS * 1000) as loaded:
                page.evaluate("url => { new Image().src = url }", url)
            request = loaded.value
            response = request.response()
            if (
                response
                and response.status == 200
                # Playwright sizes the encoded transfer, and response.body() buffers the decoded bytes.
                and response.headers.get("content-encoding", "identity") == "identity"
                and 0 < request.sizes()["responseBodySize"] <= MAX_IMAGE_BYTES
            ):
                return response.body()
        except Error:
            pass
        finally:
            self.selected_image = None
        return None

    def fetch_content_with_js(self, url: str, xpath: str = "") -> tuple[str, str | None]:
        self._ensure_started()
        page = self.page
        if page is None:
            raise RuntimeError("Playwright page is not started")
        last_modified = None
        try:
            page.context.set_extra_http_headers(self.headers)
            response = page.goto(url)
            if response:
                last_modified = response.header_value("Last-Modified")

            if xpath:
                locator = page.locator(f"xpath={xpath}")
                locator.wait_for(state="visible")
                return page.content() or "", last_modified

            page.wait_for_load_state("networkidle")
        except TimeoutError:
            logger.error("Browser fetch timed out. Check the source and configured XPath.")
        except Error as exc:
            logger.error(f"Browser fetch failed ({type(exc).__name__})")
        return page.content() or "", last_modified
