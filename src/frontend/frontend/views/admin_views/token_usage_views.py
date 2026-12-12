from datetime import timedelta
from typing import Any, ClassVar

from flask import abort, render_template
from flask.typing import ResponseReturnValue
from models.dashboard import Dashboard, TokenUsageBucket, TokenUsageSummary
from models.llm import LLM_FEATURES
from pydantic import ValidationError

from frontend.auth import auth_required
from frontend.core_api import CoreApi
from frontend.log import logger
from frontend.views.admin_views.admin_base_view import AdminBaseView


# Fixed colors from the approved mock; readable in light and dark mode.
TOKEN_USAGE_COLORS = {"uncached_input": "#257de0", "cached_input": "#f47230", "output": "#00b894"}
AXIS_COLOR = "#8b8f97"
GRID_COLOR = "rgba(139, 143, 151, 0.2)"


def _sum(values: list[int | None]) -> int | None:
    """Sum reported counts; None when no value was reported, so missing data never reads as 0."""
    reported = [value for value in values if value is not None]
    return sum(reported) if reported else None


def _uncached_input(bucket: TokenUsageBucket) -> int | None:
    # Cached input is part of input; subtracting keeps the stacked bar equal to input + output.
    if bucket.input_tokens is None:
        return None
    return max(bucket.input_tokens - (bucket.cached_input_tokens or 0), 0)


def _format_count(value: int | None) -> str:
    return "–" if value is None else f"{value:,}"


def _format_cost(value: float | None) -> str:
    if value is None:
        return "–"
    if 0 < value < 0.01:
        return "< $0.01"
    return f"${value:,.2f}"


def _bar_dataset(label: str, data: list[int], color: str, rounded: bool = False) -> dict[str, Any]:
    return {
        "label": label,
        "data": data,
        "backgroundColor": color,
        # A transparent top border leaves a small gap between stacked segments.
        "borderColor": "rgba(0, 0, 0, 0)",
        "borderWidth": {"top": 2},
        "borderRadius": {"topLeft": 4, "topRight": 4} if rounded else 0,
        "borderSkipped": "bottom",
        "maxBarThickness": 22,
    }


def build_chart_config(summary: TokenUsageSummary) -> dict[str, Any]:
    days = [summary.start + timedelta(days=offset) for offset in range((summary.end - summary.start).days + 1)]
    totals = {day: {"uncached_input": 0, "cached_input": 0, "output": 0} for day in days}
    for bucket in summary.buckets:
        day_totals = totals[bucket.day]
        day_totals["uncached_input"] += _uncached_input(bucket) or 0
        day_totals["cached_input"] += bucket.cached_input_tokens or 0
        day_totals["output"] += bucket.output_tokens or 0

    return {
        "type": "bar",
        "data": {
            "labels": [f"{day:%b} {day.day}" for day in days],
            "datasets": [
                _bar_dataset("Uncached input", [totals[day]["uncached_input"] for day in days], TOKEN_USAGE_COLORS["uncached_input"]),
                _bar_dataset("Cached input", [totals[day]["cached_input"] for day in days], TOKEN_USAGE_COLORS["cached_input"]),
                _bar_dataset("Output", [totals[day]["output"] for day in days], TOKEN_USAGE_COLORS["output"], rounded=True),
            ],
        },
        "options": {
            "maintainAspectRatio": False,
            "interaction": {"mode": "index", "intersect": False},
            "plugins": {
                "legend": {"position": "top", "align": "start", "labels": {"color": AXIS_COLOR, "boxWidth": 12, "boxHeight": 12}},
            },
            "scales": {
                "x": {"stacked": True, "grid": {"display": False}, "ticks": {"color": AXIS_COLOR, "maxRotation": 0, "autoSkipPadding": 12}},
                "y": {
                    "stacked": True,
                    "beginAtZero": True,
                    "border": {"display": False},
                    "grid": {"color": GRID_COLOR},
                    "ticks": {"color": AXIS_COLOR, "format": {"notation": "compact"}},
                },
            },
        },
    }


def build_feature_rows(summary: TokenUsageSummary) -> list[dict[str, Any]]:
    buckets_by_feature: dict[str, list[TokenUsageBucket]] = {}
    for bucket in summary.buckets:
        buckets_by_feature.setdefault(bucket.key, []).append(bucket)

    rows = []
    for feature, buckets in buckets_by_feature.items():
        input_tokens = _sum([bucket.input_tokens for bucket in buckets])
        output_tokens = _sum([bucket.output_tokens for bucket in buckets])
        costs = [bucket.provider_cost for bucket in buckets if bucket.provider_cost is not None]
        rows.append(
            {
                "feature": LLM_FEATURES.get(feature, feature),
                "total_tokens": (input_tokens or 0) + (output_tokens or 0),
                "uncached_input": _format_count(_sum([_uncached_input(bucket) for bucket in buckets])),
                "cached_input": _format_count(_sum([bucket.cached_input_tokens for bucket in buckets])),
                "output": _format_count(output_tokens),
                "reasoning": _format_count(_sum([bucket.reasoning_tokens for bucket in buckets])),
                "calls": _format_count(sum(bucket.calls for bucket in buckets)),
                "reported_cost": _format_cost(sum(costs) if costs else None),
            }
        )
    return sorted(rows, key=lambda row: row["total_tokens"], reverse=True)


class AdminTokenUsageView(AdminBaseView):
    decorators: ClassVar[list[Any]] = [auth_required("ADMIN_OPERATIONS")]
    model = Dashboard
    icon = "chart-bar"
    htmx_list_template = "admin_token_usage/index.html"
    default_template = "admin_token_usage/index.html"
    base_route = "admin.token_usage"
    _read_only = True
    _index = 62

    @classmethod
    def pretty_name(cls) -> str:
        return "Token usage"

    @classmethod
    def static_view(cls):
        summary = None
        response = CoreApi().api_get("/config/token-usage", params={"group_by": "feature"})
        if response is not None:
            try:
                summary = TokenUsageSummary.model_validate(response)
            except ValidationError:
                logger.exception("Invalid token usage summary from core")

        context: dict[str, Any] = {"unavailable": summary is None, "chart_config": None, "rows": [], "calls_without_usage": 0}
        if summary and summary.buckets:
            context |= {
                "chart_config": build_chart_config(summary),
                "rows": build_feature_rows(summary),
                "calls_without_usage": sum(bucket.calls_without_usage for bucket in summary.buckets),
            }
        return render_template(cls.get_list_template(), **context, **cls._common_context()), 200

    def get(self, **kwargs: Any) -> ResponseReturnValue:
        return self.static_view()

    def post(self, *args: Any, **kwargs: Any) -> ResponseReturnValue:
        return abort(405)

    def put(self, **kwargs: Any) -> ResponseReturnValue:
        return abort(405)

    def delete(self, **kwargs: Any) -> ResponseReturnValue:
        return abort(405)
