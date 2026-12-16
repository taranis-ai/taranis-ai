import contextlib
import hashlib
import re
import warnings
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, ClassVar, Literal, Self, get_origin
from urllib.parse import quote, unquote

import language_tags
from bs4 import BeautifulSoup, MarkupResemblesLocatorWarning
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, TypeAdapter, ValidationInfo, field_validator, model_validator
from pydantic_core import PydanticCustomError

from models.base import TaranisBaseModel
from models.classification import Classification
from models.news_image import IMAGE_MIME_TYPES, MAX_IMAGE_CANDIDATES
from models.product import validate_linkable_url
from models.types import CONNECTOR_TYPES, TLPLevel


def article_link(value: str | None) -> str | None:
    """Keep only absolute HTTP(S) links for imported and displayed articles."""
    if not isinstance(value, str) or not value or value.startswith("/") or re.search(r"\s", value):
        return None
    try:
        return validate_linkable_url(value)
    except ValueError:
        return None


def validate_attribute(value: Any) -> Any:
    if isinstance(value, dict) and value.get("key") in {"TLP", "tlp_override"}:
        level = value.get("value", "")
        if level != "" and TLPLevel.get_tlp_level(level) is None:
            raise ValueError("Invalid TLP attribute value")
    return value


Attribute = Annotated[dict[str, Any], BeforeValidator(validate_attribute)]
TAG_MAX_LENGTH = 255


class Tag(BaseModel):
    name: str = Field(max_length=TAG_MAX_LENGTH)
    tag_type: str = Field(max_length=TAG_MAX_LENGTH)

    @classmethod
    def parse_many(cls, tags: list | dict) -> dict[str, Self]:
        """Accept tag lists and both name-to-type and name-to-object maps."""
        if isinstance(tags, list):
            by_name = {}
            for tag in tags:
                if isinstance(tag, str):
                    by_name[tag] = "misc"
                elif isinstance(tag, dict) and isinstance(tag.get("name"), str):
                    by_name[tag["name"]] = tag
            tags = by_name
        parsed = {}
        for key, value in tags.items():
            if isinstance(value, dict):
                name = value.get("name", key)
                tag_type = value.get("tag_type") or "misc"
            else:
                name = key
                tag_type = "misc" if value == "" else value
            if isinstance(name, str) and (name := name.strip()):
                parsed[name] = cls(name=name, tag_type=tag_type)
        return parsed


NEWS_ITEM_IMPORT_FIELDS = frozenset(
    {
        "id",
        "title",
        "source",
        "content",
        "osint_source_id",
        "review",
        "author",
        "link",
        "language",
        "hash",
        "attributes",
        "tags",
        "last_change",
        "published",
        "collected",
        "story_id",
    }
)

STORY_IMPORT_FIELDS = frozenset(
    {
        "id",
        "title",
        "description",
        "created",
        "likes",
        "dislikes",
        "relevance",
        "relevance_override",
        "read",
        "important",
        "summary",
        "revision",
        "attributes",
        "news_items",
        "last_change",
    }
)


def _dump_core_fields(model: TaranisBaseModel, allowed_fields: frozenset[str]) -> dict[str, Any]:
    data = model.model_dump(mode="json")
    return {key: value for key, value in data.items() if key in allowed_fields}


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def assess_range_bounds(filter_range: str, now: datetime) -> tuple[datetime, datetime | None]:
    """Return the UTC start and exclusive calendar end of an Assess time preset; rolling presets end at now."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if filter_range == "24h":
        return now - timedelta(hours=24), None
    if filter_range.startswith("last") and filter_range[4:].isdigit():
        return now - timedelta(days=int(filter_range[4:])), None
    if filter_range == "day":
        return midnight - timedelta(days=1), None
    if filter_range == "week":
        start = midnight - timedelta(days=midnight.weekday())
        return start, start + timedelta(days=7)
    if filter_range == "month":
        start = midnight.replace(day=1)
        return start, (start + timedelta(days=32)).replace(day=1)
    return midnight, midnight + timedelta(days=1)


def _normalize_datetime(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        with contextlib.suppress(ValueError):
            value = datetime.fromisoformat(value)
    if isinstance(value, str):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def validate_bcp47(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("BCP 47 language tag must be a string")
    normalized = value.strip().lower()
    if not normalized:
        return None
    if not language_tags.tags.check(normalized):
        raise ValueError(f"Invalid BCP 47 language tag: {normalized}")
    return normalized


BCP47 = Annotated[str | None, BeforeValidator(validate_bcp47)]


class AssessSearchFilters(TaranisBaseModel):
    model_config = ConfigDict(extra="forbid")

    search: str | None = Field(default=None, max_length=500)
    source: list[str] = Field(default_factory=list)
    group: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    language: list[str] = Field(default_factory=list)
    story_ids: list[str] = Field(default_factory=list)
    read: bool | None = None
    important: bool | None = None
    relevant: bool | None = None
    in_report: bool | None = None
    asset_match: bool = False
    asset_id: str = Field(default="", max_length=64)
    asset_group_id: str = Field(default="", max_length=64)
    asset_tag: str = ""
    asset_cve_match: Literal["any", "yes", "no"] = "any"
    asset_software_match: Literal["any", "yes", "no"] = "any"
    asset_cvss_missing: bool = False
    asset_cvss_min: float | None = Field(default=None, ge=0, le=10, allow_inf_nan=False)
    asset_cvss_max: float | None = Field(default=None, ge=0, le=10, allow_inf_nan=False)
    classification: Classification | None = None
    changed_by: Literal["me"] | None = None
    range: str | None = Field(default=None, pattern=r"^(shift|24h|day|week|month|last[1-9][0-9]*)$")
    timefrom: datetime | None = None
    timeto: datetime | None = None
    sort: Literal["date_desc", "date_asc", "relevance", "updated_desc", "updated_asc"] | None = None

    @model_validator(mode="before")
    @classmethod
    def omit_empty_filters(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        return {
            key: value
            for key, value in data.items()
            if value is not None and value != [] and not (isinstance(value, str) and value.strip().casefold() in {"", "null"})
        }

    @field_validator("classification", "changed_by", "range", "sort", "asset_cve_match", "asset_software_match", mode="before")
    @classmethod
    def normalize_choices(cls, value: Any) -> Any:
        return value.lower() if isinstance(value, str) else value

    @field_validator("asset_tag")
    @classmethod
    def normalize_asset_tag(cls, value: str) -> str:
        return value.strip().lower()

    @property
    def advanced_asset_filters(self) -> bool:
        return any(getattr(self, key) != type(self).model_fields[key].default for key in ASSESS_ADVANCED_ASSET_FILTER_KEYS)

    @property
    def asset_cve_ids(self) -> set[str]:
        return {tag.strip().upper() for tag in self.tags if re.fullmatch(r"CVE-\d{4}-\d{4,}", tag.strip(), re.IGNORECASE)}

    @model_validator(mode="after")
    def validate_asset_filters(self) -> Self:
        if self.asset_cvss_missing:
            self.asset_cve_match = "yes"
            self.asset_cvss_min = self.asset_cvss_max = None
        if self.asset_cvss_min is not None and self.asset_cvss_max is not None and self.asset_cvss_min > self.asset_cvss_max:
            raise ValueError("The minimum CVSS score must not exceed the maximum")
        if self.advanced_asset_filters:
            self.asset_match = True
        return self

    def to_query_params(self) -> dict[str, str | list[str]]:
        return {
            key: value if isinstance(value, list) else str(value).lower() if isinstance(value, bool) else str(value)
            for key, value in self.model_dump(mode="json", exclude_unset=True, exclude_defaults=True, exclude_none=True).items()
            if value not in ([], "")
        }


ASSESS_FILTER_KEYS = frozenset(AssessSearchFilters.model_fields)
ASSESS_ADVANCED_ASSET_FILTER_KEYS = frozenset(key for key in ASSESS_FILTER_KEYS if key.startswith("asset_") and key != "asset_match")
ASSESS_FILTER_MULTI_KEYS = frozenset(name for name, field in AssessSearchFilters.model_fields.items() if get_origin(field.annotation) is list)


class SimpleWebCollectorFetchParameters(TaranisBaseModel):
    model_config = ConfigDict(extra="allow")

    WEB_URL: str = Field(min_length=1)
    ADDITIONAL_HEADERS: str | None = None


NEWS_ITEM_MISSING_TEXT = "news_item_missing_text"


class AttachmentMetadata(BaseModel):
    id: str
    mime_type: str
    filename: str | None = None
    description: str | None = None

    @property
    def is_image(self) -> bool:
        return self.mime_type in IMAGE_MIME_TYPES


class NewsItem(TaranisBaseModel):
    _core_endpoint = "/assess/news-items"
    _model_name = "news_item"
    _pretty_name = "News Item"
    _preserve_hash: ClassVar[bool] = False

    attachments: list[AttachmentMetadata] | None = None
    osint_source_id: str
    id: str | None = None
    hash: str = ""
    title: str | None = None
    author: str | None = None
    review: str | None = None
    content: str | None = None
    link: str | None = None
    source: str | None = None
    published: datetime | None = None
    collected: datetime | None = None
    updated: datetime | None = None
    attributes: list[str | dict[str, Any]] | None = None
    tags: list[dict[str, Any]] | dict[str, Any] | None = None
    story_id: str | None = None
    language: BCP47 = None
    last_change: str | None = None
    osint_source_key: str | None = None
    tlp_level: TLPLevel | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize_model_input(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data

        normalized = dict(data)
        normalized.pop("updated", None)
        if not cls._preserve_hash:
            normalized.pop("hash", None)
        if normalized.get("language") in ("", None):
            normalized.pop("language", None)
        return normalized

    @classmethod
    def from_input(cls, data: Any) -> Self:
        """Untrusted input: run validators + sanitizers."""
        item = cls.model_validate(data)
        TypeAdapter(list[str | Attribute]).validate_python(item.attributes or [])
        if item.tags:
            Tag.parse_many(item.tags)
        return item

    @classmethod
    def from_db(cls, data: dict[str, Any]) -> Self:
        """Trusted DB row: skip *all* validators/sanitizers."""
        return cls.model_construct(**data)

    @classmethod
    def normalize_datetime(cls, date: str | datetime | None, default_to_now: bool = False) -> datetime | None:
        return _normalize_datetime(date) or (_utcnow() if default_to_now else None)

    @model_validator(mode="after")
    def check_required_fields(self) -> Self:
        if not self.title and not self.content:
            raise PydanticCustomError(NEWS_ITEM_MISSING_TEXT, "Either title or content must be provided.")
        return self

    @field_validator("title", "content", mode="before")
    @classmethod
    def sanitize_html(cls, value: str, info: ValidationInfo) -> str:
        if not value:
            return ""
        html = re.sub(r"(?i)(&nbsp;|\xa0)", " ", value)
        # A collected title or body may legitimately be a bare URL or filename.
        with warnings.catch_warnings(action="ignore", category=MarkupResemblesLocatorWarning):
            text = BeautifulSoup(html, "lxml").text
        return text if text.strip() else ""

    @field_validator("link", mode="before")
    @classmethod
    def sanitize_url(cls, url: str, info: ValidationInfo) -> str:
        return quote(unquote(url or ""), safe="/:@?&=+$,;")

    @model_validator(mode="after")
    def ensure_hash(self) -> Self:
        if not self.hash:
            title = self.title or ""
            link = self.link or ""
            digest = hashlib.sha256((title + link or self.content or "").encode()).hexdigest()
            self.hash = digest if title or link else f"content:{digest}"
        return self

    @field_validator("published", "collected", mode="before")
    @classmethod
    def sanitize_date(cls, date: str | None | datetime) -> datetime:
        return cls.normalize_datetime(date, default_to_now=True) or _utcnow()

    def to_core_dict(self) -> dict[str, Any]:
        return _dump_core_fields(self, NEWS_ITEM_IMPORT_FIELDS)


MANUAL_NEWS_ITEM_TITLE_REQUIRED = "A title is required for a manual news item."


class ManualNewsItem(NewsItem):
    @model_validator(mode="after")
    def check_required_fields(self) -> Self:
        if not self.title:
            raise PydanticCustomError("manual_title_required", MANUAL_NEWS_ITEM_TITLE_REQUIRED)
        return self


class CollectedNewsItem(NewsItem):
    # Individual image failures must not discard the rest of an article.
    captured_images: list[Any] = Field(default_factory=list, max_length=MAX_IMAGE_CANDIDATES, exclude=True, repr=False)


class MispNewsItem(NewsItem):
    """The producer's article identity survives edits and round trips through MISP."""

    _preserve_hash = True
    hash: str = Field(pattern=r"^(content:)?[0-9a-f]{64}$")


class StoryTag(TaranisBaseModel):
    name: str
    size: int
    type: str | None = None


class MispAutoUpdatePayload(TaranisBaseModel):
    connector_id: str | None = None
    enabled: bool = False


class MatchedAsset(TaranisBaseModel):
    id: str
    name: str
    max_cvss: float | None = None
    cve_count: int = 0
    software_match: bool = False


class Story(TaranisBaseModel):
    can_edit: bool = False
    matched_assets: list[MatchedAsset] = Field(default_factory=list)
    tlp_level: TLPLevel | None = None

    _core_endpoint = "/assess/stories"
    _model_name = "story"
    _pretty_name = "Story"
    _cache_timeout = 30

    id: str | None = None
    title: str | None = None
    description: str | None = None
    created: datetime | None = None
    updated: datetime | None = None
    last_change: str | None = None
    news_items: list[NewsItem] | None = None
    links: list[str] | None = None
    important: bool | None = None
    read: bool | None = None
    likes: int | None = None
    dislikes: int | None = None
    user_vote: Literal["like", "dislike", ""] | None = None
    summary: str | None = None
    relevance: int | None = None
    relevance_override: int | None = None
    image_count: int = 0
    in_reports_count: int | None = None
    bookmarked: bool = False
    tags: list[dict[str, Any]] | None = None
    attributes: list[dict[str, Any]] | None = None
    misp_auto_update: MispAutoUpdatePayload | None = None

    @classmethod
    def normalize_datetime(cls, date: str | datetime | None) -> datetime | None:
        return _normalize_datetime(date)

    @model_validator(mode="before")
    @classmethod
    def normalize_story_payload(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value

        normalized = dict(value)
        attributes = normalized.get("attributes") or []
        if isinstance(attributes, dict):
            attributes = list(attributes.values())
            normalized["attributes"] = attributes
        tags = normalized.get("tags")
        if isinstance(tags, dict):
            normalized["tags"] = list(tags.values())
        return normalized

    @field_validator("created", "updated", mode="before")
    @classmethod
    def sanitize_story_dates(cls, date: str | None | datetime) -> datetime | None:
        return cls.normalize_datetime(date)

    def to_core_dict(self) -> dict[str, Any]:
        data = _dump_core_fields(self, STORY_IMPORT_FIELDS)
        if self.news_items is not None:
            data["news_items"] = [news_item.to_core_dict() if isinstance(news_item, NewsItem) else news_item for news_item in self.news_items]
        return data


class AssessSource(TaranisBaseModel):
    id: str | None = None
    icon: str | None = None
    name: str
    type: str | None = None


class Connector(TaranisBaseModel):
    _core_endpoint = "/assess/connectors"
    _model_name = "connector"
    _pretty_name = "Connector"

    id: str | None = None
    name: str
    description: str = ""
    type: CONNECTOR_TYPES | None = None


class FilterLists(TaranisBaseModel):
    _core_endpoint = "/assess/filterlists"
    _model_name = "filter_lists"
    _pretty_name = "Filter Lists"

    tags: list[str] = Field(default_factory=list)
    sources: list[AssessSource] = Field(default_factory=list)
    groups: list[dict[str, str | None]] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list)


class StoryBookmarkBase(TaranisBaseModel):
    name: str = Field(min_length=1, max_length=120)

    @field_validator("name", mode="before")
    @classmethod
    def normalize_name(cls, value: Any) -> str:
        if name := str(value or "").strip():
            return name
        else:
            raise ValueError("Bookmark collection name is required")


class StoryBookmarkCreatePayload(StoryBookmarkBase):
    pass


class StoryBookmarkUpdatePayload(TaranisBaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    is_default: Literal[True] | None = None


class StoryBookmarkStoryPayload(TaranisBaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    story_ids: list[str] = Field(min_length=1)


class StoryBookmarkMembershipPayload(StoryBookmarkStoryPayload):
    bookmark_ids: list[str] = Field(default_factory=list)
    remove_bookmark_ids: list[str] = Field(default_factory=list)
    new_collection_name: str = Field(default="", max_length=120)
    default_bookmark_id: str | None = None


class StoryBookmarkOrderPayload(TaranisBaseModel):
    bookmark_ids: list[str] = Field(min_length=1)


class StoryBookmark(StoryBookmarkBase):
    _core_endpoint = "/assess/bookmarks"
    _model_name = "story_bookmark"
    _pretty_name = "Story Bookmark Collection"
    _cache_timeout = 30

    id: str | None = None
    position: int = 0
    is_default: bool = False
    created: datetime | None = None
    updated: datetime | None = None
    story_count: int = 0
    story_ids: list[str] = Field(default_factory=list)
    stories: list[Story] = Field(default_factory=list)


class ReviewedStory(TaranisBaseModel):
    id: str = Field(min_length=1)
    revision: int = Field(ge=0, strict=True)


class StorySelection[T: ReviewedStory](TaranisBaseModel):
    stories: list[T] = Field(min_length=1)

    @field_validator("stories")
    @classmethod
    def distinct_stories(cls, stories: list[T]) -> list[T]:
        if len({story.id for story in stories}) != len(stories):
            raise ValueError("Select each story once.")
        return stories

    @property
    def revisions(self) -> dict[str, int]:
        return {story.id: story.revision for story in self.stories}


class StoryToGroup(ReviewedStory):
    revision_id: str = Field(min_length=1)


class StoryGroupPayload(StorySelection[StoryToGroup]):
    stories: list[StoryToGroup] = Field(min_length=2)


class NewsItemUngroupPayload(StorySelection):
    expected_owners: dict[str, str] = Field(min_length=1)


class StoryNewsItemOrderPayload(TaranisBaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    news_item_ids: list[str]
    expected_news_item_ids: list[str]
    revision: int = Field(ge=0)


class StoryUpdatePayload(TaranisBaseModel):
    model_config = ConfigDict(extra="ignore")

    revision: int | None = Field(default=None, ge=0, strict=True)
    vote: Literal["like", "dislike", ""] | None = None
    important: bool | None = None
    read: bool | None = None
    title: str | None = None
    description: str | None = None
    summary: str | None = None
    relevance: int | None = None
    relevance_override: int | None = None
    attributes: list[Attribute] | None = None
    misp_auto_update: MispAutoUpdatePayload | None = None

    @model_validator(mode="before")
    @classmethod
    def validate_update_fields(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        if "revision" in value and value["revision"] is None:
            raise ValueError("Revision must be a non-negative integer.")
        if "comments" in value:
            raise ValueError("To add a Story comment, POST to /api/discussions/story/{story_id} with a body field.")
        normalized = dict(value)
        misp_auto_update = normalized.get("misp_auto_update")
        if isinstance(misp_auto_update, dict) and not misp_auto_update.get("connector_id") and not misp_auto_update.get("enabled"):
            normalized.pop("misp_auto_update")
        return normalized


class AnalystReviewActionPayload(TaranisBaseModel):
    story_id: str
    action: Literal["add", "dismiss"]
    report_id: str | None = None

    @model_validator(mode="after")
    def require_report_for_add(self) -> Self:
        if self.action == "add" and not self.report_id:
            raise ValueError("report_id is required when adding a story")
        return self


class BulkAction(TaranisBaseModel):
    story_ids: list[str] = Field(default_factory=list)
    payload: StoryUpdatePayload | None = None
