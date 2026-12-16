"""Validation of static collector images."""

from io import BytesIO
from urllib.parse import urlsplit

from PIL import Image
from pydantic import HttpUrl

from models.news_image import IMAGE_FORMATS, MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS


def capture_url_for_log(value: object) -> str:
    """Omit credentials, query parameters and fragments from capture warnings."""
    if not isinstance(value, str):
        return "<unknown>"
    try:
        url = urlsplit(str(HttpUrl(value)))
    except ValueError:
        return "<invalid URL>"
    return f"{url.scheme}://{url.netloc.rsplit('@', 1)[-1]}{url.path}"


def capture_mime_type(data: bytes) -> str:
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Image too large")
    with Image.open(BytesIO(data), formats=tuple(IMAGE_FORMATS)) as image:
        if image.width * image.height > MAX_IMAGE_PIXELS or getattr(image, "is_animated", False):
            raise ValueError("Unsupported image dimensions or animation")
        assert image.format is not None
        image.load()
        return IMAGE_FORMATS[image.format]
