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


# One fixed color per feature in stacking order; readable in light and dark mode.
FEATURE_COLORS = {
    LLM_FEATURES["clustering"]: "#338ced",
    LLM_FEATURES["summarization"]: "#e76624",
    LLM_FEATURES["ner"]: "#00a888",
    LLM_FEATURES["sentiment"]: "#d28e05",
    LLM_FEATURES["classification"]: "#e24d8b",
    LLM_FEATURES["chat"]: "#0aac23",
    LLM_FEATURES["image2text"]: "#9887ef",
}
AXIS_COLOR = "#8b8f97"
GRID_COLOR = "rgba(139, 143, 151, 0.2)"


def _sum(values: list[int | None]) -> int | None:
    """Sum reported counts; None when no value was reported, so missing data never reads as 0."""
    reported = [value for value in values if value is not None]
    return sum(reported) if reported else None


def _uncached_input(bucket: TokenUsageBucket) -> int | None:
    # Cached input is part of input; subtracting keeps the table from counting it twice.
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
    day_labels = {day: f"{day:%b} {day.day}" for day in days}

    df = pd.DataFrame(
        [
            {
                "day": day_labels[bucket.day],
                "feature": LLM_FEATURES.get(bucket.key, bucket.key),
                "tokens": (bucket.input_tokens or 0) + (bucket.output_tokens or 0),
            }
            for bucket in summary.buckets
        ]
    )
    fig = px.bar(
        df,
        x="day",
        y="tokens",
        color="feature",
        color_discrete_map=FEATURE_COLORS,
        category_orders={"day": list(day_labels.values()), "feature": list(FEATURE_COLORS)},
    )
    fig.update_traces(hovertemplate="%{y:,}")
    fig.update_layout(
        height=320,
        margin={"l": 0, "r": 0, "t": 30, "b": 0},
        paper_bgcolor="rgba(0, 0, 0, 0)",
        plot_bgcolor="rgba(0, 0, 0, 0)",
        font={"color": AXIS_COLOR},
        hovermode="x unified",
        legend={"title": None, "orientation": "h", "x": 0, "y": 1.02, "yanchor": "bottom"},
        # The explicit range also shows days without usage.
        xaxis={"title": None, "range": [-0.5, len(days) - 0.5]},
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
