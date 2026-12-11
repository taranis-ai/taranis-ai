"""Wire format for the pull-only Taranis AI Connector."""

from datetime import datetime
from ipaddress import ip_address
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, SecretStr, ValidationInfo, field_validator, model_validator

from models.cti import CTIEnrichment
from models.types import COLLECTOR_TYPES, TLPLevel


SETTINGS_ERROR = "Check the HTTPS URL, approved IP address, lookback and sync interval."
INTEGRATION_WARNING = (
    "This publishing group contains MISP or Request Tracker sources. Sharing their content can disclose private events or tickets "
    "and cause duplicate records or conflicts on subscribers."
)


class ConnectorSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["off", "provider", "subscriber"]
    generation: UUID | None = None
    source_group_id: UUID | None = None
    provider_url: str = ""
    provider_ip: str | None = Field(default=None, max_length=45, pattern=r"^[0-9a-fA-F:.]+$")
    token: SecretStr | None = None
    lookback_days: int | None = Field(default=None, ge=0, le=365000)
    interval_minutes: int = Field(default=5, ge=1, le=525600)

    @model_validator(mode="after")
    def validate_destination(self) -> Self:
        if self.provider_ip is not None:
            self.provider_ip = str(ip_address(self.provider_ip))
        if not self.provider_url and self.mode != "subscriber":
            return self
        url = AnyHttpUrl(self.provider_url)
        if url.scheme != "https" or not url.host or url.username or url.password or url.query is not None or url.fragment is not None:
            raise ValueError("A provider HTTPS base URL is required")
        self.provider_url = str(url).rstrip("/")
        try:
            literal = str(ip_address(url.host.strip("[]")))
        except ValueError:
            if self.mode == "subscriber" and self.provider_ip is None:
                raise ValueError("Enter the approved IP address for the provider hostname") from None
        else:
            if self.provider_ip is not None and self.provider_ip != literal:
                raise ValueError("The provider address must match the IP in the URL")
            self.provider_ip = literal
        return self


class SubscriberCreate(BaseModel):
    name: str = Field(max_length=160)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("A subscriber name is required")
        return name


class FeedQuery(BaseModel):
    days: int | None = Field(default=None, ge=0, le=365000)
    limit: int = Field(default=50, ge=1, le=50)

    @field_validator("days", "limit", mode="before")
    @classmethod
    def parse_integer(cls, value):
        # Query strings use integer syntax, including for whole-number values.
        return int(value) if isinstance(value, str) else value


class Attribute(BaseModel):
    key: str
    value: str
    created: datetime | None = None
    binary_mime_type: str | None = None
    binary_value: str | None = None


class Source(BaseModel):
    kind: Literal["source"] = "source"
    id: UUID
    key: str | None = None
    groups: list[UUID] = Field(default_factory=list)
    manual: bool = False
    name: str
    description: str | None
    rank: int
    type: COLLECTOR_TYPES
    tlp: TLPLevel
    icon: str | None


class Group(BaseModel):
    kind: Literal["group"] = "group"
    id: UUID
    name: str
    description: str | None
    key: str | None = None
    default: bool
    sources: list[UUID]


class Tag(BaseModel):
    name: str
    tag_type: str

    @field_validator("name", "tag_type")
    @classmethod
    def check_storage_length(cls, value: str, info: ValidationInfo) -> str:
        if info.context and info.context.get("importing") and len(value) > 255:
            raise ValueError("Tag exceeds subscriber storage limit")
        return value


class Article(BaseModel):
    id: UUID
    hash: str
    title: str | None
    review: str | None
    author: str | None
    link: str | None
    language: str | None
    content: str | None
    published: datetime
    collected: datetime
    updated: datetime
    osint_source_id: UUID | None
    tlp_level: TLPLevel
    attributes: list[Attribute]
    tags: list[Tag]
    last_change: str | None


class PublishedStory(BaseModel):
    kind: Literal["story"] = "story"
    id: UUID
    title: str | None
    description: str | None
    summary: str | None
    last_change: str | None
    created: datetime
    updated: datetime
    relevance_override: int
    attributes: list[Attribute]
    articles: list[Article]
    enrichments: list[CTIEnrichment]


Record = Annotated[Source | Group | PublishedStory, Field(discriminator="kind")]


class Position(BaseModel):
    after: int = Field(default=0, ge=0)
    scope: str = ""
    initializing: bool = False
    baseline: int = Field(ge=0)
    cutoff: datetime | None = None
    skip_history: bool = False
    provider: UUID


class FeedPage(BaseModel):
    version: Literal[1]
    records: list[Record] = Field(max_length=50)
    position: Position
    caught_up: bool
