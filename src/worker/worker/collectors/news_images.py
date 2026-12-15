"""Select article images and fetch them with applicable source cookies, omitting custom article headers."""

import re
from collections.abc import Iterable
from functools import partial
from time import monotonic
from urllib.parse import parse_qs, urldefrag, urljoin, urlsplit

from lxml import html
from lxml.etree import ParserError  # ty: ignore[import-not-found]  # Compiled lxml extension.
from models.news_image import MAX_IMAGE_BYTES, MAX_IMAGE_CANDIDATES, normalize_alt_text
from pydantic import HttpUrl
from urllib3.exceptions import HTTPError as RequestsStreamError
from urllib3_future.exceptions import HTTPError as NiquestsStreamError


IMAGE_TIMEOUT_SECONDS = 15

# Aim for a readable chart without selecting a multi-megapixel original by default.
ARTICLE_IMAGE_WIDTH = 960
_CHROME_MARKER = re.compile(r"(?:^|[^a-z0-9])(?:authors?|authorline|avatar|byline|comments?|toolbar)(?:$|[^a-z0-9])", re.IGNORECASE)
_SRCSET_URL = re.compile(r"[^,\s]\S*")
_DESCRIPTOR = re.compile(r"[0-9]+w|(?:[0-9]*\.)?[0-9]+x")
_CFS_RENDITION = re.compile(
    r"""/images/
    (?:
        cfs_(?:landscape_)?(?P<width>[0-9]{1,5})w(?:_[0-9]+h)?
      | cfs_square_(?P<square>[0-9]{1,5})
      | facebook
    )
    /(?P<asset>[0-9]+/[^/]+)
    """,
    re.VERBOSE,
)


def _image_url(base: str, value: str | None) -> str | None:
    if not value or not (value := value.strip()) or value.startswith("#"):
        return None
    try:
        parsed = HttpUrl(urldefrag(urljoin(base, value)).url)
        if parsed.username is None and parsed.password is None:
            return str(parsed)
    except ValueError:
        pass
    return None


def _srcset(base: str, srcset: str) -> dict[str, float]:
    variants = {}
    pos = 0
    # HTML consumes the URL up to whitespace. Commas inside a URL are significant.
    while match := _SRCSET_URL.search(srcset, pos):
        value = match[0]
        pos = match.end()
        descriptor = ""
        if not value.endswith(","):
            end = srcset.find(",", pos)
            descriptor = srcset[pos : end if end >= 0 else len(srcset)].strip()
            pos = end + 1 if end >= 0 else len(srcset)
        distance = 0.0
        if descriptor:
            if not _DESCRIPTOR.fullmatch(descriptor):
                continue
            scale = float(descriptor[:-1])
            if descriptor.endswith("w"):
                scale /= ARTICLE_IMAGE_WIDTH
            if scale <= 0:
                continue
            distance = abs(scale - 1)
        if url := _image_url(base, value.rstrip(",")):
            variants[url] = distance
    return variants


def _renditions(img: html.HtmlElement, base: str, displayed: str | None) -> tuple[list[str], str | None]:
    # Use a supported, unconditional picture source first. A media-specific crop
    # requires viewport information, so prefer the img fallback over guessing.
    renditions = []
    picture = next(img.iterancestors("picture"), None)
    if picture is not None:
        for source in picture.iter("source"):
            if source.get("media") or source.get("type", "").lower() not in {"", "image/jpeg", "image/png", "image/webp"}:
                continue
            if variants := _srcset(base, source.get("data-srcset") or source.get("srcset", "")):
                renditions.extend(sorted(variants, key=variants.__getitem__))
                break
    for prefix in ("data-lazy-", "data-", ""):
        variants = _srcset(base, img.get(f"{prefix}srcset", ""))
        if url := _image_url(base, img.get(f"{prefix}src")):
            # Use the fallback for display only when the responsive set is unusable.
            variants.setdefault(url, float("inf"))
        if variants:
            renditions.extend(sorted(variants, key=variants.__getitem__))
            # Chromium can finish loading a placeholder before the lazy loader runs.
            if prefix and displayed not in renditions:
                displayed = None
            break
    return renditions, displayed


def _article_decoration(img: html.HtmlElement, root: html.HtmlElement) -> bool:
    for node in (img, *img.iterancestors()):
        if node is root:
            break
        markers = " ".join(node.get(key, "") for key in ("class", "id", "aria-label", "role", "itemprop"))
        if _CHROME_MARKER.search(markers):
            return True
    sibling = img.getnext()
    if sibling is not None and sibling.tag == "img" and img.get("aria-label", "").lower() == "image unavailable":
        return True
    anchor = next(img.iterancestors("a"), None)
    if anchor is not None:
        # A logo accompanying a link label is part of the link's UI.
        filename = img.get("src", "").partition("?")[0].rsplit("/", 1)[-1]
        if re.search(r"(?:^|[-_])logo[._-]", filename, re.IGNORECASE) and anchor.text_content().strip():
            return True
    return False


def _gallery_renditions(
    root: html.HtmlElement, base: str, displayed: dict[html.HtmlElement, str | None]
) -> tuple[dict[str, set[str]], dict[str, str]]:
    # Inactive slides can still identify the originals opened by visible thumbnails.
    thumbnails: dict[str, set[str]] = {}
    loaded: dict[str, str] = {}
    for slide in root.xpath(".//*[@data-src and (@data-thumb-src or self::a)]"):
        full = _image_url(base, slide.get("data-src"))
        if not full or not urlsplit(full).path.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            continue
        images = slide.xpath(".//img[not(ancestor::template or ancestor::noscript)]")
        if len(images) != 1:
            continue
        img = images[0]
        variants, current = _renditions(img, base, _image_url(base, displayed.get(img)))
        if thumb := _image_url(base, slide.get("data-thumb-src")):
            variants.append(thumb)
        if current:
            loaded.setdefault(full, current)
            variants.append(current)
        thumbnails.setdefault(full, set()).update(variants)

    preferred: dict[str, set[str]] = {}
    fallbacks = {}
    for full, variants in thumbnails.items():
        url = loaded.get(full, full)
        for variant in variants | {full}:
            if variant != url:
                preferred.setdefault(variant, set()).add(url)
        if url != full:
            fallbacks[url] = full
    return preferred, fallbacks


def markup_images(
    markup: str,
    page_url: str,
    xpath: str = "",
    enclosures: dict[str, str | None] | None = None,
    displayed_images: list[str | None] | None = None,
) -> tuple[dict[str, str | None], dict[str, str]]:
    enclosures = enclosures or {}
    if not markup.strip():
        return resolve_candidates(page_url, enclosures.items()), {}
    try:
        doc = html.document_fromstring(markup.encode("utf-8"), parser=html.HTMLParser(encoding="utf-8"))
    except ParserError:
        return resolve_candidates(page_url, enclosures.items()), {}
    base = _image_url(page_url, doc.xpath("string((//base[@href])[1]/@href)")) or page_url
    displayed = {}
    if displayed_images:
        # document.images excludes inert markup. Match before narrowing the tree to the article.
        elements = doc.xpath("//img[not(ancestor::noscript or ancestor::template)]")
        if len(elements) == len(displayed_images):
            displayed = dict(zip(elements, displayed_images, strict=True))
    if xpath:
        matches = doc.xpath(xpath)
        if not matches or not isinstance(matches[0], html.HtmlElement):
            return resolve_candidates(page_url, enclosures.items()), {}
        root = matches[0]
    else:
        for chrome in doc.xpath("//nav | //aside | //footer | /html/body/header | //*[@role='navigation' or @role='complementary']"):
            chrome.drop_tree()
        main = next(doc.iter("main"), doc)
        articles = main.xpath("(.//h1/ancestor::article[1])[1]")
        root = articles[0] if articles else main
        if root is doc:
            root = next(doc.iter("article"), doc)

    preferred, fallbacks = _gallery_renditions(root, base, displayed)
    gallery_urls = {variant: next(iter(targets)) for variant, targets in preferred.items() if len(targets) == 1}

    # Work in the publisher's DOM, while lazy attributes and fallback relationships still exist.
    for hidden in root.xpath(".//template | .//*[@hidden or @aria-hidden='true' or @role='presentation' and self::img]"):
        hidden.drop_tree()
    candidates = list(enclosures.items())
    paired: dict[html.HtmlElement, str] = {}
    decorations: set[str] = set()
    for img in root.iter("img"):
        if img.get("width") in {"0", "1"} or img.get("height") in {"0", "1"}:
            continue
        variants, displayed_url = _renditions(img, base, _image_url(base, displayed.get(img)))
        if not variants and not displayed_url:
            continue
        if not xpath and _article_decoration(img, root):
            decorations.update(variants)
            continue
        slot = next(img.iterancestors("picture"), img)
        # A linked thumbnail explicitly points to the image it opens.
        anchor = next(img.iterancestors("a"), None)
        if displayed_url:
            url = displayed_url
            if fallback_url := next((variant for variant in variants if variant != url), None):
                fallbacks.setdefault(url, fallback_url)
        elif full_url := _image_url(base, img.get("data-full-url") or img.get("data-orig-file")):
            url = full_url
        elif (
            anchor is not None
            and (linked := _image_url(base, anchor.get("href")))
            and urlsplit(linked).path.lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
            and not anchor.xpath("(.//img[not(ancestor::noscript)])[2]")
        ):
            url = linked
        else:
            url = variants[0]
        url = gallery_urls.get(url, url)
        if urlsplit(url).path.lower().endswith(".svg"):
            if not (raster := next((variant for variant in variants if not urlsplit(variant).path.lower().endswith(".svg")), None)):
                continue
            url = raster
        sibling = next(slot.itersiblings("*"), None)
        # A plain image may be followed by an independent noscript-only figure.
        if (
            sibling is not None
            and sibling.tag == "noscript"
            and len(sibling.xpath(".//img")) == 1
            and (
                slot.tag == "picture"
                or any(attr in img.attrib for attr in ("srcset", "data-src", "data-srcset", "data-lazy-src", "data-lazy-srcset"))
            )
        ):
            paired[sibling] = url
        fallback = next(img.iterancestors("noscript"), None)
        if fallback is not None and (primary := paired.get(fallback)) is not None and primary != url:
            fallbacks.setdefault(primary, url)
            preferred.setdefault(url, set()).add(primary)
            url = primary
        for variant in variants:
            if variant != url:
                preferred.setdefault(variant, set()).add(url)
        candidates.append((url, img.get("alt")))

    # A standalone thumbnail or an RSS enclosure may precede the srcset that identifies it.
    # A URL claimed by several different images is ambiguous (often a shared placeholder).
    aliases = {variant: next(iter(targets)) for variant, targets in preferred.items() if len(targets) == 1}
    # Byline portraits can reappear in an unlabelled biography elsewhere in the article.
    decorative_targets = {aliases.get(url, url) for url in decorations}
    canonical = ((aliases.get(url, url), alt) for url, alt in candidates)
    selected = resolve_candidates(base, ((url, alt) for url, alt in canonical if alt or url not in decorative_targets))
    return selected, {url: fallback for url, fallback in fallbacks.items() if url in selected and aliases.get(fallback) == url}


def _resize_source(url: str) -> tuple[str, float]:
    parts = urlsplit(url)
    # The crop path changes, but the origin, asset ID, filename and version stay the same.
    if rendition := _CFS_RENDITION.fullmatch(parts.path):
        source = parts._replace(path=f"/images/facebook/{rendition['asset']}").geturl()
        width = rendition["width"] or rendition["square"]
        return source, abs(int(width) - ARTICLE_IMAGE_WIDTH) if width else float("inf")
    if parts.path.endswith("/_next/image"):
        query = parse_qs(parts.query, keep_blank_values=True)
        if query.keys() <= {"url", "w", "q"} and len(query.get("url", [])) == len(query.get("w", [])) == 1:
            original, width = query["url"][0], query["w"][0]
            if (
                re.fullmatch(r"[1-9][0-9]{0,5}", width)
                and original.startswith(("/", "http://", "https://"))
                and (source := _image_url(url, original))
            ):
                return source, abs(int(width) - ARTICLE_IMAGE_WIDTH)
    return url, float("inf")


def resolve_candidates(base: str, candidates: Iterable[tuple[str, str | None]], limit: int = MAX_IMAGE_CANDIDATES) -> dict[str, str | None]:
    chosen: dict[str, tuple[str, float, str | None]] = {}
    for value, alt_text in candidates:
        if not (url := _image_url(base, value)):
            continue
        source, distance = _resize_source(url)
        if source not in chosen and len(chosen) >= limit:
            continue
        previous, best, caption = chosen.get(source, (url, distance, None))
        if distance < best:
            previous, best = url, distance
        chosen[source] = (previous, best, caption or normalize_alt_text(alt_text))
    return {url: alt for url, _, alt in chosen.values()}


def _close_redirect(response, deadline: float, **kwargs):
    if response.is_redirect:
        with response:
            # Release empty responses to the connection pool. Close other redirects without buffering their bodies.
            if response.headers.get("Content-Length") == "0" and "Transfer-Encoding" not in response.headers:
                response.raw.read(1, decode_content=False)
        if monotonic() >= deadline:
            raise TimeoutError("Image download deadline reached")
        destination = urlsplit(urljoin(response.url, response.headers["Location"]))
        if destination.scheme not in {"http", "https"} or destination.username is not None:
            raise ValueError("Invalid image URL")


def read_http_image(get, url: str, user_agent: str | None = None) -> bytes | None:
    headers = {"Accept-Encoding": "identity", "Accept": "image/webp, image/jpeg, image/png"}
    if user_agent:
        headers["User-Agent"] = user_agent
    deadline = monotonic() + IMAGE_TIMEOUT_SECONDS
    try:
        timeout = min(5, IMAGE_TIMEOUT_SECONDS)
        with get(
            url, headers=headers, stream=True, timeout=timeout, hooks={"response": partial(_close_redirect, deadline=deadline)}
        ) as response:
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
    except (RequestsStreamError, NiquestsStreamError, TimeoutError):
        pass
    return None
