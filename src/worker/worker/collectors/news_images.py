"""Fetch article-controlled image URLs without forwarding source credentials."""

import asyncio
import ipaddress
import socket
from collections.abc import Iterable
from urllib.parse import urldefrag, urlencode, urljoin, urlsplit

import niquests
from aiodns import DNSResolver
from aiodns.error import DNSError
from bs4 import BeautifulSoup
from models.news_image import MAX_IMAGE_BYTES, MAX_IMAGE_CANDIDATES, normalize_alt_text
from niquests.utils import get_environ_proxies, select_proxy
from pydantic import HttpUrl


IMAGE_TIMEOUT_SECONDS = 15


class ImageProxyRequired(ValueError):
    """The configured proxy prevents direct validation of this image destination."""


def document_base_url(markup: str, page_url: str) -> str:
    base = BeautifulSoup(markup, "lxml").select_one("base[href]")
    if base is not None:
        try:
            return urljoin(page_url, str(base["href"]))
        except ValueError:
            pass
    return page_url


def markup_images(markup: str, *, article_only: bool = False) -> list[tuple[str, str | None]]:
    soup = BeautifulSoup(markup, "lxml")
    if article_only:
        for element in soup.select("nav, aside, footer, body > header"):
            element.decompose()
    root = (soup.select_one("article") or soup.select_one("main") or soup) if article_only else soup
    return [(str(node["src"]), str(node.get("alt") or "")) for node in root.select("img[src], graphic[src]", limit=MAX_IMAGE_CANDIDATES)]


def resolve_candidates(base: str, candidates: Iterable[tuple[str, str | None]]) -> dict[str, str | None]:
    result: dict[str, str | None] = {}
    for value, alt_text in candidates:
        try:
            url = urldefrag(urljoin(base, value.strip())).url
            if urlsplit(url).scheme not in {"http", "https"}:
                continue
            # Compare the same URL representation that Core stores for a capture.
            url = str(HttpUrl(url))
        except ValueError:
            continue
        if url in result or len(result) < MAX_IMAGE_CANDIDATES:
            result[url] = result.get(url) or normalize_alt_text(alt_text)
    return result


async def download_image(url: str, proxy_server: str | None = None) -> bytes:
    async with asyncio.timeout(IMAGE_TIMEOUT_SECONDS):
        for _ in range(4):
            # Use the transport's canonical URL for both validation and the request.
            prepared = niquests.Request("GET", url, headers={"Accept-Encoding": "identity"}).prepare()
            url = prepared.url or ""
            parsed = urlsplit(url)
            host = parsed.hostname
            if parsed.scheme not in {"http", "https"} or not host or parsed.username is not None or parsed.password is not None:
                raise ValueError("Invalid image URL")
            if proxy_server or select_proxy(url, get_environ_proxies(url)):
                # A remote proxy resolves the target independently of our validated addresses.
                raise ImageProxyRequired("Image requests require direct public egress")
            # Closing the resolver cancels pending DNS queries when the image deadline expires.
            async with DNSResolver() as dns:
                try:
                    addresses = await dns.getaddrinfo(host, port=parsed.port, type=socket.SOCK_STREAM)
                except DNSError:
                    raise ValueError("Image destination could not be resolved") from None
            ips = [ipaddress.ip_address(node.addr[0].decode("ascii")) for node in addresses.nodes]
            if not ips or any(not ip.is_global or ip.is_multicast for ip in ips):
                raise ValueError("Image destination is not public")

            # Pin the validated address while keeping the original hostname for TLS and Host.
            resolver = "in-memory://default?" + urlencode({"hosts": f"{host}:{ips[0]}"})
            async with niquests.AsyncSession(resolver=resolver, retries=0, disable_http3=True) as session:
                # Send one hop directly: Session.get otherwise consumes redirect bodies to prepare Response.next.
                response = await session.get_adapter(url).send(prepared, timeout=5, stream=True)
                async with response:
                    if response.is_redirect:
                        url = urljoin(url, str(response.headers["Location"]))
                        continue
                    if response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
                        raise ValueError("Image download failed")
                    data = bytearray()
                    async for chunk in await response.iter_content(64 * 1024):
                        if len(data) + len(chunk) > MAX_IMAGE_BYTES:
                            raise ValueError("Image download exceeded its limit")
                        data.extend(chunk)
                    return bytes(data)
        raise ValueError("Too many image redirects")
