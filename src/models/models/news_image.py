"""Limits shared by image capture, ingestion and enrichment."""

from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field, HttpUrl, StringConstraints, TypeAdapter


IMAGE_FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
IMAGE_MIME_TYPES = tuple(IMAGE_FORMATS.values())
MAX_RETAINED_IMAGES = 8
MAX_IMAGE_CANDIDATES = 8
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
MAX_DESCRIPTION_LENGTH = 16_000


def normalize_alt_text(value: str | None) -> str | None:
    return (value or "").replace("\x00", "").strip()[:MAX_DESCRIPTION_LENGTH].rstrip() or None


image_caption = TypeAdapter(
    Annotated[
        str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=MAX_DESCRIPTION_LENGTH, pattern=r"^[^\x00]+$")
    ]
)


ImageAltText = Annotated[str | None, AfterValidator(normalize_alt_text)]


class CapturedImage(BaseModel):
    source_url: HttpUrl
    alt_text: ImageAltText = None
    data: str = Field(min_length=4, max_length=4 * ((MAX_IMAGE_BYTES + 2) // 3), repr=False)
