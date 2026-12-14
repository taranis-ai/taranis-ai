from datetime import UTC, date, datetime, timedelta
from typing import Any, ClassVar, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from models.assess import StoryTag
from models.base import TaranisBaseModel


DashboardHealthState = Literal["up", "down", "n/a"]


class DashboardHealthServices(BaseModel):
    database: DashboardHealthState
    seed_data: DashboardHealthState
    broker: DashboardHealthState
    workers: DashboardHealthState
    worker_endpoints: DashboardHealthState = "n/a"


class CoreHealthDetails(BaseModel):
    debug: bool = False


class DashboardHealth(BaseModel):
    healthy: bool
    services: DashboardHealthServices
    core: CoreHealthDetails = Field(default_factory=CoreHealthDetails)


class CoreHealth(TaranisBaseModel):
    _core_endpoint = "/health"
    _model_name = "core_health"
    _pretty_name = "Core Health"
    _cache_timeout = 5

    healthy: bool
    services: DashboardHealthServices
    core: CoreHealthDetails = Field(default_factory=CoreHealthDetails)


class TaskStatusTotals(BaseModel):
    successes: int = 0
    warnings: int = 0
    failures: int = 0
    total: int = 0
    success_pct: int = 0


class SourceShare(BaseModel):
    name: str
    count: int = 0
    percentage: float = 0.0


class Dashboard(TaranisBaseModel):
    _core_endpoint = "/dashboard"
    _model_name = "dashboard"
    _pretty_name = "Dashboard"
    _cache_timeout = 30
    news_items_this_week: int = 0
    stories_this_week: int = 0
    reports_this_week: int = 0
    products_this_week: int = 0
    story_conflict_count: int = 0
    news_item_conflict_count: int = 0
    total_news_items: int = 0
    total_story_items: int = 0
    total_products: int = 0
    report_items_completed: int = 0
    report_items_in_progress: int = 0
    latest_collected: datetime | None = None
    schedule_length: int | None = None
    conflict_count: int | None = None
    health_status: DashboardHealth | None = None
    task_status_totals: TaskStatusTotals | None = None
    top_sources: list[SourceShare] = Field(default_factory=list)


class PizzintStatus(TaranisBaseModel):
    _core_endpoint = "/dashboard/pizzint"
    _model_name = "pizzint_status"
    _pretty_name = "PizzINT Status"
    _cache_timeout = 60

    state: Literal["fresh", "stale", "unavailable"] = "unavailable"
    level: int | None = Field(default=None, ge=1, le=5, strict=True)
    smoothed_index: float | None = Field(default=None, ge=0, le=100, strict=True)
    observed_at: datetime | None = None
    fetched_at: datetime | None = None
    reason: str | None = Field(default=None, max_length=500, strict=True)

    @model_validator(mode="after")
    def validate_available_status(self) -> Self:
        if self.state == "unavailable":
            return self
        if None in (self.level, self.smoothed_index, self.observed_at, self.fetched_at) or not self.reason or not self.reason.strip():
            raise ValueError("Available PizzINT status requires all fields")
        if self.observed_at is None or self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("PizzINT observation time must include a timezone")
        if self.fetched_at is None or self.fetched_at.tzinfo is None or self.fetched_at.utcoffset() is None:
            raise ValueError("PizzINT fetch time must include a timezone")
        self.observed_at = self.observed_at.astimezone(UTC)
        self.fetched_at = self.fetched_at.astimezone(UTC)
        self.reason = self.reason.strip()
        return self


class TrendingCluster(TaranisBaseModel):
    _core_endpoint = "/dashboard/trending-clusters"
    _model_name = "trending_clusters"
    _pretty_name = "Trending Clusters"

    name: str
    tags: list[StoryTag] = Field(default_factory=list)
    size: int | None = None


class Cluster(TaranisBaseModel):
    _core_endpoint = "/dashboard/cluster"
    _model_name = "clusters"
    _pretty_name = "Clusters"

    name: str
    size: int | None = None


class StoryConflict(TaranisBaseModel):
    _core_endpoint = "connectors/conflicts/story-conflicts"
    _cache_timeout = 5
    _model_name = "story_conflicts"
    _pretty_name = "Story Conflicts"

    story_id: str
    version: str
    existing_story: str
    incoming_story: str
    has_proposals: str | None = None


class NewsItemConflict(TaranisBaseModel):
    _core_endpoint = "/connectors/conflicts/news-items"
    _cache_timeout = 5
    _model_name = "news_item_conflict"
    _pretty_name = "News Item Conflicts"

    version: str
    incoming_story_id: str
    incoming_story: dict[str, Any]
    matches: list[dict[str, Any]]
    local_story_ids: list[str]
    unique_count: int


DASHBOARD_LIBRARY_ENDPOINT = "/dashboard/library"


class DashboardLibraryResource(TaranisBaseModel):
    _model_name = "dashboard_library"
    _cache_timeout = 30
    _cache_revalidate: ClassVar[bool] = False


class DashboardLibrarySummary(BaseModel):
    id: str
    kind: Literal["dashboard", "search", "bookmark"]
    name: str
    owner: str
    owned: bool
    pinned: bool


class DashboardNavigation(DashboardLibraryResource):
    _core_endpoint = f"{DASHBOARD_LIBRARY_ENDPOINT}/navigation"
    items: list[DashboardLibrarySummary]


class DashboardDirectory(DashboardNavigation):
    _core_endpoint = f"{DASHBOARD_LIBRARY_ENDPOINT}/directory"
    page: int
    more: bool


class DashboardCardOption(BaseModel):
    key: str
    name: str
    private: bool = False


class DashboardCardOptions(DashboardLibraryResource):
    _core_endpoint = f"{DASHBOARD_LIBRARY_ENDPOINT}/options"
    items: list[DashboardCardOption]


class DashboardSourceSharing(DashboardLibraryResource):
    _core_endpoint = f"{DASHBOARD_LIBRARY_ENDPOINT}/sources"
    name: str
    shared: bool


class DashboardCard(BaseModel):
    key: str
    name: str
    kind: Literal["assess", "analyze", "publish", "connectors", "pizzint", "tag", "search", "bookmark", "unavailable"]
    count: int | None = None
    cluster: TrendingCluster | None = None


class DashboardBookmarkStory(BaseModel):
    id: str
    title: str


class DashboardLibraryDetail(DashboardLibraryResource):
    _core_endpoint = f"{DASHBOARD_LIBRARY_ENDPOINT}/items"
    # Card access, search criteria and visible stories are authorized anew on every open.
    _cache_revalidate = True
    kind: Literal["dashboard", "search", "bookmark"]
    name: str
    id: str | None = None
    owned: bool = False
    shared: bool = False
    cards: list[DashboardCard] = Field(default_factory=list)
    filters: dict[str, Any] = Field(default_factory=dict)
    stories: list[DashboardBookmarkStory] = Field(default_factory=list)
    page: int = 1
    more: bool = False


class DashboardSaved(BaseModel):
    id: str


class DashboardLayoutInput(TaranisBaseModel):
    model_config = ConfigDict(extra="ignore", coerce_numbers_to_str=False)
    _core_endpoint = DashboardLibraryDetail._core_endpoint

    name: str = Field(min_length=1, max_length=120, pattern=r"\S")
    cards: list[str] = Field(max_length=100)
    shared: bool = False

    @model_validator(mode="after")
    def unique_cards(self) -> Self:
        self.name = self.name.strip()
        if len(set(self.cards)) != len(self.cards):
            raise ValueError("Choose each card only once")
        return self


TOKEN_USAGE_DEFAULT_DAYS = 30
TOKEN_USAGE_MIN_DATE = date(2000, 1, 1)


class TokenUsageFilter(BaseModel):
    """UTC calendar days, inclusive on both ends; defaults to the last 30 days."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    start: date | None = Field(default=None, alias="from", ge=TOKEN_USAGE_MIN_DATE, le=date(9999, 12, 1))
    end: date | None = Field(default=None, alias="to", ge=TOKEN_USAGE_MIN_DATE, le=date(9999, 12, 1))
    group_by: Literal["feature", "endpoint", "model"] = "feature"

    @model_validator(mode="after")
    def default_range(self) -> Self:
        self.end = self.end or datetime.now(UTC).date()
        self.start = self.start or max(self.end - timedelta(days=TOKEN_USAGE_DEFAULT_DAYS - 1), TOKEN_USAGE_MIN_DATE)
        if self.start > self.end:
            raise ValueError("from must not be after to")
        return self


class TokenUsageBucket(BaseModel):
    """Token sums for one day and group; a sum is None when no call in the bucket reported that value."""

    day: date
    key: str
    llm_endpoint_id: str | None = None
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    provider_cost: float | None = None
    calls: int = 0
    calls_without_usage: int = 0


class TokenUsageSummary(BaseModel):
    start: date
    end: date
    group_by: Literal["feature", "endpoint", "model"]
    buckets: list[TokenUsageBucket] = Field(default_factory=list)
