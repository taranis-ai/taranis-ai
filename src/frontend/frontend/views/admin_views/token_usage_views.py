from datetime import timedelta
from typing import Any, ClassVar

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from flask import abort, render_template, url_for
from flask.typing import ResponseReturnValue
from models.dashboard import Dashboard, TokenUsageBucket, TokenUsageSummary
from models.llm import LLM_FEATURES
from plotly.offline import get_plotlyjs_version
from pydantic import ValidationError

from frontend.auth import auth_required
from frontend.core_api import CoreApi
from frontend.log import logger
from frontend.views.admin_views.admin_base_view import AdminBaseView


# Fixed colors from the approved mock; readable in light and dark mode.
TOKEN_USAGE_COLORS = {"Uncached input": "#257de0", "Cached input": "#f47230", "Output": "#00b894"}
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


def build_chart_figure(summary: TokenUsageSummary) -> go.Figure:
    days = [summary.start + timedelta(days=offset) for offset in range((summary.end - summary.start).days + 1)]
    totals = {day: {"Uncached input": 0, "Cached input": 0, "Output": 0} for day in days}
    for bucket in summary.buckets:
        day_totals = totals[bucket.day]
        day_totals["Uncached input"] += _uncached_input(bucket) or 0
        day_totals["Cached input"] += bucket.cached_input_tokens or 0
        day_totals["Output"] += bucket.output_tokens or 0

    df = pd.DataFrame([{"day": f"{day:%b} {day.day}", **totals[day]} for day in days])
    fig = px.bar(df, x="day", y=list(TOKEN_USAGE_COLORS), color_discrete_sequence=list(TOKEN_USAGE_COLORS.values()))
    fig.update_layout(
        height=320,
        margin={"l": 0, "r": 0, "t": 30, "b": 0},
        paper_bgcolor="rgba(0, 0, 0, 0)",
        plot_bgcolor="rgba(0, 0, 0, 0)",
        font={"color": AXIS_COLOR},
        hovermode="x unified",
        legend={"title": None, "orientation": "h", "x": 0, "y": 1.02, "yanchor": "bottom"},
        xaxis={"title": None},
        yaxis={"title": None, "gridcolor": GRID_COLOR},
    )
    return fig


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

        context: dict[str, Any] = {"unavailable": summary is None, "chart_html": None, "rows": [], "calls_without_usage": 0}
        if summary and summary.buckets:
            context |= {
                "chart_html": build_chart_figure(summary).to_html(
                    full_html=False, include_plotlyjs=url_for("static", filename=f"vendor/plotly-{get_plotlyjs_version()}.min.js")
                ),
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
