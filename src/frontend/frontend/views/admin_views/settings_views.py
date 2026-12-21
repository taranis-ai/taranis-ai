from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from flask import abort, current_app, flash, g, redirect, render_template, request, url_for
from flask.typing import ResponseReturnValue
from models.admin import Settings
from models.file_transfer import is_transfer_id
from models.hrag import EXTRACTION_REASONING_EFFORTS, IndexAction, IndexStatus
from models.llm import DECISIONS_FORMATS, LLM_API_FORMATS, LLM_FEATURES, OPENROUTER_DECISIONS_URL, LLMProvider, resolve_format_base_url
from pydantic import ValidationError

from frontend.auth import auth_required
from frontend.core_api import CoreApi
from frontend.data_persistence import DataPersistenceLayer
from frontend.i18n import get_timezone_options, select_timezone
from frontend.log import logger
from frontend.utils.form_data_parser import parse_formdata
from frontend.utils.router_helpers import is_htmx_request
from frontend.views.admin_views.admin_base_view import AdminBaseView


HRAG_NOTICES = {
    "activate": "HRAG generation activated.",
    "backfill": "HRAG indexing queued. Refresh status to follow progress.",
    "reconcile": "HRAG indexing queued. Refresh status to follow progress.",
    "reprocess": "HRAG reprocessing queued. Refresh status to follow progress.",
    "retry": "Failed HRAG items queued for retry. Refresh status to follow progress.",
}


class SettingsView(AdminBaseView):
    model = Settings
    htmx_list_template = "settings/index.html"
    htmx_update_template = "settings/index.html"
    default_template = "settings/index.html"
    base_route = "admin_settings.settings"
    edit_route = "admin_settings.settings"
    _read_only = True
    _index = 190

    @classmethod
    def get_extra_context(cls, base_context: dict) -> dict:
        dpl = DataPersistenceLayer()
        base_context["_is_admin"] = cls._is_admin
        base_context["settings"] = dpl.get_first(Settings)
        base_context["llm_features"] = LLM_FEATURES
        endpoints = base_context["settings"].settings.llm_endpoints if base_context["settings"] else {}
        base_context["verification_endpoint_options"] = [
            {"id": endpoint_id, "name": endpoint["name"]}
            for endpoint_id, endpoint in endpoints.items()
            if endpoint.get("enabled", True)
            and any(api_format in endpoint.get("api_formats", {}) for api_format in LLMProvider.feature_formats("extraction_verification"))
        ]
        base_context["hrag_reasoning_efforts"] = EXTRACTION_REASONING_EFFORTS
        base_context["llm_api_formats"] = LLM_API_FORMATS
        base_context["openrouter_decisions_url"] = OPENROUTER_DECISIONS_URL
        base_context["llm_form"] = getattr(g, "llm_form", None)
        base_context["llm_editing_endpoint"] = getattr(g, "llm_editing_endpoint", None)
        base_context["timezone_options"] = get_timezone_options()
        base_context["export_timezone"] = select_timezone()
        base_context["export_max_datetime"] = datetime.now(ZoneInfo(base_context["export_timezone"])).strftime("%Y-%m-%dT%H:%M")
        if current_app.config.get("CHAT_ENABLED") and current_app.config.get("HRAG_ENABLED"):
            base_context["hrag_status"] = cls.load_hrag_status()
            notice = HRAG_NOTICES.get(request.args.get("hrag_notice", ""))
            base_context["hrag_notification"] = getattr(g, "hrag_notification", None) or (
                {"message": notice, "error": False} if notice else None
            )
        base_context["frontend_actions"] = [
            {
                "label": "Invalidate Cache",
                "url": url_for("base.invalidate_cache"),
            }
        ]
        return base_context

    @staticmethod
    def load_hrag_status() -> IndexStatus | None:
        try:
            # Work counts change independently of settings; deliberately bypass the model cache.
            payload = CoreApi().api_get("/settings/hrag")
            return IndexStatus.model_validate(payload) if payload is not None else None
        except requests.RequestException, ValidationError:
            logger.exception("Could not load HRAG indexing status")
            return None

    @classmethod
    def hrag_index(cls, start: bool = False) -> ResponseReturnValue:
        notification = None
        status = 200
        if start:
            try:
                action = IndexAction.model_validate(
                    {"action": request.form.get("action", "backfill"), "generation_id": request.form.get("generation_id", "")}
                )
                response = CoreApi().api_post("/settings/hrag", json_data=action.model_dump(include={"action", "generation_id"}))
                status = response.status_code
                if response.ok:
                    if not is_htmx_request():
                        # Post/Redirect/Get: refreshing must not queue another pass.
                        return redirect(
                            url_for("admin_settings.settings", hrag_notice=action.action, _anchor="settings-hrag-index"), code=303
                        )
                    notification = {"message": HRAG_NOTICES[action.action], "error": False}
                elif action.action == "activate":
                    notification = {
                        "message": "Could not activate this generation. Wait for its backfill to finish and check its endpoint assignment.",
                        "error": True,
                    }
                elif action.action == "retry":
                    notification = {
                        "message": "Could not queue failed items for retry. Check that this generation still indexes and the worker queue is available.",
                        "error": True,
                    }
                else:
                    notification = {
                        "message": "Could not start HRAG indexing. Check that HRAG is enabled and the worker queue is available.",
                        "error": True,
                    }
            except ValidationError:
                status = 400
                notification = {"message": "Select a valid HRAG indexing action and generation.", "error": True}
            except requests.RequestException:
                logger.exception("Could not start HRAG indexing")
                status = 502
                notification = {"message": "Could not reach Core to start HRAG indexing. Try again.", "error": True}
        if not is_htmx_request():
            g.hrag_notification = notification
            view, view_status = cls.static_view()
            return view, status if status >= 400 else view_status
        return render_template("settings/hrag.html", hrag_status=cls.load_hrag_status(), hrag_notification=notification), status

    @classmethod
    def model_plural_name(cls) -> str:
        """Returns the plural name of the model class."""
        return f"{cls.model._model_name}"

    @classmethod
    def export_stories(cls):
        params = (request.form if request.method == "POST" else request.args).copy()
        params.pop("csrf_token", None)
        timezone = ZoneInfo(select_timezone())
        try:
            for field in ("timefrom", "timeto"):
                if value := params.get(field):
                    local_time = datetime.fromisoformat(value)
                    if local_time.tzinfo is None:
                        zoned_time = local_time.replace(tzinfo=timezone)
                        if (
                            zoned_time.astimezone(UTC).astimezone(timezone).replace(tzinfo=None) != local_time
                            or zoned_time.utcoffset() != zoned_time.replace(fold=1).utcoffset()
                        ):
                            raise ValueError("Nonexistent or ambiguous local time")
                        local_time = zoned_time
                    params[field] = local_time.astimezone(UTC).isoformat()
        except ValueError:
            flash("Enter valid dates in your profile timezone. Avoid times skipped or repeated by daylight saving changes.", "error")
            view, _ = cls.static_view()
            return view, 400
        endpoint = f"/settings/export-stories?{urlencode(list(params.items(multi=True)))}"
        if request.method != "POST":
            return cls.settings_action(endpoint)
        try:
            response = CoreApi().api_post(endpoint)
        except requests.RequestException:
            flash("Could not confirm whether the export was queued. Check My Tasks before retrying.", "error")
            return cls.redirect_htmx(url_for("user.tasks"))
        if response.ok:
            return cls.redirect_htmx(url_for("user.tasks", search=response.json()["id"]))
        cls.add_flash_notification(response)
        view, _ = cls.static_view()
        return view, response.status_code

    @staticmethod
    @auth_required("ADMIN_OPERATIONS")
    def story_file(file_id: str):
        if not is_transfer_id(file_id):
            abort(404)
        endpoint = f"/settings/export-stories/{file_id}"
        api = CoreApi()
        if request.method == "POST":
            try:
                if not api.api_delete(endpoint).ok:
                    flash("Could not remove the export. It may have expired.", "error")
            except requests.RequestException:
                flash("Could not confirm removal. Refresh My Tasks to check the export.", "error")
            return redirect(url_for("user.tasks"), code=303)
        headers = {"Accept-Encoding": "identity"}
        for name in ("Range", "If-Range"):
            if name in request.headers:
                headers[name] = request.headers[name]
        try:
            response = api.api_download(endpoint, headers=headers)
        except requests.RequestException:
            flash("Could not download the export. Please try again.", "error")
            return redirect(url_for("user.tasks"))
        if response.status_code == 416:
            return "", 416, {"Content-Range": response.headers["Content-Range"]}
        if not response.ok:
            flash("Export unavailable or expired.", "error")
            return redirect(url_for("user.tasks"))
        download = CoreApi.stream_proxy(response, "stories_export.json")
        for name in ("Accept-Ranges", "Content-Length", "Content-Range", "ETag", "Cache-Control"):
            if name in response.headers:
                download.headers[name] = response.headers[name]
        return download

    @classmethod
    def settings_action(cls, action_url, method="download"):
        logger.debug(f"Calling settings action: {action_url}")

        if action_url.startswith("/settings/llm-endpoints") and method == "post":
            return cls.llm_endpoint_action(action_url)

        if method == "download":
            response = CoreApi().api_download(action_url)
            if not response.ok:
                logger.error(f"Failed to download file from {action_url}: {response.status_code} - {response.text}")
                notification = cls.get_notification_from_response(response)
                static_view, _ = cls.static_view()
                notification += static_view
                return notification, response.status_code
            download = CoreApi.stream_proxy(response, "stories_export.json")
            download.headers["Cache-Control"] = "no-store"
            return download

        if method == "patch" or (request.form and action_url == "/settings/settings"):
            payload = parse_formdata(request.form) if request.form else None
            if payload and "onboarding_enabled" in payload.get("settings", {}):
                payload["settings"]["onboarding_enabled"] = payload["settings"]["onboarding_enabled"].lower() == "true"
            response = CoreApi().api_patch(action_url, json_data=payload)
            if response.ok:
                DataPersistenceLayer().invalidate_model_cache_locally(Settings)
            notification = cls.get_notification_from_response(response)
            static_view, static_response = cls.static_view()
            notification += static_view
            return notification, response.status_code if not response.ok else static_response

        if request.form:
            response, error = cls.process_form_data(object_id="0")
            message = response.get("message") if response else error
            notification = render_template("notification/index.html", notification={"message": message, "error": bool(error)})
        else:
            response = CoreApi().api_post(action_url)
            notification = cls.get_notification_from_response(response)

        static_view, static_response = cls.static_view()
        notification += static_view
        return notification, static_response

    @classmethod
    def llm_model_suggestions(cls):
        base_url = request.args.get("base_url", "").strip().rstrip("/")
        params: dict[str, str] = {
            api_format: request.args.get(f"api_formats[{api_format}][base_url]", "").strip() or base_url
            for api_format in LLM_API_FORMATS
            if api_format not in DECISIONS_FORMATS
        }
        decisions_format = request.args.get("decisions[api_format]", "systemone")
        decisions_url = request.args.get("decisions[base_url]", "").strip()
        if decisions_format == "openrouter":
            decisions_format = "systemone"
            decisions_url = OPENROUTER_DECISIONS_URL
        if decisions_format in DECISIONS_FORMATS:
            try:
                params[decisions_format] = resolve_format_base_url(base_url, decisions_format, decisions_url)
            except ValueError:
                # Unsaved URLs can still be incomplete or malformed.
                params[decisions_format] = ""
        params["processing_mode"] = request.args.get("processing_mode", "realtime")

        # Core owns the public catalog cache. The browser supplies unsaved URLs for this form.
        suggestions = CoreApi().api_get("/settings/llm-model-suggestions", params=params) or {}
        return render_template(
            "settings/llm_model_suggestions.html",
            field_prefix=f"llm-{request.args.get('endpoint_id', '')}",
            suggestions={
                "responses": suggestions.get("responses", []),
                "chat_completions": suggestions.get("chat_completions", []),
                "decisions": suggestions.get(decisions_format, []),
            },
        )

    @classmethod
    def llm_endpoint_action(cls, action_url):
        payload = parse_formdata(request.form)
        if decisions := payload.pop("decisions", None):
            api_format = decisions.pop("api_format", "systemone")
            if api_format == "openrouter":
                api_format = "systemone"
                decisions["base_url"] = OPENROUTER_DECISIONS_URL
            payload.setdefault("api_formats", {})[api_format] = decisions
        submitted_formats = payload.get("api_formats")
        if "api_formats" in payload:
            payload["api_formats"] = {
                api_format: {key: value for key, value in config.items() if key != "enabled"}
                for api_format, config in payload["api_formats"].items()
                if config.get("enabled") == "true"
            }
        response = CoreApi().api_post(action_url, json_data=payload)
        notification = cls.get_notification_from_response(response)
        if response.ok:
            DataPersistenceLayer().invalidate_model_cache_locally(Settings)
        elif not action_url.endswith("/delete"):
            g.llm_editing_endpoint = action_url.removeprefix("/settings/llm-endpoints").strip("/")
            g.llm_form = {key: value for key, value in payload.items() if key not in {"api_key", "api_key_clear", "csrf_token"}}
            if submitted_formats is not None:
                g.llm_form["api_formats"] = {
                    api_format: {**config, "enabled": config.get("enabled") == "true"} for api_format, config in submitted_formats.items()
                }
            if "enabled" in request.form:
                g.llm_form["enabled"] = request.form["enabled"].lower() == "true"
        view, _ = cls.static_view()
        return notification + view, response.status_code

    def get(self, **kwargs: Any) -> ResponseReturnValue:
        return self.static_view()
