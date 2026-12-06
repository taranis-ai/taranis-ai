"""Fetch article-controlled image URLs without forwarding source credentials."""

from collections.abc import Iterable
from time import monotonic
from urllib.parse import urldefrag, urljoin, urlsplit

from bs4 import BeautifulSoup
from models.news_image import MAX_IMAGE_BYTES, MAX_IMAGE_CANDIDATES, normalize_alt_text
from pydantic import HttpUrl
from urllib3.exceptions import HTTPError as RequestsStreamError
from urllib3_future.exceptions import HTTPError as NiquestsStreamError


IMAGE_TIMEOUT_SECONDS = 15


def document_base_url(markup: str, page_url: str) -> str:
    base = BeautifulSoup(markup, "lxml").select_one("base[href]")
    try:
        return urljoin(page_url, str(base["href"])) if base else page_url
    except ValueError:
        return page_url


def markup_images(markup: str, *, article_only: bool = False) -> list[tuple[str, str | None]]:
    soup = BeautifulSoup(markup, "lxml")
    if article_only:
        for element in soup.select("nav, aside, footer, body > header"):
            element.decompose()
    root = (soup.select_one("article") or soup.select_one("main") or soup) if article_only else soup
    nodes = root.find_all(["img", "graphic"], src=lambda value: bool(value and value.strip()), limit=MAX_IMAGE_CANDIDATES)
    return [(str(node["src"]), str(node.get("alt") or "")) for node in nodes]


def resolve_candidates(base: str, candidates: Iterable[tuple[str, str | None]]) -> dict[str, str | None]:
    result: dict[str, str | None] = {}
    for value, alt_text in candidates:
        if not (value := value.strip()):
            continue
        try:
            parsed = HttpUrl(urldefrag(urljoin(base, value)).url)
            if parsed.username is not None or parsed.password is not None:
                continue
            url = str(parsed)
        except ValueError:
            continue
        if url in result or len(result) < MAX_IMAGE_CANDIDATES:
            result[url] = result.get(url) or normalize_alt_text(alt_text)
    return result


def _close_redirect(response, **kwargs):
    if response.is_redirect:
        with response:
            # Release empty responses to the connection pool. Close other redirects without buffering their bodies.
            if response.headers.get("Content-Length") == "0" and "Transfer-Encoding" not in response.headers:
                response.raw.read(1, decode_content=False)
        destination = urlsplit(urljoin(response.url, response.headers["Location"]))
        if destination.scheme not in {"http", "https"} or destination.username is not None:
            raise ValueError("Invalid image URL")


def read_http_image(get, url: str, *, user_agent: str | None = None) -> bytes | None:
    headers = {"Accept-Encoding": "identity"}
    if user_agent:
        headers["User-Agent"] = user_agent
    deadline = monotonic() + IMAGE_TIMEOUT_SECONDS
    try:
        with get(url, headers=headers, stream=True, timeout=5, hooks={"response": _close_redirect}) as response:
            if response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
                return None
            data = bytearray()
            while monotonic() < deadline:
                # Read available body data without waiting to fill the buffer.
                chunk = response.raw.read1(64 * 1024, decode_content=False)
                if monotonic() >= deadline:
                    return None
                if not chunk:
                    return bytes(data)
                if len(data) + len(chunk) > MAX_IMAGE_BYTES:
                    return None
                data.extend(chunk)
    except (RequestsStreamError, NiquestsStreamError):
        pass
    return None
