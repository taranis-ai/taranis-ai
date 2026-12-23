import base64
import binascii
import datetime
import hashlib
import uuid
from collections import Counter
from collections.abc import Callable
from typing import Any, cast
from urllib.parse import parse_qs, quote, urlencode, urlparse

from flask import Response, abort, after_this_request, flash, json, make_response, redirect, render_template, request, session, url_for
from flask.typing import ResponseReturnValue
from flask_jwt_extended import current_user
from models.assess import (
    ASSESS_FILTER_KEYS,
    ASSESS_FILTER_MULTI_KEYS,
    AssessSearchFilters,
    AssessSource,
    BulkAction,
    Connector,
    FilterLists,
    ManualNewsItem,
    NewsItem,
    Story,
    StoryBookmark,
    StoryUpdatePayload,
    assess_range_bounds,
)
from models.base import TaranisBaseModel
from models.classification import CLASSIFICATION_CATEGORIES
from models.cti import CTIResponse
from models.file_transfer import PART_SIZE, TransferError, UploadSize, is_transfer_id
from models.report import ReportItem
from models.revision_diff import build_story_revision_diff_payload
from models.user import ProfileSettings
from models.worker_parameters import SimpleWebCollectorParameters, normalize_parameter_values
from pydantic import ValidationError
from requests import RequestException, Timeout
from requests import Response as RequestsResponse
from werkzeug.datastructures import FileStorage, ImmutableMultiDict
from werkzeug.exceptions import Forbidden, HTTPException

from frontend.auth import auth_required, update_current_user_cache
from frontend.cache import add_model_to_cache, get_model_from_cache
from frontend.cache_models import CacheObject, PagingData
from frontend.core_api import CoreApi
from frontend.data_persistence import DataPersistenceLayer
from frontend.log import logger
from frontend.utils.form_data_parser import parse_formdata
from frontend.utils.router_helpers import is_htmx_request, parse_paging_data
from frontend.utils.validation_helpers import format_pydantic_errors
from frontend.views.base_view import BaseView
from frontend.views.dashboard_library import assess_pins
from frontend.views.discussion_views import discussion_preview


_quote_via = cast(Any, quote)


ASSESS_SAVED_FILTER_SESSION_KEY = "assess_saved_filter_active"
ASSESS_SAVED_FILTER_NAME_MAX_LENGTH = 80
ASSESS_BOOKMARK_BAR_LIMIT = 6
ASSESS_TIME_PRESETS = {
    "shift": "Today (shift)",
    "week": "This week",
    "month": "This month",
    "24h": "Last 24 hours",
    "last7": "Last 7 days",
    "last30": "Last 30 days",
}


def _time_preset_from_bounds(time_presets: dict[str, str]) -> dict[str, dict[str, str]]:
    """Datetime-local min/max (UTC clock) that keep the From filter inside each preset."""
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    bounds = {}
    for value in time_presets:
        start, end = assess_range_bounds(value, now)
        first_minute = start.replace(second=0, microsecond=0)
        if first_minute < start:  # rolling presets start mid-minute; round up to stay inside Core's interval
            first_minute += datetime.timedelta(minutes=1)
        last_second = f"{end - datetime.timedelta(seconds=1):%Y-%m-%dT%H:%M:%S}" if end else ""
        bounds[value] = {"min": f"{first_minute:%Y-%m-%dT%H:%M}", "max": last_second}
    return bounds


class StoryView(BaseView):
    model = Story
    icon = "newspaper"
    htmx_list_template = "assess/story_table.html"
    htmx_update_template = "assess/story.html"
    edit_template = "assess/story_edit.html"
    default_template = "assess/index.html"

    base_route = "assess.assess"
    edit_route = "assess.story_edit"
    _show_sidebar = True

    @classmethod
    def get_update_template(cls) -> str:
        if request.method == "GET" and request.endpoint == cls.edit_route and is_htmx_request():
            return "assess/story_edit_content.html"
        return super().get_update_template()

    @classmethod
    def _get_bookmark_bar_collections(cls) -> CacheObject[StoryBookmark]:
        try:
            paging_data = PagingData(
                limit=ASSESS_BOOKMARK_BAR_LIMIT,
                order="position_asc",
                query_params={"limit": str(ASSESS_BOOKMARK_BAR_LIMIT), "order": "position_asc"},
            )
            return DataPersistenceLayer().get_objects(StoryBookmark, paging_data)
        except ValidationError as exc:
            logger.exception(format_pydantic_errors(exc, StoryBookmark))
        except HTTPException:
            raise
        except ValueError as exc:
            logger.exception(f"Failed to load bookmark collections for assess bar: {exc}")
        except Exception as exc:
            logger.exception(f"Unexpected bookmark bar load error: {exc}")
            return CacheObject([], limit=ASSESS_BOOKMARK_BAR_LIMIT)
        return CacheObject([], limit=ASSESS_BOOKMARK_BAR_LIMIT)

    @classmethod
    def get_extra_context(cls, base_context: dict[str, Any]) -> dict[str, Any]:
        filter_lists = cls.get_filter_lists()
        base_context["filter_lists"] = filter_lists
        base_context["classification_categories"] = CLASSIFICATION_CATEGORIES
        tag_request_args = request.args.to_dict(flat=False)
        if request.method != "GET" and cls._get_current_url_path() == url_for("assess.assess"):
            tag_request_args = parse_qs(urlparse(request.headers["HX-Current-URL"]).query)
        base_context["active_tag_filters"] = tag_request_args.get("tags", [])
        assess_request_args: dict[str, list[str]] = {}
        if request.endpoint == "assess.assess" or cls._get_current_url_path() == url_for("assess.assess"):
            assess_request_args = cls._get_assess_request_params(tag_request_args)
            base_context["assess_request_args"] = assess_request_args
            filters_url = (
                cls._build_assess_filters_url(assess_request_args) if assess_request_args else url_for("assess.assess", reset="true")
            )
            base_context["assess_return_url"] = (
                filters_url if request.endpoint == "assess.assess" else cls._get_assess_return_url() or filters_url
            )
        else:
            base_context["assess_return_url"] = cls._get_assess_return_url()
        if request.headers.get("HX-Target", "").split("#")[-1] != "story-list":
            base_context["bookmark_collections"] = cls._get_bookmark_bar_collections()
        base_context["assess_bookmark_bar_limit"] = ASSESS_BOOKMARK_BAR_LIMIT
        base_context["source_filter_select"] = cls._build_source_filter_select(filter_lists, assess_request_args)
        base_context["language_filter_select"] = cls._build_language_filter_select(filter_lists, assess_request_args)
        time_presets = dict(ASSESS_TIME_PRESETS)
        current_range = next(iter(assess_request_args.get("range", [])), "")
        if current_range == "day":
            time_presets["day"] = "Since yesterday"
        elif current_range.startswith("last") and current_range[4:].isdigit():
            days = int(current_range[4:])
            time_presets[current_range] = f"Last {days} {'day' if days == 1 else 'days'}"
        base_context["time_presets"] = time_presets
        base_context["time_preset_from_bounds"] = _time_preset_from_bounds(time_presets)
        chips = []
        labels = {
            "search": "Search",
            "range": "Time",
            "timefrom": "From",
            "timeto": "To",
            "read": "Read",
            "important": "Important",
            "in_report": "In reports",
            "relevant": "Relevant",
            "changed_by": "Changed by",
            "classification": "Classification",
            "tags": "Tag",
            "source": "Source",
            "group": "Group",
            "language": "Language",
        }
        names = {source.id: source.name for source in filter_lists.sources}
        names.update({cls._get_group_field(group, "id"): cls._get_group_field(group, "name") for group in filter_lists.groups})
        choices = {"true": "Yes", "false": "No", "me": "Me", **time_presets}
        for key, values in assess_request_args.items():
            if key not in labels:
                continue
            for value in values:
                if not value:
                    continue
                remaining = {name: list(items) for name, items in assess_request_args.items() if name not in {"page", "offset"}}
                remaining[key] = [item for item in values if item != value]
                remaining = {name: items for name, items in remaining.items() if items}
                label = (
                    choices.get(value, value)
                    if key in {"read", "important", "in_report", "relevant", "range", "changed_by"}
                    else names.get(value, value)
                )
                chips.append(
                    {
                        "label": f"{labels[key]}: {label}",
                        "url": cls._build_assess_filters_url(remaining) if remaining else url_for("assess.assess", reset="true"),
                    }
                )
        base_context["active_filters"] = chips
        if stories := base_context.get("stories"):
            enhanced_stories = cls._get_enhanced_stories(stories, list(base_context["filter_lists"].sources))
            base_context["story_ids"] = [story.id for story in enhanced_stories if getattr(story, "id", None)]
            base_context["stories"] = enhanced_stories
        return base_context

    @staticmethod
    def _get_assess_return_url() -> str | None:
        assess_path = url_for("assess.assess")
        try:
            current_url = urlparse(request.headers.get("HX-Current-URL", ""))
            candidate = request.args.get("assess_url", "") or parse_qs(current_url.query).get("assess_url", [""])[0]
            if not candidate and current_url.path == assess_path:
                candidate = f"{assess_path}?{current_url.query}"
            parsed = urlparse(candidate)
        except ValueError:
            return None
        if candidate.startswith("/") and not parsed.scheme and not parsed.netloc and parsed.path == assess_path:
            query = urlencode(parse_qs(parsed.query), doseq=True)
            return f"{assess_path}?{query}" if query else assess_path
        return None

    @classmethod
    def model_plural_name(cls) -> str:
        return "stories"

    @classmethod
    def get_sidebar_template(cls) -> str:
        return "assess/sidebar/sidebar.html"

    @staticmethod
    def _get_enhanced_stories(stories: CacheObject[Story], sources: list[AssessSource]) -> CacheObject[Story]:
        source_dict = {source.id: source for source in sources if source.id}
        return CacheObject(
            [StoryView._enhance_story_with_details(story, source_dict) for story in stories.items],
            total_count=stories.total_count,
        )

    @staticmethod
    def _enhance_story_with_details(story: Story, sources: dict[str, Any]) -> Story:
        if not story.news_items:
            return story
        # The list and detail contexts share the same Story. Keep display fields in its Pydantic extras.
        details = story.model_extra
        assert details is not None
        source_ids = [item.osint_source_id for item in story.news_items if item.osint_source_id in sources]
        details["source_names"] = {source_id: sources[source_id].name for source_id in source_ids}
        if len(story.news_items) > 5:
            source_ids = [source_id for source_id, _ in Counter(source_ids).most_common(5)]
        else:
            source_ids = list(dict.fromkeys(source_ids))
        details["source_infos"] = [sources[source_id] for source_id in source_ids]
        assess_url = None if request.endpoint == "assess.assess" and request.method == "GET" else StoryView._get_assess_return_url()
        filter_params = parse_qs(urlparse(assess_url).query) if assess_url else request.args.to_dict(flat=False)
        filter_params = {key: values for key, values in filter_params.items() if key in ASSESS_FILTER_KEYS | {"order", "limit"}}
        details["source_filter_urls"] = {
            source_id: StoryView._build_assess_filters_url(
                {**filter_params, "source": list(dict.fromkeys([*filter_params.get("source", []), source_id]))}
            )
            for source_id in source_ids
        }
        try:
            details["source_domain"] = urlparse(story.links[0]).hostname if story.links else ""
        except ValueError:
            details["source_domain"] = ""
        details["summary_content"] = story.summary or story.news_items[0].content
        return story

    @staticmethod
    def get_filter_lists() -> FilterLists:
        username = getattr(current_user, "username", getattr(current_user, "id", "anonymous"))
        request_lists = request.environ.setdefault("taranis.assess_filter_lists", {})
        if username in request_lists:
            return request_lists[username]
        if filter_lists := get_model_from_cache(FilterLists._model_name, "", username):
            result = FilterLists(**filter_lists)
        elif filter_lists_content := CoreApi().get_filter_lists():
            filter_lists = FilterLists(**filter_lists_content)
            add_model_to_cache(filter_lists, "", username)
            result = filter_lists
        else:
            result = FilterLists(tags=[], sources=[], groups=[])
        request_lists[username] = result
        return result

    @staticmethod
    def _filter_token_item(value: str, label: str, name: str, group: str | None = None) -> dict[str, str]:
        item = {"value": value, "label": label, "name": name}
        if group:
            item["group"] = group
        return item

    @staticmethod
    def _get_group_field(group: Any, field: str) -> str:
        value = group.get(field) if isinstance(group, dict) else getattr(group, field, None)
        return str(value) if value not in (None, "") else ""

    @classmethod
    def _build_source_filter_select(cls, filter_lists: FilterLists, request_args: dict[str, list[str]]) -> dict[str, list[dict[str, str]]]:
        selected_sources = request_args.get("source", [])
        selected_groups = request_args.get("group", [])
        selected_source_ids = set(selected_sources)
        selected_group_ids = set(selected_groups)
        source_ids: set[str] = set()
        group_ids: set[str] = set()
        options: list[dict[str, str]] = []
        selected_items: list[dict[str, str]] = []

        for source in filter_lists.sources:
            source_id = str(source.id) if source.id else ""
            if not source_id:
                continue
            source_ids.add(source_id)
            option = cls._filter_token_item(source_id, source.name, "source", "Source")
            options.append(option)
            if source_id in selected_source_ids:
                selected_items.append(option)

        for group in filter_lists.groups:
            group_id = cls._get_group_field(group, "id")
            if not group_id:
                continue
            group_ids.add(group_id)
            group_name = cls._get_group_field(group, "name") or group_id
            option = cls._filter_token_item(group_id, group_name, "group", "Group")
            options.append(option)
            if group_id in selected_group_ids:
                selected_items.append(option)

        selected_items.extend(
            cls._filter_token_item(source_id, source_id, "source", "Source") for source_id in selected_sources if source_id not in source_ids
        )
        selected_items.extend(
            cls._filter_token_item(group_id, group_id, "group", "Group") for group_id in selected_groups if group_id not in group_ids
        )

        return {"options": options, "selected_items": selected_items}

    @classmethod
    def _build_language_filter_select(cls, filter_lists: FilterLists, request_args: dict[str, list[str]]) -> dict[str, list[dict[str, str]]]:
        selected_languages = request_args.get("language", [])
        available_languages = [str(language) for language in (filter_lists.languages or []) if language not in (None, "")]
        available_language_ids = set(available_languages)
        selected_language_ids = set(selected_languages)
        options: list[dict[str, str]] = []
        selected_items: list[dict[str, str]] = []

        for language in available_languages:
            option = cls._filter_token_item(language, language.upper(), "language")
            options.append(option)
            if language in selected_language_ids:
                selected_items.append(option)

        selected_items.extend(
            cls._filter_token_item(language, language.upper(), "language")
            for language in selected_languages
            if language not in available_language_ids
        )

        return {"options": options, "selected_items": selected_items}

    @staticmethod
    def _normalize_assess_filter_values(values: Any) -> list[str]:
        if values in (None, ""):
            return []
        if isinstance(values, (list, tuple, set)):
            return [str(value) for value in values if value not in (None, "")]
        return [str(values)]

    @classmethod
    def _normalize_assess_filter_payload(cls, filters: dict[str, Any]) -> dict[str, Any]:
        normalized: dict[str, str | list[str]] = {}
        for key, values in filters.items():
            if key not in ASSESS_FILTER_KEYS:
                continue
            normalized_values = cls._normalize_assess_filter_values(values)
            if not normalized_values:
                continue
            if key in ASSESS_FILTER_MULTI_KEYS:
                normalized[key] = normalized_values
            else:
                normalized[key] = normalized_values[0]
        try:
            return AssessSearchFilters.model_validate(normalized).to_query_params()
        except ValidationError:
            return {}

    @classmethod
    def _filter_payload_to_request_params(cls, filters: dict[str, Any]) -> dict[str, list[str]]:
        params: dict[str, list[str]] = {}
        for key, value in cls._normalize_assess_filter_payload(filters).items():
            values = [str(item) for item in value if item not in (None, "")] if isinstance(value, list) else [str(value)]
            if values:
                params[key] = values
        return params

    @classmethod
    def _assess_filter_key(cls, filters: dict[str, Any]) -> tuple[tuple[str, str | tuple[str, ...]], ...]:
        return tuple(
            (key, tuple(sorted(value)) if isinstance(value, list) else str(value))
            for key, value in sorted(cls._normalize_assess_filter_payload(filters).items())
        )

    @classmethod
    def _find_duplicate_saved_filter(
        cls, saved_filters: list[dict[str, Any]], filters: dict[str, Any], exclude_id: str | None = None
    ) -> dict[str, Any] | None:
        filter_key = cls._assess_filter_key(filters)
        return next(
            (
                saved_filter
                for saved_filter in saved_filters
                if saved_filter["id"] != exclude_id and cls._assess_filter_key(saved_filter["filters"]) == filter_key
            ),
            None,
        )

    @classmethod
    def _get_saved_assess_filters(cls) -> list[dict[str, Any]]:
        profile = getattr(current_user, "profile", None)
        raw_filters = getattr(profile, "assess_saved_filters", None) if profile is not None else None
        if not isinstance(raw_filters, list):
            return []

        saved_filters: list[dict[str, Any]] = []
        default_seen = False
        for raw_filter in raw_filters:
            if not hasattr(raw_filter, "model_dump"):
                continue
            saved_filter = raw_filter.model_dump(mode="json")

            filter_id = str(saved_filter.get("id") or "").strip()
            name = str(saved_filter.get("name") or "").strip()
            filters = saved_filter.get("filters")
            if not filter_id or not name or not isinstance(filters, dict):
                continue
            normalized_filters = cls._normalize_assess_filter_payload(filters)
            if not normalized_filters:
                continue
            is_default = bool(saved_filter.get("is_default")) and not default_seen
            default_seen = default_seen or is_default
            saved_filters.append({"id": filter_id, "name": name, "filters": normalized_filters, "is_default": is_default})
        return saved_filters

    @classmethod
    def _get_default_assess_saved_filter_params(cls) -> dict[str, list[str]]:
        default_filter = next((saved_filter for saved_filter in cls._get_saved_assess_filters() if saved_filter["is_default"]), None)
        if not default_filter:
            return {}
        return cls._filter_payload_to_request_params(default_filter["filters"])

    @classmethod
    def _get_saved_filters_dialog_context(cls, saved_filters: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        saved_filters = saved_filters if saved_filters is not None else cls._get_saved_assess_filters()
        return {
            "saved_filters": cls.get_saved_filter_links(saved_filters),
            "pins": assess_pins("search"),
            "has_current_filters": bool(cls._extract_assess_filters_from_request()),
            "assess_saved_filter_name_max_length": ASSESS_SAVED_FILTER_NAME_MAX_LENGTH,
        }

    @classmethod
    def get_saved_filter_links(cls, saved_filters: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        saved_filters = saved_filters if saved_filters is not None else cls._get_saved_assess_filters()
        return [
            {
                **saved_filter,
                "url": cls._build_assess_filters_url(cls._filter_payload_to_request_params(saved_filter["filters"])),
            }
            for saved_filter in saved_filters
        ]

    @classmethod
    def _get_assess_request_params(cls, request_params: dict[str, list[str]] | None = None) -> dict[str, list[str]]:
        params = {
            key: [value for value in values if value not in (None, "")]
            for key, values in (request_params or request.args.to_dict(flat=False)).items()
            if key in ASSESS_FILTER_KEYS | {"page", "offset", "limit", "order", "reset", "exclude_attr"}
        }
        has_reset = "reset" in params
        params.pop("reset", None)
        if has_reset:
            session.pop(ASSESS_SAVED_FILTER_SESSION_KEY, None)
            return {}

        if not params:
            saved_defaults = cls._get_default_assess_saved_filter_params()
            if saved_defaults and not is_htmx_request():
                session[ASSESS_SAVED_FILTER_SESSION_KEY] = True
                return {key: values[:] for key, values in saved_defaults.items()}

            if request.method == "GET" and is_htmx_request():
                session.pop(ASSESS_SAVED_FILTER_SESSION_KEY, None)
            elif request.method == "POST" and session.get(ASSESS_SAVED_FILTER_SESSION_KEY) and saved_defaults:
                return {key: values[:] for key, values in saved_defaults.items()}
            return {}

        if request.method == "GET" and is_htmx_request() and not set(params).intersection(ASSESS_FILTER_KEYS):
            session.pop(ASSESS_SAVED_FILTER_SESSION_KEY, None)
            return params

        return params

    @classmethod
    def _extract_assess_filters_from_request(cls) -> dict[str, Any]:
        filters: dict[str, Any] = {}
        request_values = request.form if request.method != "GET" else request.args
        for key in ASSESS_FILTER_MULTI_KEYS:
            values = [value for value in request_values.getlist(key) if value not in (None, "")]
            if values:
                filters[key] = values
        for key in ASSESS_FILTER_KEYS - ASSESS_FILTER_MULTI_KEYS:
            value = request_values.get(key, "")
            if value not in ("", None):
                filters[key] = value
        return cls._normalize_assess_filter_payload(filters)

    @classmethod
    def _build_assess_filters_url(cls, request_params: dict[str, list[str]]) -> str:
        query_string = urlencode(request_params, doseq=True)
        base_url = cls.get_base_route()
        return f"{base_url}?{query_string}" if query_string else base_url

    @classmethod
    def _build_assess_selection_key(cls, request_params: dict[str, list[str]]) -> str:
        selection_params = {key: values[:] for key, values in sorted(request_params.items()) if key not in {"offset", "page"} and values}
        return urlencode(selection_params, doseq=True)

    @classmethod
    def default_share_story_link(cls) -> str:
        return f"mailto:?{urlencode({'subject': 'sharing stories from taranis ai'}, quote_via=_quote_via)}"

    @classmethod
    @auth_required()
    def get_sharing_dialog(cls) -> str:
        story_ids = request.args.getlist("story_ids")
        if not story_ids and (story_id := request.args.get("story_id", "")):
            story_ids = [story_id]

        connectors = []
        mail_sharing_link = cls.default_share_story_link()
        try:
            mail_sharing_link = cls.share_story_link(story_ids)
            connectors = DataPersistenceLayer().get_objects(Connector)
        except HTTPException as exc:
            logger.warning(f"Failed to enrich share dialog: {exc}")
        except Exception as exc:
            logger.warning(f"Failed to enrich share dialog: {exc}")
        context: dict[str, Any] = {
            "connectors": connectors,
            "story_ids": story_ids,
            "mail_sharing_link": mail_sharing_link,
        }
        if not is_htmx_request():
            context |= cls._common_context()
            context["_show_sidebar"] = False
            return render_template("assess/story_share.html", **context)

        return render_template("assess/story_sharing_dialog.html", **context)

    @classmethod
    @auth_required()
    def submit_sharing_dialog(cls) -> ResponseReturnValue:
        story_ids = request.form.getlist("story_ids")
        if not story_ids:
            return make_response(cls.render_response_notification({"error": "No stories selected for sharing."}), 400)

        logger.debug(f"Submitting sharing dialog for story {story_ids} - {request.form}")
        connector_id = request.form.get("connector", "")
        if not connector_id:
            if not is_htmx_request():
                cls.add_flash_notification({"error": "No connector selected for sharing."})
                return cls.redirect_htmx(url_for("assess.share_story", story_ids=story_ids))
            return make_response(cls.render_response_notification({"error": "No connector selected for sharing."}), 400)

        try:
            core_response = CoreApi().api_post(f"/assess/story/{connector_id}/share", json_data={"story_ids": story_ids})
            notification_html = cls.get_notification_from_response(core_response)
            status_code = getattr(core_response, "status_code", 500) or 500
        except HTTPException:
            raise
        except Exception:
            logger.exception("Failed to share stories with connector.")
            if not is_htmx_request():
                cls.add_flash_notification({"error": "Failed to share stories with connector."})
                return cls.redirect_htmx(url_for("assess.story", story_id=story_ids[0]))
            return make_response(cls.render_response_notification({"error": "Failed to share stories with connector."}), 500)

        if not is_htmx_request():
            cls.add_flash_notification(core_response)
            return cls.redirect_htmx(url_for("assess.story", story_id=story_ids[0]))

        return make_response(notification_html, status_code)

    @classmethod
    def share_story_link(cls, story_ids: list[str]) -> str:
        stories: list[Story] = []
        for story_id in story_ids:
            try:
                story = DataPersistenceLayer().get_object(Story, story_id)
            except HTTPException as exc:
                logger.warning(f"Failed to load story {story_id} for sharing link: {exc}")
                continue
            except Exception as exc:
                logger.warning(f"Failed to load story {story_id} for sharing link: {exc}")
                continue
            if story is not None:
                stories.append(story)

        subject = "sharing stories from taranis ai"
        if len(stories) == 1:
            subject = stories[0].title or subject

        body_lines: list[str] = []
        for story in stories:
            title = story.title or f"Story {story.id}"
            if story.links is not None:
                links = [f" - {link}\n" for link in story.links]
                body_lines.append(f"{title}:\n{''.join(links)}")
        body = "\n\n".join(body_lines).strip()

        params: dict[str, str] = {"subject": subject}
        if body:
            params["body"] = body

        return f"mailto:?{urlencode(params, quote_via=_quote_via)}"

    @classmethod
    @auth_required()
    def get_report_dialog(cls) -> tuple[str, int]:
        story_ids = request.args.getlist("story_ids")
        bookmark_id = cls._get_bookmark_id()
        logger.debug(f"Opening report dialog for stories {story_ids}")
        page = max(1, request.args.get("page", 1, type=int))
        limit = 20
        paging = PagingData(
            page=page,
            limit=limit,
            query_params={"page": str(page), "limit": str(limit), "search": request.args.get("search", "").strip()},
        )
        try:
            reports = DataPersistenceLayer().get_objects(ReportItem, paging)
        except ValueError:
            logger.exception("Failed to load reports for story assignment")
            if is_htmx_request() and request.headers.get("HX-Target", "").split("#")[-1] != "story-report-results":
                return cls.render_response_notification({"error": "Unable to load reports. Please try again."}), 502
            reports = None
        status = 200 if reports is not None else 502
        context: dict[str, Any] = {"reports": reports, "story_ids": story_ids, "bookmark_id": bookmark_id}
        if not is_htmx_request():
            context |= cls._common_context()
            context["_show_sidebar"] = False
            return render_template("assess/story_report.html", **context), status

        return render_template("assess/story_report_dialog.html", target=cls._get_story_action_target(story_ids), **context), status

    @classmethod
    @auth_required()
    def submit_report_dialog(cls) -> ResponseReturnValue:
        story_ids = request.form.getlist("story_ids")
        report_id = request.form.get("report", "")
        if not story_ids or not report_id:
            error = {"error": "No stories selected for reporting." if not story_ids else "No report selected."}
            if not is_htmx_request():
                cls.add_flash_notification(error)
                if story_ids:
                    return cls.redirect_htmx(url_for("assess.report_story", story_ids=story_ids, bookmark_id=cls._get_bookmark_id() or None))
                return cls.redirect_htmx(url_for("assess.assess"))
            return make_response(cls.render_response_notification(error), 400)

        response = CoreApi().api_post(f"/analyze/report-items/{report_id}/stories", json_data=story_ids)
        notification_html = cls.get_notification_from_response(response)
        if not is_htmx_request():
            cls.add_flash_notification(response)
            if bookmark_id := cls._get_bookmark_id():
                return cls.redirect_htmx(url_for("assess.bookmark", bookmark_id=bookmark_id))
            return cls.redirect_htmx(url_for("assess.story", story_id=story_ids[0]))

        if not response.ok:
            return make_response(notification_html, response.status_code or 500)

        if cls._get_bookmark_id() or StoryView._get_current_url_path() == url_for("assess.assess"):
            return cls.rerender_list(notification=notification_html)
        content = cls._get_action_response_content(story_ids[0])
        return make_response(notification_html + content, 200)

    @classmethod
    @auth_required()
    def get_cluster_dialog(cls) -> tuple[str, int]:
        story_ids = request.args.getlist("story_ids")
        bookmark_id = cls._get_bookmark_id()
        logger.debug(f"Opening cluster dialog for stories {story_ids}")
        retry = request.args.get("retry") == "1"
        persistence = DataPersistenceLayer()
        stories = [persistence.get_object(Story, sid, use_cache=not retry) for sid in story_ids]
        if not retry:
            stories.sort(key=lambda story: len(story.news_items or []) if story else 0, reverse=True)
        if not is_htmx_request():
            context = cls._common_context()
            context.update(_show_sidebar=False, stories=stories, bookmark_id=bookmark_id)
            return render_template("assess/story_grouping.html", **context), 200
        target = cls._get_story_action_target(story_ids)
        return render_template("assess/story_grouping_dialog.html", stories=stories, target=target, bookmark_id=bookmark_id), 200

    @classmethod
    def _cluster_error(cls, story_ids: list[str], error: dict, status: int) -> ResponseReturnValue:
        if is_htmx_request():
            return make_response(cls.render_response_notification(error), status)
        cls.add_flash_notification(error)
        return redirect(url_for("assess.cluster_story", story_ids=story_ids, bookmark_id=cls._get_bookmark_id() or None, retry=1))

    @classmethod
    @auth_required()
    def submit_cluster_dialog(cls) -> ResponseReturnValue:
        story_ids = request.form.getlist("story_ids")
        open_primary_story = request.form.get("open_primary") == "true"
        if len(story_ids) < 2:
            return cls._cluster_error(story_ids, {"error": "At least two stories must be selected for clustering."}, 400)
        logger.debug(f"Clustering {story_ids[1:]} into {story_ids[0]}")
        try:
            reviewed = [
                {"id": sid, "revision": int(request.form[f"revision-{sid}"]), "revision_id": request.form[f"revision-id-{sid}"]}
                for sid in story_ids
            ]
        except KeyError, ValueError:
            return cls._cluster_error(story_ids, {"error": "Review the selected stories before grouping."}, 400)
        try:
            response = CoreApi().api_post("/assess/stories/group", json_data={"stories": reviewed})
        except RequestException:
            logger.exception("Unable to group stories")
            return cls._cluster_error(story_ids, {"error": "Unable to group stories. Check the selection and try again."}, 503)
        if not response.ok:
            error = cls._response_payload(response) or {"error": "Unable to group stories."}
            return cls._cluster_error(story_ids, error, response.status_code or 500)

        if open_primary_story or not is_htmx_request():
            primary_story_id = story_ids[0]
            cls.add_flash_notification(response)
            return cls.redirect_htmx(url_for("assess.story", story_id=primary_story_id))

        return cls.rerender_list(notification=cls.get_notification_from_response(response))

    @classmethod
    @auth_required()
    def get_search_dialog(cls) -> tuple[str, int]:
        current_search = request.args.get("search", "")
        return render_template("assess/sidebar/search_dialog.html", current_search=current_search), 200

    @classmethod
    @auth_required()
    def get_saved_filters_dialog(cls) -> tuple[str, int]:
        return cls._render_saved_filters_dialog()

    @classmethod
    def _render_saved_filters_dialog(
        cls,
        notification: dict[str, Any] | None = None,
        status: int = 200,
        saved_filters: list[dict[str, Any]] | None = None,
    ) -> tuple[str, int]:
        context = cls._get_saved_filters_dialog_context(saved_filters)
        if notification:
            context["notification"] = notification
        return render_template("assess/sidebar/saved_filters_dialog.html", **context), status

    @classmethod
    def _saved_filters_profile_payload(cls, saved_filters: list[dict[str, Any]]) -> dict[str, Any]:
        default_seen = False
        normalized_filters = []
        for saved_filter in saved_filters:
            filters = saved_filter.get("filters")
            if not isinstance(filters, dict):
                continue
            normalized = cls._normalize_assess_filter_payload(filters)
            if not normalized:
                continue
            is_default = bool(saved_filter.get("is_default")) and not default_seen
            default_seen = default_seen or is_default
            normalized_filters.append(
                {
                    "id": str(saved_filter.get("id") or uuid.uuid7()),
                    "name": str(saved_filter.get("name") or "").strip(),
                    "filters": normalized,
                    "is_default": is_default,
                }
            )
        return {"assess_saved_filters": [saved_filter for saved_filter in normalized_filters if saved_filter["name"]]}

    @classmethod
    def _update_saved_filters_profile(cls, saved_filters: list[dict[str, Any]]) -> RequestsResponse:
        response = CoreApi().update_user_profile(cls._saved_filters_profile_payload(saved_filters))
        if getattr(response, "ok", False):
            update_current_user_cache()
        return response

    @classmethod
    def _render_saved_filters_mutation_response(
        cls, response: RequestsResponse, success_message: str, saved_filters: list[dict[str, Any]]
    ) -> tuple[str, int]:
        if getattr(response, "ok", False):
            return cls._render_saved_filters_dialog({"message": success_message}, saved_filters=saved_filters)

        payload = None
        try:
            if response and response.content:
                payload = response.json()
        except Exception:
            payload = None

        if isinstance(payload, dict):
            notification = cls.get_notification_from_dict(payload)
        else:
            notification = {"message": "No response from core API", "error": True}

        return cls._render_saved_filters_dialog(
            notification=notification,
            status=getattr(response, "status_code", 500) or 500,
            saved_filters=saved_filters,
        )

    @classmethod
    @auth_required()
    def save_saved_filter(cls):
        try:
            name = request.form.get("name", "").strip()
            if not name:
                return cls._render_saved_filters_dialog({"message": "Saved filter name is required.", "error": True}, 400)
            if len(name) > ASSESS_SAVED_FILTER_NAME_MAX_LENGTH:
                return cls._render_saved_filters_dialog({"message": "Saved filter name must be 80 characters or fewer.", "error": True}, 400)

            filters = cls._extract_assess_filters_from_request()
            if not filters:
                return cls._render_saved_filters_dialog({"message": "Choose at least one filter before saving.", "error": True}, 400)

            saved_filters = cls._get_saved_assess_filters()
            make_default = request.form.get("is_default") == "true"
            matching_filter = next((saved_filter for saved_filter in saved_filters if saved_filter["name"].lower() == name.lower()), None)
            duplicate_filter = cls._find_duplicate_saved_filter(
                saved_filters, filters, exclude_id=matching_filter["id"] if matching_filter else None
            )
            if duplicate_filter:
                return cls._render_saved_filters_dialog(
                    {"message": f"These filters are already saved as {duplicate_filter['name']}.", "error": True},
                    400,
                    saved_filters=saved_filters,
                )

            if matching_filter:
                matching_filter["name"] = name
                matching_filter["filters"] = filters
                matching_filter["is_default"] = make_default or matching_filter["is_default"]
                message = "Assess filter updated."
            else:
                saved_filters.append({"id": str(uuid.uuid7()), "name": name, "filters": filters, "is_default": make_default})
                message = "Assess filter saved."

            if make_default:
                default_id = matching_filter["id"] if matching_filter else saved_filters[-1]["id"]
                for saved_filter in saved_filters:
                    saved_filter["is_default"] = saved_filter["id"] == default_id

            response = cls._update_saved_filters_profile(saved_filters)
            if getattr(response, "ok", False):
                session[ASSESS_SAVED_FILTER_SESSION_KEY] = any(saved_filter["is_default"] for saved_filter in saved_filters)
            return cls._render_saved_filters_mutation_response(response, message, saved_filters)
        except HTTPException:
            raise
        except Exception:
            logger.exception("Failed to save assess filter.")
            return cls._render_saved_filters_dialog({"message": "Failed to save assess filter.", "error": True}, 500)

    @classmethod
    @auth_required()
    def set_saved_filter_default(cls, filter_id: str):
        saved_filters = cls._get_saved_assess_filters()
        default_filter = next((saved_filter for saved_filter in saved_filters if saved_filter["id"] == filter_id), None)
        if not default_filter:
            return cls._render_saved_filters_dialog({"message": "Saved filter not found.", "error": True}, 404)

        clear_default = request.form.get("clear_default") == "true"
        for saved_filter in saved_filters:
            saved_filter["is_default"] = False if clear_default else saved_filter["id"] == filter_id

        response = cls._update_saved_filters_profile(saved_filters)
        if getattr(response, "ok", False):
            session[ASSESS_SAVED_FILTER_SESSION_KEY] = not clear_default
        message = "Assess default cleared." if clear_default else "Assess default saved."
        return cls._render_saved_filters_mutation_response(response, message, saved_filters)

    @classmethod
    @auth_required()
    def delete_saved_filter(cls, filter_id: str):
        saved_filters = cls._get_saved_assess_filters()
        filtered_saved_filters = [saved_filter for saved_filter in saved_filters if saved_filter["id"] != filter_id]
        if len(filtered_saved_filters) == len(saved_filters):
            return cls._render_saved_filters_dialog({"message": "Saved filter not found.", "error": True}, 404)

        response = cls._update_saved_filters_profile(filtered_saved_filters)
        if getattr(response, "ok", False):
            session[ASSESS_SAVED_FILTER_SESSION_KEY] = any(saved_filter["is_default"] for saved_filter in filtered_saved_filters)
        return cls._render_saved_filters_mutation_response(response, "Assess filter deleted.", filtered_saved_filters)

    @classmethod
    @auth_required()
    def submit_search_dialog(cls) -> ResponseReturnValue:
        return cls.submit_cluster_dialog()

    @classmethod
    @auth_required()
    def bulk_action(cls):
        try:
            payload: dict[str, Any] = {request.form.get("action", ""): request.form.get("value")}
            story_action = StoryUpdatePayload(**payload)
            bulk_action = BulkAction(payload=story_action, story_ids=request.form.getlist("story_ids"))
        except ValidationError:
            logger.debug("No story IDs supplied for bulk update. Returning current story list.")
            return cls.rerender_list(notification=cls.render_response_notification({"error": "No stories selected for bulk action."}))
        response = CoreApi().api_post("/assess/stories/bulk_action", json_data=bulk_action.model_dump(mode="json"))
        if not response.ok:
            return cls.get_notification_from_response(response, oob=False), response.status_code
        return cls.rerender_list(notification=cls.get_notification_from_response(response))

    @classmethod
    def _build_pagination_context(
        cls,
        stories: CacheObject[Any] | None,
        paging: PagingData,
        request_params: dict[str, list[str]],
    ) -> dict[str, Any]:
        """
        Prepare pagination metadata and URLs while preserving active filters.
        """
        total_count = stories.total_count if stories else 0
        limit = max(paging.limit or 20, 1)
        total_pages = stories.total_pages if stories else 1

        requested_index = paging.page or 0
        clamped_index = min(max(requested_index, 0), max(total_pages - 1, 0))

        def build_url(page_index: int) -> str:
            params = {key: value[:] for key, value in request_params.items() if value and key != "offset"}
            if page_index <= 0:
                params.pop("page", None)
            else:
                params["page"] = [str(page_index)]
            query_string = urlencode(params, doseq=True)
            base_url = cls.get_base_route()
            return f"{base_url}?{query_string}" if query_string else base_url

        items_on_page = len(stories or [])
        if total_count and items_on_page:
            page_start = clamped_index * limit + 1
            page_end = min(page_start + items_on_page - 1, total_count)
        else:
            page_start = 0
            page_end = 0

        first_url = build_url(0)
        return {
            "infinite_scroll": current_user.profile.infinite_scroll,
            "current_page": clamped_index + 1,
            "total_pages": total_pages,
            "has_previous": clamped_index > 0,
            "has_next": (clamped_index + 1) < total_pages,
            "first_url": first_url if first_url != cls.get_base_route() else url_for("assess.assess", reset="true"),
            "previous_url": build_url(clamped_index - 1) if clamped_index > 0 else "",
            "next_url": build_url(clamped_index + 1) if (clamped_index + 1) < total_pages else "",
            "page_start": page_start,
            "page_end": page_end,
            "total_count": total_count,
        }

    @classmethod
    def _render_story_list(
        cls,
        paging_data: PagingData,
        request_params: dict[str, list[str]],
        selected_story_ids: list[str] | None = None,
    ):
        try:
            items = DataPersistenceLayer().get_objects(cls.model, paging_data=paging_data)
        except HTTPException:
            raise
        except Exception:
            logger.exception(f"Error retrieving {cls.model_name()} items")
            items = None

        error = None if items else f"No {cls.model_name()} items found"
        if items is None:
            error = "Unable to load stories. Please try again."
            if is_htmx_request():
                return render_template("notification/index.html", notification={"message": error, "error": True}, oob=False), 502
            flash(error, "error")

        context = cls.get_view_context(items, error)
        context[cls.model_plural_name()] = items if items is not None else CacheObject([])
        context["pagination"] = cls._build_pagination_context(items, paging_data, request_params)
        context["assess_selection_key"] = cls._build_assess_selection_key(request_params)
        context["selected_story_ids"] = selected_story_ids or []

        template = cls.get_list_template()
        if is_htmx_request() and request.headers.get("HX-Target", "").split("#")[-1] == "story-list":
            template = "assess/story_list.html"
        content = render_template(template, **context)
        if request.headers.get("HX-Refresh-Sidebar") == "true":
            content += render_template("assess/sidebar/refresh.html", **context)
        return content, 200 if items is not None else 502

    @classmethod
    def rerender_list(cls, notification: str | None = None):
        if bookmark_id := cls._get_bookmark_id():
            return cls._render_bookmark_after_story_change(
                bookmark_id,
                notification=notification,
                selected_story_ids=request.form.getlist("story_ids"),
            )

        request_params = request.args.to_dict(flat=False)

        if request.method != "GET" and "HX-Current-URL" in request.headers:
            url = request.headers.get("HX-Current-URL", "")

            parsed_url = urlparse(url)
            request_params = parse_qs(parsed_url.query)

        request_params = cls._get_assess_request_params(request_params)
        paging_data = parse_paging_data(request_params)
        selected_story_ids = request.form.getlist("story_ids") if request.method == "POST" else []
        table, status = cls._render_story_list(paging_data, request_params, selected_story_ids=selected_story_ids)
        if notification and status < 400:
            return make_response(notification + table, status)
        return make_response(table, status)

    @classmethod
    def list_view(cls) -> ResponseReturnValue:
        if any(value == "" for _, value in request.args.items(multi=True)):
            clean_args = ImmutableMultiDict((key, value) for key, value in request.args.items(multi=True) if value != "")
            clean_url = cls._build_assess_filters_url(clean_args.to_dict(flat=False))
            if not is_htmx_request():
                return redirect(clean_url)
            request.args = clean_args

            @after_this_request
            def push_clean_url(response: Response) -> Response:
                response.headers["HX-Push-Url"] = clean_url
                return response

        raw_request_params = request.args.to_dict(flat=False)
        if not is_htmx_request():
            filtered_request_params = {
                key: [value for value in values if value not in (None, "")] for key, values in raw_request_params.items()
            }
            has_reset = "reset" in filtered_request_params
            filtered_request_params.pop("reset", None)
            if not has_reset and not filtered_request_params:
                saved_defaults = cls._get_default_assess_saved_filter_params()
                if saved_defaults:
                    session[ASSESS_SAVED_FILTER_SESSION_KEY] = True
                    return redirect(cls._build_assess_filters_url(saved_defaults))

        request_params = cls._get_assess_request_params(raw_request_params)
        paging_data = parse_paging_data(request_params)
        return cls._render_story_list(paging_data, request_params)

    @classmethod
    def get_item_context(cls, object_id: str) -> dict[str, Any]:
        context = super().get_item_context(object_id)
        context["_show_sidebar"] = False
        bookmark_id = cls._get_bookmark_id()
        context["bookmark_id"] = bookmark_id
        context["form_action"] = url_for(
            "assess.story_edit",
            story_id=object_id,
            bookmark_id=bookmark_id or None,
            return_to_bookmark="1" if bookmark_id else None,
            assess_url=None if bookmark_id else context["assess_return_url"],
        )
        story = context.get("story")

        if isinstance(story, Story):
            edit_path = url_for("assess.story_edit", story_id=object_id)
            page_paths = (request.path, cls._get_current_url_path())
            if edit_path in page_paths or url_for("assess.story", story_id=object_id) in page_paths:
                context["comment_preview"] = discussion_preview("story", object_id)
            context["can_manage_connectors"] = "CONNECTOR_USER_ACCESS" in (current_user.permissions or [])
            if edit_path in page_paths and story.can_edit and context["can_manage_connectors"]:
                try:
                    context["misp_connectors"] = [
                        item
                        for item in DataPersistenceLayer().get_objects(Connector).items
                        if str(item.type or "").lower() == "misp_connector"
                    ]
                except Forbidden:
                    context["can_manage_connectors"] = False
                except HTTPException:
                    raise
                except Exception:
                    logger.exception("Unable to load story MISP connectors")
            attributes = story.attributes or []

            classification_value = next(
                (attr.get("value") for attr in attributes if isinstance(attr, dict) and attr.get("key") == "classification"),
                None,
            )
            sentiment_value = next(
                (attr.get("value") for attr in attributes if isinstance(attr, dict) and attr.get("key") == "sentiment"),
                None,
            )
            context["story_classification"] = (
                classification_value.capitalize() if classification_value in CLASSIFICATION_CATEGORIES else "Not Classified"
            )
            context["story_sentiment_status"] = cls._format_sentiment_status(sentiment_value)
            context["sentiment_chip_class"] = cls._get_sentiment_chip_class(context["story_sentiment_status"])
            sources = list(cls.get_filter_lists().sources)
            source_dict = {source.id: source for source in sources if source.id}
            cls._enhance_story_with_details(story, source_dict)
        else:
            context["story_classification"] = "Not Classified"
            context["story_sentiment_status"] = "Not Classified"
            context["sentiment_chip_class"] = "badge badge-outline"

        return context

    @classmethod
    @auth_required("ASSESS_UPDATE")
    def news_item_order(cls, story_id: str):
        message = None
        saved_revision = None
        if request.method == "POST":
            try:
                response = CoreApi().api_put(
                    f"/assess/stories/{story_id}/news-item-order",
                    json_data={
                        "news_item_ids": request.form.getlist("news_item_ids"),
                        "expected_news_item_ids": request.form.getlist("expected_news_item_ids"),
                        "revision": request.form.get("revision", type=int),
                    },
                )
                status = response.status_code
                if status == 200:
                    saved_revision = response.json().get("revision")
            except RequestException:
                logger.exception("Unable to save news item order")
                status = 503
            if status != 200:
                message = (
                    "News items changed. Reload the list before saving its order."
                    if status == 409
                    else "Unable to save news item order. Check your access and try again."
                )
                if is_htmx_request():
                    return render_template(
                        "assess/news_item_order_status.html", story_id=story_id, message=message, stale=status == 409
                    ), status
                flash(message, "error")
                return redirect(url_for("assess.story_edit", story_id=story_id, bookmark_id=cls._get_bookmark_id() or None))
            message = "News item order saved"
        if not is_htmx_request():
            if message:
                flash(message, "success")
            return redirect(url_for("assess.story_edit", story_id=story_id, bookmark_id=cls._get_bookmark_id() or None))
        DataPersistenceLayer().invalidate_model_cache_locally(Story, story_id)
        context = cls.get_item_context(story_id)
        if not context.get("story"):
            abort(404)
        return render_template(
            "assess/news_item_order.html",
            **context,
            order_message=message,
            saved_revision=saved_revision,
            previous_revision=request.form.get("revision", type=int),
        )

    @staticmethod
    def _format_sentiment_status(status: str | None) -> str:
        if not status:
            return "Not Classified"
        normalized = status.strip().lower()
        labels = {
            "positive": "Positive",
            "negative": "Negative",
            "neutral": "Neutral",
            "mixed": "Mixed",
            "none": "Not Classified",
        }
        return labels.get(normalized, normalized.capitalize())

    @staticmethod
    def _get_sentiment_chip_class(status: str) -> str:
        mapping = {
            "Positive": "badge badge-success badge-lg",
            "Negative": "badge badge-error badge-lg",
            "Neutral": "badge badge-info badge-lg",
            "Mixed": "badge badge-secondary badge-lg",
            "Not Classified": "badge badge-outline badge-lg",
        }
        return mapping.get(status, "badge badge-outline badge-lg")

    @classmethod
    @auth_required()
    def story_view(cls, story_id: str):
        return render_template("assess/story_view.html", **cls.get_item_context(story_id)), 200

    @classmethod
    @auth_required("ASSESS_ACCESS")
    def story_fragment(cls, story_id: str, fragment: str):
        try:
            paging = PagingData(query_params={"story_ids": story_id, "limit": "1", "no_count": "true"})
            stories = DataPersistenceLayer().get_objects(Story, paging)
            story = stories[0] if stories else None
            if story is not None and fragment == "details":
                cls._enhance_story_with_details(story, {source.id: source for source in cls.get_filter_lists().sources if source.id})
        except HTTPException:
            raise
        except Exception:
            logger.exception("Unable to load story fragment")
            story = None
        if story is None:
            return render_template(
                "notification/index.html", notification={"message": "Unable to load story. Please try again.", "error": True}, oob=False
            ), 502
        template = {"details": "assess/story_card_details.html", "actions": "assess/story_more_actions.html"}[fragment]
        return render_template(
            template,
            story=story,
            bookmark_id=cls._get_bookmark_id(),
            assess_return_url=cls._get_assess_return_url(),
            delete_target=cls._get_story_action_target([story_id]),
        ), 200

    @classmethod
    @auth_required("ASSESS_ACCESS")
    def news_attachment(cls, attachment_id: str):
        upstream = CoreApi().api_download(f"/assess/attachments/{attachment_id}")
        if not upstream.ok:
            abort(upstream.status_code)
        response = CoreApi.stream_proxy(upstream, "attachment")
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @classmethod
    @auth_required("ASSESS_ACCESS")
    def source_icon(cls, source_id: str):
        source = next((source for source in cls.get_filter_lists().sources if source.id == source_id), None)
        if not source or not source.icon:
            abort(404)
        try:
            icon = base64.b64decode(source.icon, validate=True)
        except ValueError, binascii.Error:
            abort(404)
        response = make_response(icon)
        response.mimetype = "image/png"
        response.headers["Cache-Control"] = "private, no-cache"
        response.set_etag(hashlib.sha256(icon).hexdigest())
        return response.make_conditional(request)

    @classmethod
    @auth_required("ASSESS_ACCESS")
    def display_preferences(cls):
        updates = {key: request.form[key] for key in ("highlight", "compact_view", "show_bookmark_bar") if key in request.form}
        try:
            payload = ProfileSettings.model_validate(updates).model_dump(mode="json", include=set(updates))
            response = CoreApi().api_post(ProfileSettings._core_endpoint, json_data=payload)
            if not response.ok:
                return render_template(
                    "notification/index.html", notification={"message": "Unable to save display preferences.", "error": True}, oob=False
                ), response.status_code
            updated_user = update_current_user_cache()
            if updated_user is not None:
                current_user.profile = updated_user.profile
        except ValidationError as exc:
            return cls._validation_error_notification(exc, ProfileSettings)
        except HTTPException:
            raise
        except Exception:
            logger.exception("Unable to save Assess display preferences")
            return render_template(
                "notification/index.html", notification={"message": "Unable to save display preferences.", "error": True}, oob=False
            ), 502
        return cls.rerender_list()

    @classmethod
    @auth_required()
    def story_cti_dialog(cls, story_id: str):
        payload = CoreApi().api_get(f"/assess/stories/{story_id}/cti") or {"item_type": "story", "item_id": story_id, "iocs": []}
        return render_template("shared/cti_dialog.html", cti=CTIResponse.model_validate(payload)), 200

    @classmethod
    @auth_required()
    def trigger_bot_action(cls, story_id: str):
        bot_id = request.form.get("bot_id")
        if not bot_id:
            notification = {"message": "Bot identifier is required.", "error": True}
            return render_template("notification/index.html", notification=notification, oob=False), 400

        api = CoreApi()
        try:
            response = api.api_post("/assess/stories/botactions", json_data={"story_id": story_id, "bot_id": bot_id})
        except HTTPException:
            raise
        except Exception:
            logger.exception("Failed to schedule bot action.")
            notification = {"message": "Failed to schedule bot action", "error": True}
            notification_html = render_template("notification/index.html", notification=notification, oob=False)
            return make_response(notification_html, 400)

        return make_response(cls.render_worker_task_notification(response, oob=False), response.status_code)

    @classmethod
    @auth_required()
    def trigger_stories_bot_action(cls):
        story_ids = request.form.getlist("story_ids")
        bot_id = request.form.get("bot_id")
        if not story_ids:
            return cls.rerender_list(notification=cls.render_response_notification({"error": "No stories selected for bot action."}))
        if not bot_id:
            return cls.rerender_list(notification=cls.render_response_notification({"error": "Bot identifier is required."}))

        response = CoreApi().api_post("/assess/stories/botactions", json_data={"story_ids": story_ids, "bot_id": bot_id})
        return cls.rerender_list(notification=cls.get_notification_from_response(response))

    @staticmethod
    @auth_required()
    def get_tags():
        query = request.args.get("q", "")
        api = CoreApi()
        try:
            tags = api.api_get("/assess/taglist", params={"search": query})
        except HTTPException:
            raise
        except Exception:
            logger.exception("Failed to fetch tag suggestions.")
            tags = []
        return render_template("assess/sidebar/tags_suggestions.html", suggested_tags=tags), 200

    @classmethod
    @auth_required()
    def news_item_view(cls, news_item_id: str = "0") -> tuple[str, int]:
        return cls._render_news_item_view(news_item_id), 200

    @classmethod
    def _render_news_item_view(cls, news_item_id: str) -> str:
        news_item = (
            DataPersistenceLayer().get_object(NewsItem, news_item_id)
            if news_item_id != "0"
            else NewsItem.model_construct(id="", osint_source_id="manual")
        )
        status = CoreApi().get_collector_status() if news_item_id == "0" else {}
        return render_template("assess/news_item_create.html", news_item=news_item, collectors_stopped=status.get("stopped"))

    @classmethod
    @auth_required()
    def news_item_cti_dialog(cls, news_item_id: str):
        payload = CoreApi().api_get(f"/assess/news-items/{news_item_id}/cti") or {
            "item_type": "news_item",
            "item_id": news_item_id,
            "iocs": [],
        }
        return render_template("shared/cti_dialog.html", cti=CTIResponse.model_validate(payload)), 200

    @classmethod
    def _handle_news_item_response(
        cls,
        core_response: Any,
        content_builder: Callable[[str], str] | None = None,
        redirect_on_story: bool = False,
        status_override: int | None = None,
    ) -> ResponseReturnValue:
        try:
            payload = core_response.json()
            story_id = payload.get("story_id", "")
            if not story_id and (story_ids := payload.get("story_ids")):
                story_id = story_ids[0] if isinstance(story_ids, list) else story_ids
        except Exception:
            story_id = ""

        notification = cls.get_notification_from_response(core_response)
        status = status_override if status_override is not None else 200 if getattr(core_response, "ok", False) else 400

        if redirect_on_story and story_id:
            response = make_response(notification, status)
            response.headers["HX-Redirect"] = url_for("assess.story_edit", story_id=story_id)
            return response

        content = content_builder(story_id) if content_builder else ""
        return make_response(notification + content, status)

    @classmethod
    def _validation_error_notification(cls, exc: ValidationError, model: type[TaranisBaseModel]) -> ResponseReturnValue:
        logger.exception(format_pydantic_errors(exc, model))
        notification = {"message": format_pydantic_errors(exc, model), "error": True}
        notification_html = render_template("notification/index.html", notification=notification, oob=False)
        response = make_response(notification_html, 400)
        response.headers["HX-Retarget"] = "#notification-bar"
        response.headers["HX-Reswap"] = "outerHTML"
        return response

    @classmethod
    def news_item_edit_view(cls, core_response: Any) -> ResponseReturnValue:
        return cls._handle_news_item_response(core_response, redirect_on_story=True)

    @classmethod
    @auth_required()
    def create_news_item(cls):
        logger.debug(f"Creating news item with form fields: {[key for key in request.form if key != 'csrf_token']}")
        if url := request.form.get("fetch_url"):
            form_data = parse_formdata(request.form)
            return cls._create_news_item_from_url(url, form_data.get("parameters", {}))

        if upload_file := request.files.get("file"):
            return cls._import_form(upload_file)

        item_data = parse_formdata(request.form)
        item_data["collected"] = datetime.datetime.now(datetime.UTC).isoformat()
        try:
            news_item = ManualNewsItem(**item_data)
        except ValidationError as e:
            return cls._validation_error_notification(e, ManualNewsItem)
        core_response = CoreApi().api_post("/assess/news-items", json_data=news_item.to_core_dict())
        return cls.news_item_edit_view(core_response)

    @classmethod
    @auth_required()
    def update_news_item(cls, news_item_id: str):
        form_data = parse_formdata(request.form)
        try:
            news_item = ManualNewsItem(**form_data)
        except ValidationError as e:
            return cls._validation_error_notification(e, ManualNewsItem)

        core_response = CoreApi().api_put(f"/assess/news-items/{news_item_id}", json_data=news_item.to_core_dict())

        return cls._handle_news_item_response(
            core_response,
            content_builder=lambda _: cls._render_news_item_view(news_item_id),
        )

    @classmethod
    @auth_required()
    def update_news_item_tags(cls, news_item_id: str):
        form_data = parse_formdata(request.form)
        story_id = str(form_data.get("story_id") or "")
        tags = cls._normalize_news_item_tags(form_data.get("tags") or [])
        revision = request.form.get("revision", type=int)
        endpoint = f"/assess/news-items/{news_item_id}/tags"
        if "revision" in request.form:
            endpoint += "?" + urlencode({"story_id": story_id, "revision": revision})
        try:
            core_response = CoreApi().api_put(endpoint, json_data=tags)
        except HTTPException:
            raise
        except Exception:
            logger.exception("Failed to update news item tags.")
            return make_response(cls.render_response_notification({"error": "Failed to update news item tags."}), 500)

        notification_html = cls.get_notification_from_response(core_response)
        status = 200 if getattr(core_response, "ok", False) else getattr(core_response, "status_code", 400) or 400
        if not getattr(core_response, "ok", False):
            return make_response(notification_html, status)

        content = cls._get_news_item_tag_update_content(story_id, news_item_id)
        response = make_response(notification_html + content, status)
        saved_revision = (cls._response_payload(core_response) or {}).get("revision")
        if revision is not None and saved_revision == revision + 1:
            response.headers["HX-Trigger"] = json.dumps({"tags-saved": {"previous": revision, "revision": saved_revision}})
        return response

    @staticmethod
    def _normalize_news_item_tags(tags: Any) -> list[dict[str, str]]:
        if isinstance(tags, dict):
            tags = [tags] if "name" in tags else list(tags.values())
        if not isinstance(tags, list):
            return []

        normalized_tags = []
        for tag in tags:
            if isinstance(tag, str):
                name = tag.strip()
                tag_type = "misc"
            elif isinstance(tag, dict):
                name = str(tag.get("name") or "").strip()
                tag_type = str(tag.get("tag_type") or "misc").strip() or "misc"
            else:
                continue

            if name:
                normalized_tags.append({"name": name, "tag_type": tag_type})

        return normalized_tags

    @staticmethod
    def _get_news_item_tag_update_content(story_id: str, news_item_id: str) -> str:
        if not story_id:
            return ""

        story = DataPersistenceLayer().get_object(Story, story_id, use_cache=False)
        if not isinstance(story, Story):
            logger.warning(f"Story {story_id} not found")
            return render_template("partials/404.html")

        news_item = next((item for item in story.news_items or [] if item.id == news_item_id), None)
        if not news_item:
            logger.warning(f"News item {news_item_id} not found on story {story_id}")
            return render_template("partials/404.html")

        sources = {source.id: source for source in StoryView.get_filter_lists().sources if source.id}
        StoryView._enhance_story_with_details(story, sources)
        return render_template("assess/news_item_card_fragment.html", news_item=news_item, story=story, edit_tags=True)

    @staticmethod
    @auth_required("ASSESS_CREATE")
    def upload_story_part(file_id: str, index: int):
        if not is_transfer_id(file_id):
            abort(404)
        request.max_content_length = min(PART_SIZE, request.max_content_length or PART_SIZE)
        try:
            response = CoreApi().api_upload_part(f"/assess/imports/{file_id}/{index}", request.get_data(cache=False))
            if response.ok:
                return "", 204
            return response.json(), response.status_code
        except RequestException, ValueError:
            return {"error": "Could not upload this part. Retry to continue."}, 502

    @classmethod
    @auth_required("ASSESS_CREATE")
    def import_stories(cls):
        file_id = request.form.get("file_id")
        if not file_id and "reservation" not in request.form:
            return cls._import_form(request.files.get("file"))

        def result(status=200, trigger=None, **context):
            headers = {"HX-Trigger": trigger} if trigger else {}
            return render_template("assess/story_import_result.html", **context), status, headers

        operation = request.form.get("operation")
        allowed = {"complete", "discard"} if file_id else {"recover"}
        if operation and operation not in allowed:
            return result(400, error="Invalid upload request.")

        api = CoreApi()
        try:
            if file_id:
                if not is_transfer_id(file_id):
                    return result(404, "story-upload-clear", error="File unavailable or expired.")
                endpoint = f"/assess/imports/{file_id}"
                if operation == "discard":
                    response = api.api_delete(endpoint)
                elif operation == "complete":
                    response = api.api_post(f"{endpoint}/complete")
                else:
                    response = api.api_get_response(endpoint)
            else:
                pending = {"size": request.form.get("size", type=int), "reservation": request.form["reservation"]}
                reservation = UploadSize.checked(pending, request.max_content_length).model_dump(mode="json")
                if operation == "recover":
                    # The tab lost the reply and has since selected a different-sized file.
                    if not cls._release_upload(api, reservation=reservation):
                        return result(503, error="Could not recover the previous upload. Try again later.")
                    return result(trigger="story-upload-retry")
                # A failed ordinary form can still own the user's only slot.
                if not cls._discard_form_upload(api):
                    return result(503, error="Could not discard the previous upload. Try again later.")
                response = api.api_post("/assess/imports", reservation)

            if not response.ok:
                clear = response.status_code == 404 or (not file_id and response.status_code in {400, 413, 429})
                message = (cls._response_payload(response) or {}).get("error") or "Story upload failed."
                return result(response.status_code, "story-upload-clear" if clear else None, error=message)
            if operation == "discard":
                return result(trigger="story-upload-clear", discarded=True)
            if operation != "complete":
                state = response.json()
                if state["state"] == "writing":
                    return result(upload={key: state[key] for key in ("id", "part_size", "checksums")})
                # A new selection can share the previous file's size and timestamp.
                if not file_id or "submitted" not in request.form:
                    return result(trigger="story-upload-clear", previous_id=state["id"])
            redirect_response = make_response(cls.redirect_htmx(url_for("user.tasks", search=file_id)))
            redirect_response.headers["HX-Trigger"] = "story-upload-clear"
            return redirect_response
        except TransferError as error:
            return result(error.status, "story-upload-clear", error=error.public_message)
        except RequestException, ValueError, KeyError:
            return result(502, error="Could not confirm upload. Check My Tasks before retrying.")

    @classmethod
    def _import_form(cls, file: FileStorage | None):
        """Stage small HTMX uploads and native forms within the ordinary request limit."""

        def failure(message: str, status: int):
            if is_htmx_request():
                return render_template("assess/story_import_result.html", error=message), status
            flash(message, "error")
            target = "admin_settings.settings" if request.form.get("origin") == "admin_settings" else "assess.get_news_item"
            return redirect(url_for(target), code=303)

        if not file:
            return failure("Select a file to import.", 400)
        api = CoreApi()
        size = file.stream.seek(0, 2)
        file.stream.seek(0)
        if size <= PART_SIZE:
            try:
                json.loads(file.read(PART_SIZE))
            except ValueError, RecursionError:
                return failure("Invalid JSON file.", 400)
            file.stream.seek(0)
        # Whole-file submissions cannot resume. Retry a failed discard before reserving another slot.
        if not cls._discard_form_upload(api, size):
            return failure("Could not discard the previous upload. Try again later.", 503)
        try:
            reservation = session.setdefault("story_upload_reservation", {"size": size, "reservation": str(uuid.uuid4())})
            response = api.api_post("/assess/imports", reservation)
            if response.status_code in {400, 413, 429}:
                session.pop("story_upload_reservation")
            if response.ok:
                file_id = (cls._response_payload(response) or {}).get("id")
                if not file_id:
                    return failure("Could not confirm upload. Retry with the same file.", 502)
                session.pop("story_upload_reservation")
                endpoint = f"/assess/imports/{file_id}"
                session["unfinished_story_upload"] = file_id
                for index in range(0, size, PART_SIZE):
                    response = api.api_upload_part(f"{endpoint}/{index // PART_SIZE}", file.read(PART_SIZE))
                    if not response.ok:
                        break
                else:
                    response = api.api_post(f"{endpoint}/complete")
                    if response.ok:
                        session.pop("unfinished_story_upload")
                        return cls.redirect_htmx(url_for("user.tasks", search=file_id))
            payload = cls._response_payload(response) or {}
            return failure(payload.get("error") or "Story upload failed.", response.status_code)
        except RequestException:
            return failure("Upload interrupted. Check My Tasks before retrying.", 502)
        finally:
            if "unfinished_story_upload" in session:
                cls._discard_form_upload(api)

    @classmethod
    def _discard_form_upload(cls, api: CoreApi, next_size: int | None = None) -> bool:
        previous = session.get("story_upload_reservation")
        if previous and previous["size"] == next_size:
            return True  # Reuse the pending reservation for a same-size retry.
        if not cls._release_upload(api, session.get("unfinished_story_upload"), previous):
            return False
        session.pop("story_upload_reservation", None)
        session.pop("unfinished_story_upload", None)
        return True

    @classmethod
    def _release_upload(cls, api: CoreApi, file_id: str | None = None, reservation: dict | None = None) -> bool:
        try:
            if reservation:
                response = api.api_post("/assess/imports", reservation)
                if response.status_code in {400, 413, 429}:
                    return True  # The previous reservation was rejected.
                if not response.ok or not (file_id := (cls._response_payload(response) or {}).get("id")):
                    return False
            if not file_id:
                return True
            response = api.api_delete(f"/assess/imports/{file_id}")
        except RequestException:
            return False
        # Core only deletes writing uploads. A lost completion response may already have queued the job.
        queued = response.status_code == 409 and (cls._response_payload(response) or {}).get("state") in {"ready", "processing"}
        return response.ok or response.status_code == 404 or queued

    @staticmethod
    def _build_simple_web_collector_payload(url: str, parameters: dict[str, Any] | None = None) -> dict[str, Any]:
        collector_parameters = {key: value for key, value in (parameters or {}).items() if value not in ("", None) and key != "WEB_URL"}
        collector_parameters["WEB_URL"] = url.strip()
        collector_parameters = normalize_parameter_values("simple_web_collector", collector_parameters)
        return {
            "id": "manual",
            "type": "simple_web_collector",
            "parameters": collector_parameters,
        }

    @classmethod
    def _create_news_item_from_url(cls, url: str, parameters: dict[str, Any] | None = None):
        try:
            payload = cls._build_simple_web_collector_payload(url, parameters)
            collector_parameters = payload["parameters"]
            if collector_parameters.get("DIGEST_SPLITTING") and not collector_parameters.get("XPATH", "").strip():
                return make_response(
                    cls.render_response_notification({"error": "An XPath selecting article links is required for linked articles."}), 400
                )
            core_response = CoreApi().api_post("/assess/news-items/fetch", json_data=payload)
            if core_response.status_code != 202:
                return make_response(cls.get_notification_from_response(core_response, oob=False), core_response.status_code)
            return render_template("assess/url_import_controls.html", fetch_id=core_response.json()["id"]), 202
        except ValidationError as exc:
            logger.exception("Invalid URL collection settings")
            fields = {
                SimpleWebCollectorParameters.model_fields[name].title or name
                for error in exc.errors()
                if error["loc"] and (name := error["loc"][0]) in SimpleWebCollectorParameters.model_fields
            }
            message = "Invalid collection settings." + (f" Check: {', '.join(sorted(fields))}." if fields else "")
            return make_response(cls.render_response_notification({"error": message}), 400)
        except HTTPException:
            raise
        except Exception:
            logger.exception("Failed to create news item from URL.")
            return make_response(cls.render_response_notification({"error": "Failed to create news item from URL."}), 500)

    @classmethod
    @auth_required()
    def url_import_status(cls, fetch_id: uuid.UUID):
        try:
            response = CoreApi().api_get_response(f"/assess/news-items/fetch/{fetch_id}")
        except RequestException:
            logger.exception(f"Could not check URL import {fetch_id}")
            return render_template("assess/url_import_controls.html", fetch_id=fetch_id, status_unavailable=True), 503
        if response.status_code == 202:
            return "", 204
        payload = cls._response_payload(response) or {}
        if response.status_code == 503 and not payload.get("skipped"):
            return render_template("assess/url_import_controls.html", fetch_id=fetch_id, status_unavailable=True), 503
        if response.ok and (story_ids := payload.get("story_ids")):
            if warning := payload.get("warning"):
                flash(warning, "warning")
            return cls.redirect_htmx(url_for("assess.story_edit", story_id=story_ids[0]))
        message = payload.get("message") or payload.get("error") or "Could not read the URL import result."
        return render_template("assess/url_import_controls.html", message=message), response.status_code

    @classmethod
    @auth_required()
    def delete_news_item(cls, news_item_id: str):
        try:
            core_response = CoreApi().api_delete(f"/assess/news-items/{news_item_id}")
        except HTTPException:
            raise
        except Exception:
            logger.exception("Failed to delete news item.")
            return render_template(
                "notification/index.html", notification={"message": "Failed to delete news item", "error": True}, oob=False
            ), 500

        if not core_response.ok:
            # Delete buttons route error statuses to the notification bar, never into the story card.
            return cls.get_notification_from_response(core_response, oob=False), core_response.status_code

        payload = core_response.json()
        story_id = payload.get("story_id") or payload.get("story_ids", [""])[0]

        current_url_path = cls._get_current_url_path()
        if (
            story_id
            and current_url_path
            in {
                url_for("assess.story", story_id=story_id),
                url_for("assess.story_edit", story_id=story_id),
            }
            and CoreApi().api_get(f"/assess/stories/{story_id}") is None
        ):
            cls.add_flash_notification(core_response)
            return cls.redirect_htmx(url_for("assess.assess"))

        return cls._handle_news_item_response(
            core_response,
            content_builder=cls._get_action_response_content,
            status_override=200,
        )

    @classmethod
    @auth_required()
    def delete_story(cls, story_id: str):
        try:
            core_response = CoreApi().api_delete(f"/assess/story/{story_id}")
        except HTTPException:
            raise
        except Exception:
            logger.exception("Failed to delete story")
            return render_template(
                "notification/index.html", notification={"message": "Failed to delete story", "error": True}, oob=False
            ), 502

        if not core_response.ok:
            return cls.get_notification_from_response(core_response, oob=False), core_response.status_code

        if bookmark_id := cls._get_bookmark_id():
            notification_html = cls.get_notification_from_response(core_response)
            return cls._render_bookmark_after_story_change(bookmark_id, notification=notification_html)

        if cls._get_current_url_path() == url_for("assess.assess"):
            notification_html = cls.get_notification_from_response(core_response)
            return cls.rerender_list(notification=notification_html)

        cls.add_flash_notification(core_response)
        return cls.redirect_htmx(url_for("assess.assess"))

    @staticmethod
    def _get_current_url_path() -> str:
        if (current_url := request.headers.get("HX-Current-URL", "")) and (parsed_url := urlparse(current_url)):
            return parsed_url.path or current_url
        return ""

    @staticmethod
    def _get_bookmark_id() -> str:
        return request.args.get("bookmark_id") or request.form.get("bookmark_id", "")

    @classmethod
    def _get_story_action_target(cls, story_ids: list[str]) -> str:
        if cls._get_bookmark_id():
            return "#bookmark-detail-container"
        if cls._get_current_url_path() != url_for("assess.assess") and story_ids:
            return f"#story-{story_ids[0]}"
        return "#assess"

    @staticmethod
    def _invalidate_bookmark_story_cache(bookmark_id: str) -> None:
        from frontend.views.story_bookmark_views import StoryBookmarkView

        DataPersistenceLayer().invalidate_model_cache_locally(Story)
        StoryBookmarkView._invalidate_bookmark_cache(bookmark_id)

    @classmethod
    def _render_bookmark_after_story_change(
        cls,
        bookmark_id: str,
        notification: str | None = None,
        selected_story_ids: list[str] | None = None,
    ) -> ResponseReturnValue:
        from frontend.views.story_bookmark_views import StoryBookmarkView

        cls._invalidate_bookmark_story_cache(bookmark_id)
        return StoryBookmarkView._render_detail(
            bookmark_id,
            notification=notification,
            selected_story_ids=selected_story_ids,
        )

    @staticmethod
    def _get_action_response_content(story_id: str) -> str:
        current_url = StoryView._get_current_url_path()
        bookmark_id = StoryView._get_bookmark_id()

        edit_path = url_for("assess.story_edit", story_id=story_id)
        detail_path = url_for("assess.story", story_id=story_id)

        context = StoryView.get_item_context(story_id)
        if not context.get("story"):
            logger.warning(f"Story {story_id} not found")
            return render_template("partials/404.html")
        if current_url == edit_path:
            return render_template(
                "assess/story_edit_content.html",
                **context,
            )
        if current_url == detail_path:
            return render_template(
                "assess/story.html",
                detail_view=True,
                **context,
            )

        context["show_bookmark"] = not bookmark_id
        context["selected_story_ids"] = request.form.getlist("story_ids")
        return render_template("assess/story.html", detail_view=False, **context)

    @classmethod
    @auth_required()
    def ungroup(cls, story_id: str):
        selection = {"stories": [{"id": story_id, "revision": request.form.get("revision", type=int)}]}
        if news_item_ids := request.form.getlist("news_item_ids[]"):
            confirm = request.form.get("confirm") == "true"
            try:
                endpoint = "/assess/news-items/ungroup?confirm=true" if confirm else "/assess/news-items/ungroup"
                response = CoreApi().api_put(endpoint, json_data={**selection, "expected_owners": dict.fromkeys(news_item_ids, story_id)})
                if response.status_code == 409 and (reports := (cls._response_payload(response) or {}).get("reports")):
                    return cls._ungroup_confirm_dialog(story_id, news_item_ids, reports)
                if not response.ok:
                    # Ungroup buttons route error statuses to the notification bar, never into the story card.
                    return cls.get_notification_from_response(response, oob=False), response.status_code
                if confirm:
                    # The confirmed ungroup emptied and deleted the story, so there is no card left to refresh.
                    return cls._after_story_removed(response)
                notification_html = cls.get_notification_from_response(response)
                content = cls._get_action_response_content(story_id)
                return make_response(notification_html + content, 200)
            except HTTPException:
                raise
            except Exception:
                logger.exception("Failed to ungroup news item.")
                return cls.render_response_notification({"error": "Failed to ungroup news item."}), 500
        else:
            try:
                core_response = CoreApi().api_put("/assess/stories/ungroup", json_data=selection)
                if not core_response.ok:
                    return cls.get_notification_from_response(core_response, oob=False), core_response.status_code
                return cls._after_story_removed(core_response)
            except HTTPException:
                raise
            except Exception:
                logger.exception("Failed to ungroup story.")
                return cls.render_response_notification({"error": "Failed to ungroup story."})

    @classmethod
    def _after_story_removed(cls, core_response: Any) -> ResponseReturnValue:
        if bookmark_id := cls._get_bookmark_id():
            return cls._render_bookmark_after_story_change(
                bookmark_id,
                notification=cls.get_notification_from_response(core_response),
            )
        cls.add_flash_notification(core_response)
        return cls.redirect_htmx(url_for("assess.assess"))

    @classmethod
    def _ungroup_confirm_dialog(cls, story_id: str, news_item_ids: list[str], reports: list[dict[str, Any]]) -> ResponseReturnValue:
        dialog = render_template(
            "assess/ungroup_confirm_dialog.html",
            story_id=story_id,
            news_item_ids=news_item_ids,
            revision=request.form.get("revision", type=int),
            reports=reports,
        )
        response = make_response(dialog, 200)
        # Error statuses are not swapped, and the ungroup button selects its story card, so redirect the dialog explicitly.
        response.headers["HX-Retarget"] = "body"
        response.headers["HX-Reswap"] = "beforeend"
        response.headers["HX-Reselect"] = "#ungroup_confirm_dialog"
        return response

    @classmethod
    @auth_required("ASSESS_ACCESS")
    def export_stories(cls):
        story_ids = request.args.getlist("story_ids")
        if not story_ids:
            logger.warning("No story IDs provided for export.")
            return cls.render_response_notification({"error": "Failed to export stories."}), 400

        try:
            response = CoreApi().api_download("/assess/stories/export", params={"story_ids": story_ids})
            if not response.ok:
                return cls.render_response_notification(
                    {"error": "Failed to export stories. Reload and check your selection."}
                ), response.status_code
            download = CoreApi.stream_proxy(response, "stories_export.json")
            download.headers["Cache-Control"] = "no-store"
            return download
        except Timeout:
            return cls.render_response_notification({"error": "Export timed out. Select fewer stories and try again."}), 504
        except RequestException:
            return cls.render_response_notification({"error": "Failed to export stories."}), 502

    @classmethod
    @auth_required()
    def patch_story(cls, story_id: str):
        try:
            form_data = parse_formdata(request.form)
            if "revision" in form_data:
                form_data["revision"] = request.form.get("revision", type=int)
            story_update = StoryUpdatePayload(**form_data)
        except ValidationError as exc:
            return cls._validation_error_notification(exc, StoryUpdatePayload)

        payload = story_update.model_dump(mode="json")
        response = CoreApi().api_patch(f"/assess/stories/{story_id}", json_data=payload)
        if response.status_code == 409 and request.endpoint == cls.edit_route:
            latest_url = url_for("assess.story_edit", story_id=story_id)
            if is_htmx_request():
                return render_template("assess/story_edit_conflict.html", latest_url=latest_url), 409
            # Rebuild the native form from submitted fields, keeping the revision the analyst actually edited.
            DataPersistenceLayer().invalidate_model_cache_locally(Story, story_id)
            context: dict[str, Any]
            try:
                context = cls.get_item_context(story_id)
            except Forbidden:
                context = {"story_id": story_id}
            story = context.get("story") or Story(id=story_id, news_items=[], attributes=[])
            context["story"] = story.model_copy(update=payload)
            return render_template(cls.edit_template, **context, latest_url=latest_url), 409
        if bookmark_id := cls._get_bookmark_id():
            cls._invalidate_bookmark_story_cache(bookmark_id)
            if request.args.get("return_to_bookmark") == "1" and getattr(response, "ok", False):
                cls.add_flash_notification(response)
                return cls.redirect_htmx(url_for("assess.bookmark", bookmark_id=bookmark_id))
        elif getattr(response, "ok", False):
            DataPersistenceLayer().invalidate_model_cache_locally(Story, story_id)

        if not is_htmx_request():
            cls.add_flash_notification(response)
            if bookmark_id:
                return cls.redirect_htmx(url_for("assess.bookmark", bookmark_id=bookmark_id))
            return cls.redirect_htmx(url_for("assess.story", story_id=story_id, assess_url=cls._get_assess_return_url()))

        notification_html = cls.get_notification_from_response(response)

        content = cls._get_action_response_content(story_id)
        return make_response(notification_html + content, 200)

    def get(self, **kwargs: Any) -> ResponseReturnValue:
        object_id = kwargs.get("story_id")
        if object_id is None:
            return self.list_view()
        return self.edit_view(object_id=object_id)

    def post(self, *args: Any, **kwargs: Any) -> ResponseReturnValue:
        object_id = kwargs.get("story_id")
        if object_id is None:
            return abort(405)

        return self.patch_story(story_id=object_id)

    def put(self, **kwargs: Any) -> ResponseReturnValue:
        object_id = kwargs.get("story_id")
        if object_id is None:
            return abort(405)

        return self.patch_story(story_id=object_id)

    @staticmethod
    @auth_required()
    def versions_view(story_id: str) -> tuple[str, int] | Response:
        """Display revision history for a story"""
        if not story_id:
            return abort(400, description="No story ID provided.")

        # Get story data
        story = DataPersistenceLayer().get_object(Story, story_id)
        if not story:
            return abort(404, description="Story not found.")

        # Get revisions from core API
        revisions_data = CoreApi().api_get(f"/assess/stories/{story_id}/revisions")
        revisions = revisions_data.get("items", []) if revisions_data else []

        context = {
            "story": story,
            "revisions": revisions,
        }

        return render_template("assess/story_versions.html", **context), 200

    @staticmethod
    @auth_required()
    def diff_view(story_id: str, from_rev: int, to_rev: int) -> tuple[str, int] | Response:
        """Display diff between two story revisions"""
        if not story_id:
            return abort(400, description="No story ID provided.")

        core_api = CoreApi()
        from_revision = core_api.api_get(f"/assess/stories/{story_id}/revisions/{from_rev}")
        to_revision = core_api.api_get(f"/assess/stories/{story_id}/revisions/{to_rev}")
        if not from_revision or not to_revision:
            return abort(404, description="Revision not found.")

        story_title = to_revision.get("data", {}).get("title") or from_revision.get("data", {}).get("title")
        diff = build_story_revision_diff_payload(story_id, story_title, from_revision, to_revision)

        context = {
            "diff": diff,
            "from_rev": from_rev,
            "to_rev": to_rev,
            "story_id": story_id,
        }

        return render_template("assess/story_diff.html", **context), 200
