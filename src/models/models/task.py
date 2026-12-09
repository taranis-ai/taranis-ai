import json
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import AliasChoices, ConfigDict, Field, RootModel, ValidationInfo, WithJsonSchema, field_validator, model_validator
from pydantic import BaseModel as PydanticBaseModel

from models.base import TaranisBaseModel


FAILURE_MESSAGES = {
    "job_timeout": "The job exceeded its execution timeout.",
    "llm_request_timeout": "An LLM provider request timed out. Check the endpoint and REQUESTS_TIMEOUT.",
    "bot_service_unavailable": "The configured bot or LLM service could not be reached. Check its availability and worker connectivity.",
    "llm_invalid_output": "The LLM provider returned invalid output. Check the configured model and worker logs.",
    "llm_not_configured": "No enabled LLM endpoint is configured. Check Admin Settings > LLM Endpoints.",
    "llm_processing_failed": "LLM processing failed. Check worker logs for details.",
    "llm_batch_failed": "The provider batch failed. Check batch status and model support at the provider.",
    "ner_save_failed": "Extracted NER tags could not be saved. Check Core connectivity and worker logs.",
    "tag_save_failed": "Extracted tags could not be saved. Check Core connectivity and worker logs.",
    "bot_pipeline_failed": "The bot pipeline failed during processing or final result submission.",
    "bot_execution_failed": "Bot execution failed. Check the bot configuration and worker logs.",
    "collection_failed": "Source collection failed. Check source configuration, network access, and worker logs.",
    "preview_failed": "Source preview failed. Check source configuration and connectivity.",
    "mastodon_access_token_required": "This Mastodon instance requires an access token to collect hashtags",
    "mastodon_authentication_failed": "Mastodon authentication failed or access was denied",
    "mastodon_not_found": "The configured Mastodon timeline or account was not found",
    "mastodon_rate_limited": "Mastodon rate limit exceeded; increase the refresh interval",
    "mastodon_unavailable": "The Mastodon instance could not be reached",
    "mastodon_api_error": "The Mastodon instance rejected the collection request",
    "mastodon_collection_failed": "Mastodon collection failed",
    "mastodon_https_required": "Mastodon access tokens require an HTTPS instance URL",
    "mastodon_invalid_response": "Mastodon returned an invalid response",
    "mastodon_publish_failed": "Collected Mastodon statuses could not be published",
    "work_horse_killed": "The worker process ended before completing the job.",
    "job_failed": "The background job failed. Check worker logs for details.",
}


TASK_CHANGE_MAX_USERS = 100


COLLECTION_STOPPED_MESSAGE = "Collection is stopped by an administrator."


class TaskChangeNotice(TaranisBaseModel):
    """Owners whose task views changed; an empty list refreshes only the scheduler."""

    model_config = ConfigDict(extra="ignore", strict=True)

    user_ids: list[Annotated[str, Field(min_length=1, max_length=36)]] = Field(default_factory=list, max_length=TASK_CHANGE_MAX_USERS)


class CronTaskSpec(TaranisBaseModel):
    queue_name: str
    func_path: str
    cron: str | None = None
    interval: int | None = None
    args: list[Any] = Field(default_factory=list)
    kwargs: dict[str, Any] = Field(default_factory=dict)
    job_options: dict[str, Any] = Field(default_factory=dict)
    meta: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def normalize_scheduler_payload(cls, value: Any):
        if not isinstance(value, dict):
            return value

        normalized = dict(value)
        normalized["queue_name"] = normalized.get("queue_name") or normalized.get("queue")
        normalized["func_path"] = normalized.get("func_path") or normalized.get("func") or normalized.get("task")
        normalized["cron"] = normalized.get("cron") or None
        normalized["interval"] = None if normalized.get("interval") in ("", None) else normalized.get("interval")
        normalized["args"] = list(normalized.get("args") or [])
        normalized["kwargs"] = dict(normalized.get("kwargs") or {})
        normalized["job_options"] = dict(normalized.get("job_options") or {})
        normalized["meta"] = dict(normalized.get("meta") or {})
        return normalized

    @model_validator(mode="after")
    def validate_schedule_definition(self):
        has_cron = bool(self.cron)
        has_interval = self.interval is not None
        if has_cron == has_interval:
            raise ValueError("CronTaskSpec must provide exactly one of cron or interval")
        return self


class TaskResult(TaranisBaseModel):
    message: str
    reason: str | None = None
    retryable: bool = False
    data: Any = None


class UserTaskResult(TaranisBaseModel):
    model_config = ConfigDict(extra="ignore")

    message: str
    reason: str | None = None
    retryable: bool = False


TaskTimestamp = Annotated[
    datetime, WithJsonSchema({"type": "string", "description": "ISO 8601 timestamp with optional UTC offset."}, mode="serialization")
]


class Task(TaranisBaseModel):
    """Task execution result model"""

    _core_endpoint = "/tasks"
    _model_name = "task"
    _pretty_name = "Task"
    _cache_timeout = 1

    id: str
    job_id: str | None = None
    name: str | None = None
    task: str | None = None
    user_id: str | None = None
    worker_id: str | None = None
    worker_type: str | None = None
    result: TaskResult | None = None
    status: str | None = None
    last_run: TaskTimestamp | None = None
    last_success: TaskTimestamp | None = None


class TaskResponse(TaranisBaseModel):
    """Complete payload returned by task submission and single-task retrieval."""

    id: str
    job_id: str
    name: str | None
    task: str | None
    user_id: str | None
    worker_id: str | None
    worker_type: str | None
    result: TaskResult
    status: str | None
    last_run: TaskTimestamp | None
    last_success: TaskTimestamp | None


class SupersededPreviewResponse(TaranisBaseModel):
    message: Literal["Preview superseded."]


class TaskSubmissionResponse(RootModel[TaskResponse | SupersededPreviewResponse]):
    """Successful response to a worker task submission."""


class MissingTaskResponse(TaranisBaseModel):
    status: Literal["PENDING"]


class TaskPath(TaranisBaseModel):
    task_id: str


class TaskDeleteResponse(TaranisBaseModel):
    message: str


class TaskErrorResponse(TaranisBaseModel):
    error: str


class TaskHistoryFilter(TaranisBaseModel):
    model_config = ConfigDict(extra="ignore")

    search: str | None = None
    page: int | None = None
    limit: int | None = None
    sort: str | None = None
    order: str | None = None
    fetch_all: str | None = Field(default=None, description="Skip pagination when the value is true.")

    @model_validator(mode="before")
    @classmethod
    def ignore_paging_when_fetching_all(cls, value: Any) -> Any:
        if isinstance(value, dict) and value.get("fetch_all") == "true":
            return {key: item for key, item in value.items() if key not in ("page", "limit")}
        return value


class UserTask(TaranisBaseModel):
    _core_endpoint = "/tasks/user"
    _model_name = "user_task"
    _pretty_name = "User Task"
    _cache_timeout = 1

    model_config = ConfigDict(extra="ignore")

    id: str
    name: str | None = None
    job_id: str | None = None
    task: str | None = None
    worker_id: str | None = None
    worker_type: str | None = None
    result: UserTaskResult
    status: str
    last_run: TaskTimestamp


class UserTaskList(TaranisBaseModel):
    model_config = ConfigDict(extra="ignore")

    items: list[UserTask] = Field(default_factory=list)
    total_count: int = 0
    live_tasks_available: bool = True


class UserTaskFilter(TaranisBaseModel):
    model_config = ConfigDict(extra="ignore")

    search: str | None = None
    page: int = 1
    limit: int = 20
    order: Literal[
        "worker_type_asc",
        "worker_type_desc",
        "status_asc",
        "status_desc",
        "last_run_asc",
        "last_run_desc",
    ] = "last_run_desc"

    @field_validator("search", mode="before")
    @classmethod
    def normalize_search(cls, value: Any) -> str | None:
        search = str(value or "").strip()
        return search or None

    @field_validator("page", "limit", mode="before")
    @classmethod
    def normalize_positive_int(cls, value: Any, info: ValidationInfo) -> int:
        default = 1 if info.field_name == "page" else 20
        try:
            parsed_value = int(value)
        except (TypeError, ValueError):
            return default
        return parsed_value if parsed_value > 0 else default

    @field_validator("order", mode="before")
    @classmethod
    def normalize_order(cls, value: Any) -> str:
        allowed_orders = {
            "worker_type_asc",
            "worker_type_desc",
            "status_asc",
            "status_desc",
            "last_run_asc",
            "last_run_desc",
        }
        return str(value) if value in allowed_orders else "last_run_desc"


class TaskRun(UserTask):
    _core_endpoint = "/tasks/runs"
    _model_name = "task_run"
    _pretty_name = "Completed Run"

    @field_validator("last_run")
    @classmethod
    def mark_persisted_timestamp_as_utc(cls, value: datetime) -> datetime:
        # Persisted timestamps are UTC even when SQL omits timezone metadata.
        return value.replace(tzinfo=UTC)


class TaskRunFilter(UserTaskFilter):
    status: Literal["SUCCESS", "FAILURE", "WARNING", "NOT_MODIFIED", "PREVIEW"] | None = None
    job_ids: list[str] | None = None

    @field_validator("limit", mode="after")
    @classmethod
    def bound_limit(cls, value: int) -> int:
        return min(value, 100)

    @field_validator("status", mode="before")
    @classmethod
    def normalize_status(cls, value: Any) -> str | None:
        return value if value in {"SUCCESS", "FAILURE", "WARNING", "NOT_MODIFIED", "PREVIEW"} else None


class TaskSubmission(TaranisBaseModel):
    _core_endpoint = "/tasks"
    _model_name = "task_submission"
    _pretty_name = "Task Submission"

    @staticmethod
    def _document_id_alias(schema: dict[str, Any]) -> None:
        schema["properties"]["task_id"] = schema["properties"]["id"].copy()
        schema["required"].remove("id")
        schema["oneOf"] = [{"required": ["id"]}, {"required": ["task_id"]}]

    model_config = ConfigDict(extra="forbid", populate_by_name=True, coerce_numbers_to_str=False, json_schema_extra=_document_id_alias)

    id: str = Field(min_length=1, validation_alias=AliasChoices("id", "task_id"), serialization_alias="id")
    name: str | None = None
    task: str | None = None
    user_id: str | None = None
    worker_id: str | None = None
    worker_type: str | None = None
    result: TaskResult
    status: str = Field(min_length=1)

    @field_validator("id", "status", mode="after")
    @classmethod
    def strip_required_fields(cls, value: str) -> str:
        if stripped := value.strip():
            return stripped
        else:
            raise ValueError("Field cannot be empty")

    @field_validator("task", mode="after")
    @classmethod
    def normalize_task_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("result", mode="before")
    @classmethod
    def ensure_json_serializable_result(cls, value: Any) -> Any:
        if isinstance(value, PydanticBaseModel):
            value = value.model_dump(mode="json", exclude_none=False)
        try:
            json.dumps(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("result must be JSON serializable") from exc
        return value


class TaskHistoryStats(TaranisBaseModel):
    user_id: str | None = None
    worker_id: str | None = None
    worker_type: str | None = None
    last_run: str | None = None
    last_success: str | None = None
    last_run_display: str | None = None
    last_success_display: str | None = None
    successes: int = 0
    warnings: int = 0
    failures: int = 0
    total: int = 0
    success_pct: int = 0
    status_badge: dict[str, str] | None = None


class TaskHistoryTotals(TaranisBaseModel):
    successes: int = 0
    warnings: int = 0
    failures: int = 0
    overall_success_rate: int = 0


class TaskHistoryResponse(TaranisBaseModel):
    _core_endpoint = "/tasks"
    _cache_timeout = 1
    _model_name = "task_history_response"
    _pretty_name = "Task History Response"

    items: list[Task] = Field(default_factory=list)
    total_count: int = 0
    task_stats: dict[str, TaskHistoryStats] = Field(default_factory=dict)
    totals: TaskHistoryTotals = Field(default_factory=TaskHistoryTotals)
