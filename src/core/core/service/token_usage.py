"""Normalize provider usage reports and aggregate stored token usage."""

from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from models.dashboard import TokenUsageBucket, TokenUsageFilter, TokenUsageSummary
from sqlalchemy import and_, case, func, select

from core.managers.db_manager import db
from core.model.token_usage import TokenUsage


# Decisions endpoints report usage with Responses field names.
_USAGE_FIELDS = {
    "chat_completions": ("prompt_tokens", "prompt_tokens_details", "completion_tokens", "completion_tokens_details"),
    "responses": ("input_tokens", "input_tokens_details", "output_tokens", "output_tokens_details"),
}


# Values that do not fit the columns are treated as unreported.
MAX_TOKENS = 2_147_483_647
MAX_COST = Decimal(99_999_999)


def _count(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= MAX_TOKENS else None


def _cost(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        cost = Decimal(str(value))
    except InvalidOperation:
        return None
    return cost if cost.is_finite() and 0 <= cost < MAX_COST else None


def normalize_usage(usage: Any, api_format: str) -> dict[str, Any]:
    """Map a provider usage object to token columns; values the provider did not report stay None, never 0."""
    usage = usage if isinstance(usage, dict) else {}
    if api_format == "embeddings" and "prompt_tokens" in usage:
        api_format = "chat_completions"
    input_key, input_details, output_key, output_details = _USAGE_FIELDS.get(api_format, _USAGE_FIELDS["responses"])
    input_details_value = usage.get(input_details)
    output_details_value = usage.get(output_details)
    return {
        "input_tokens": _count(usage.get(input_key)),
        "cached_input_tokens": _count(input_details_value.get("cached_tokens")) if isinstance(input_details_value, dict) else None,
        "output_tokens": _count(usage.get(output_key)),
        "reasoning_tokens": _count(output_details_value.get("reasoning_tokens")) if isinstance(output_details_value, dict) else None,
        "provider_cost": _cost(usage.get("cost")),
    }


def get_token_usage_summary(filters: TokenUsageFilter) -> dict[str, Any]:
    assert filters.start is not None and filters.end is not None
    day = func.date(TokenUsage.created)
    if filters.group_by == "endpoint":
        # Group by ID so a rename does not split a day; the key shows one of its names.
        key, group_column = func.max(TokenUsage.endpoint_name), TokenUsage.llm_endpoint_id
    else:
        key = group_column = TokenUsage.feature if filters.group_by == "feature" else TokenUsage.model
    statement = (
        select(
            day.label("day"),
            key.label("key"),
            *([TokenUsage.llm_endpoint_id.label("llm_endpoint_id")] if filters.group_by == "endpoint" else []),
            func.sum(TokenUsage.input_tokens).label("input_tokens"),
            func.sum(TokenUsage.cached_input_tokens).label("cached_input_tokens"),
            func.sum(TokenUsage.output_tokens).label("output_tokens"),
            func.sum(TokenUsage.reasoning_tokens).label("reasoning_tokens"),
            func.sum(TokenUsage.provider_cost).label("provider_cost"),
            func.count().label("calls"),
            func.sum(
                case(
                    (
                        and_(
                            TokenUsage.input_tokens.is_(None),
                            TokenUsage.cached_input_tokens.is_(None),
                            TokenUsage.output_tokens.is_(None),
                            TokenUsage.reasoning_tokens.is_(None),
                            TokenUsage.provider_cost.is_(None),
                        ),
                        1,
                    ),
                    else_=0,
                )
            ).label("calls_without_usage"),
        )
        .where(
            TokenUsage.created >= datetime.combine(filters.start, time.min),
            TokenUsage.created < datetime.combine(filters.end + timedelta(days=1), time.min),
        )
        .group_by(day, group_column)
        .order_by(day, key)
    )
    buckets = [TokenUsageBucket.model_validate(row) for row in db.session.execute(statement).mappings()]
    return TokenUsageSummary(start=filters.start, end=filters.end, group_by=filters.group_by, buckets=buckets).model_dump(mode="json")
