"""Validation of static collector images."""

from io import BytesIO

from PIL import Image

from models.news_image import MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS


def capture_mime_type(data: bytes, decode: bool = False) -> str:
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Image too large")
    with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as image:
        if image.width * image.height > MAX_IMAGE_PIXELS or getattr(image, "is_animated", False):
            raise ValueError("Unsupported image dimensions or animation")
        assert image.format is not None
        if decode:
            image.load()
        return Image.MIME[image.format]
