import base64
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

import filetype
from flask import render_template, url_for
from flask_babel import format_datetime as babel_format_datetime
from flask_babel import gettext
from heroicons.jinja import heroicon_outline
from jinja2 import pass_context
from markupsafe import Markup, escape
from models.admin import OSINTSource
from models.assess import Story, article_link
from models.types import BOT_TYPES
from models.worker_parameters import get_worker_definition


__all__ = [
    "admin_action",
    "article_link",
    "b64decode",
    "badge_class",
    "badge_label",
    "format_datetime",
    "get_published_dates",
    "get_var",
    "human_readable_trigger",
    "index_by",
    "last_path_segment",
    "normalize_validation_status",
    "render_count",
    "render_icon",
    "render_item_type",
    "render_item_validation_status",
    "render_parameter",
    "render_source_parameter",
    "render_story_count",
    "render_truncated",
    "render_validation_status",
    "render_worker_status",
    "translate_product_message",
]


def N_(message: str) -> str:
    """Mark a Core message for Babel extraction before the request locale is known."""
    return message


_PRODUCT_ACCESS_MESSAGES = {
    N_("Some linked reports are restricted; only title and description can be edited."),
    N_("Some linked reports contain stories you are not allowed to read; only title and description can be edited."),
    N_("Some linked reports or stories are restricted, so the render can't be shown or downloaded."),
    N_("Product details updated. Rendering was skipped because of restricted report content."),
    N_("The last render attempt failed. Check that the template fits the linked reports, then render again."),
}


def translate_product_message(message: str) -> str:
    return gettext(message) if message in _PRODUCT_ACCESS_MESSAGES else message


def badge_class(status: str) -> str:
    """Return the CSS class for a badge based on validation status."""
    if status == "valid":
        return "badge-success"
    if status == "invalid":
        return "badge-error"
    return "badge-neutral"


def badge_label(status: str) -> str:
    """Return the label for a badge based on validation status."""
    if status == "valid":
        return "Valid"
    if status == "invalid":
        return "Invalid"
    return "Unknown"


def normalize_validation_status(status: dict[str, Any] | None) -> str:
    """Normalize to 'valid' | 'invalid' | 'unknown'.
    Expected input: dict with key 'is_valid' or None. Any other type -> 'unknown'.
    """
    if isinstance(status, dict):
        is_valid = status.get("is_valid")
        if is_valid is True:
            return "valid"
        if is_valid is False:
            return "invalid"
    return "unknown"


def parse_interval_trigger(trigger: str) -> str:
    time_part = trigger.split("[")[1].rstrip("]")
    hours, minutes, seconds = map(int, time_part.split(":"))
    parts: list[str] = []
    if hours > 0:
        parts.append(f"{hours} hour{'s' if hours > 1 else ''}")
    if minutes > 0:
        parts.append(f"{minutes} minute{'s' if minutes > 1 else ''}")
    if seconds > 0:
        parts.append(f"{seconds} second{'s' if seconds > 1 else ''}")
    return "every " + ", ".join(parts)


def human_readable_trigger(trigger):
    if trigger and trigger.startswith("interval"):
        return parse_interval_trigger(trigger)

    return trigger


def render_count(item, field: str) -> int:
    """Return the length of a list field, an integer field unchanged, or 0 for anything else."""
    value = getattr(item, field, None)
    if isinstance(value, list):
        return len(value)
    if isinstance(value, int):
        return value
    return 0


def render_story_count(item, field: str) -> Markup | int:
    """Like `render_count`, but a missing count means the user may not see it.

    List cells truncate their content, which clips CSS tooltips, so the browser's native tooltip is used.
    """
    if getattr(item, field, None) is None:
        return Markup(render_template("partials/restricted_story_count.html", native_tooltip=True))
    return render_count(item, field)


def _guess_mime_pure_py(b64: str) -> str:
    raw = base64.b64decode(b64)
    kind = filetype.guess(raw)
    return kind.mime if kind else "application/octet-stream"


def render_icon(item: OSINTSource) -> str:
    if hasattr(item, "icon") and item.icon:
        # TODO: Check if this is safe to render
        _mime = _guess_mime_pure_py(item.icon)
        return Markup(f"<img src='data:{_mime};base64,{item.icon}' height='32px' width='32px'  class='icon' alt='Icon' />")
    if hasattr(item, "type") and item.type:
        if item.type == "rss_collector":
            return heroicon_outline("rss")
        if item.type == "simple_web_collector":
            return heroicon_outline("globe-alt")
        if item.type == "misp_collector":
            return Markup(render_template("partials/misp_logo.html"))
    return heroicon_outline("question-mark-circle")


def render_parameter(item, key):
    if hasattr(item, "parameters") and isinstance(item.parameters, dict):
        return item.parameters.get(key)
    return None


def render_source_parameter(item: OSINTSource) -> str:
    if item.connector_managed:
        return "Taranis AI connector"
    source_parameter = ""
    if hasattr(item, "parameters") and isinstance(item.parameters, dict):
        if item.type in ["rss_collector"]:
            source_parameter = item.parameters.get("FEED_URL", "")
        if item.type == "simple_web_collector":
            source_parameter = item.parameters.get("WEB_URL", "")
        if item.type == "misp_collector":
            source_parameter = item.parameters.get("URL", "")
    return source_parameter


def render_truncated(item, field: str) -> str:
    if hasattr(item, field) and isinstance(getattr(item, field), str):
        value = getattr(item, field)
        return Markup(f"<div class='truncate'>{escape(value)}</div>")
    return Markup("<div class='truncate max-w-[50ch]'>N/A</div>")


def render_item_type(item) -> str:
    if hasattr(item, "type") and item.type:
        if isinstance(item.type, BOT_TYPES):
            return get_worker_definition(item.type.value).name
        return item.type.split("_")[0].capitalize()
    return "Unknown"


def render_datetime(item, field: str) -> str:
    if hasattr(item, field) and getattr(item, field):
        value = getattr(item, field)
        return format_datetime(value)
    return "N/A"


def render_worker_status(item) -> str:
    enabled = item.enabled if hasattr(item, "enabled") else True
    status = item.status if hasattr(item, "status") else None
    return Markup(
        render_template(
            "partials/status_badge.html",
            status=status,
            enabled=enabled,
            endpoint_health=getattr(item, "endpoint_health", None),
            connector_managed=getattr(item, "connector_managed", False),
        )
    )


def last_path_segment(value: str) -> str:
    return value.strip("/").split("/")[-1]


def admin_action(value: str) -> str:
    return url_for("admin_settings.settings_action", action=last_path_segment(value))


def b64decode(value: str) -> str:
    return base64.b64decode(value).decode("utf-8")


def render_validation_status(status: dict[str, Any] | None) -> str:
    """Render validation status badge for a status dict.
    Expected: dict with keys is_valid, error_type?, error_message?; anything else -> Unknown.
    """
    if isinstance(status, dict):
        is_valid = status.get("is_valid")
        error_type = status.get("error_type") or ""
        error_message = status.get("error_message") or ""
        if is_valid is True:
            return Markup('<span class="badge badge-success text-xs">Valid</span>')
        if is_valid is False:
            et = escape(error_type)
            em = escape(error_message)
            tooltip_attr = f'title="{et}: {em}"' if em else f'title="{et}"'
            return Markup(f'<span class="badge badge-error text-xs" {tooltip_attr}>Invalid</span>')
    return Markup('<span class="badge badge-neutral text-xs">Unknown</span>')


def render_item_validation_status(item) -> str:
    """Adapter for table renderers: extract item.validation_status and render."""
    status = None
    if isinstance(item, dict):
        status = item.get("validation_status")
    elif hasattr(item, "validation_status"):
        status = item.validation_status
    return render_validation_status(status)


def format_datetime(value: datetime | str) -> str:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            value = value.replace(tzinfo=UTC)
        return babel_format_datetime(value, format="dd. MMMM y HH:mm")
    return value


def get_published_dates(story: Story) -> dict[str, datetime | None]:
    published: dict[str, datetime | None] = {}
    if not story.news_items:
        return {"earliest": story.created, "latest": story.updated}
    for news_item in story.news_items:
        if published_at := news_item.published or news_item.collected:
            earliest = published.get("earliest")
            latest = published.get("latest")
            if earliest is None or published_at < earliest:
                published["earliest"] = published_at
            if latest is None or published_at > latest:
                published["latest"] = published_at
    return published


def index_by(items: Iterable[Any], attr: str) -> dict[str, Any]:
    return {str(getattr(item, attr)): item for item in items}


@pass_context
def get_var(ctx, name):
    return ctx.get(name)
