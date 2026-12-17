from itertools import batched
from typing import Any

from flask import Response, abort, flash, make_response, render_template, request, url_for
from flask.typing import ResponseReturnValue
from flask_babel import gettext
from flask_jwt_extended import current_user
from models.assess import Story
from models.cti import CTIResponse
from models.product import ProductChoice
from models.report import ReportEditor, ReportItem, ReportTypes
from models.revision_diff import build_report_revision_diff_payload
from werkzeug.exceptions import Forbidden, HTTPException

from frontend.auth import auth_required
from frontend.cache_models import PagingData
from frontend.core_api import CoreApi
from frontend.data_persistence import DataPersistenceLayer
from frontend.filters import render_count, render_datetime
from frontend.log import logger
from frontend.utils.form_data_parser import parse_formdata
from frontend.utils.router_helpers import is_htmx_request
from frontend.views.base_view import BaseView
from frontend.views.discussion_views import discussion_preview


class ReportItemView(BaseView):
    model = ReportItem
    preserve_form_error_status = True
    icon = "presentation-chart-bar"
    htmx_list_template = "analyze/report_table.html"
    htmx_update_template = "analyze/report.html"
    edit_template = "analyze/report_view.html"
    default_template = "analyze/index.html"

    base_route = "analyze.analyze"
    edit_route = "analyze.report"

    @classmethod
    def get_object_by_id(cls, object_id: str) -> ReportEditor | None:
        return DataPersistenceLayer().get_object(ReportEditor, object_id)

    @classmethod
    def get_form_action(cls, object_id: str = "0") -> str:
        return cls.get_edit_route(report_id=object_id)

    @classmethod
    def _get_object_key(cls) -> str:
        return "report_id"

    @classmethod
    def get_columns(cls) -> list[dict[str, Any]]:
        return [
            {"title": "Title", "field": "title", "sortable": True, "renderer": None},
            {"title": "Created", "field": "created", "sortable": True, "renderer": render_datetime, "render_args": {"field": "created"}},
            {"title": "Type", "field": "report_item_type", "sortable": False, "renderer": None},
            {
                "title": "Stories",
                "field": "stories",
                "sortable": True,
                "renderer": render_count,
                "render_args": {"field": "stories"},
            },
        ]

    @staticmethod
    def _normalize_attribute_value(value: Any) -> str:
        if isinstance(value, list):
            return ",".join(str(item) for item in value if item)
        return "" if value is None else str(value)

    @classmethod
    def _parse_form_attributes(cls, attributes: dict[str, Any]) -> dict[str, Any]:
        return {key: cls._normalize_attribute_value(value) for key, value in attributes.items()}

    @staticmethod
    def _normalize_story_ids(stories: Any) -> list[str]:
        values = stories if isinstance(stories, list) else [stories]
        return list(dict.fromkeys(str(story_id) for story_id in values if story_id))

    @classmethod
    def _normalize_form_data(cls, form_data: dict[str, Any]) -> dict[str, Any]:
        form_data = dict(form_data)
        form_data.pop("continue_to_publish", None)
        form_data.pop("add_story", None)
        form_data.pop("story_context", None)

        if story_ids := form_data.pop("story_ids", None):
            form_data.setdefault("stories", story_ids)

        if "stories" in form_data:
            form_data["stories"] = cls._normalize_story_ids(form_data["stories"])

        attributes = form_data.get("attributes", {})
        form_data["attributes"] = cls._parse_form_attributes(attributes if isinstance(attributes, dict) else {})

        return cls.model.model_validate(form_data).model_dump(exclude_unset=True)

    @classmethod
    def _get_normalized_form_data_from(cls, submitted_data: Any) -> dict[str, Any]:
        form_data = parse_formdata(submitted_data)
        if story_ids := submitted_data.getlist("story_ids"):
            form_data["story_ids"] = story_ids
        return cls._normalize_form_data(form_data)

    @classmethod
    def _get_normalized_form_data(cls) -> dict[str, Any]:
        return cls._get_normalized_form_data_from(request.form)

    @classmethod
    def _get_normalized_request_values(cls) -> dict[str, Any]:
        return cls._get_normalized_form_data_from(request.values)

    @classmethod
    def _apply_form_data_to_report(cls, report: ReportItem, form_data: dict[str, Any]) -> ReportItem:
        if "title" in form_data:
            report.title = form_data["title"]
        if "report_item_type_id" in form_data:
            report.report_item_type_id = form_data["report_item_type_id"]

        if request.method in {"POST", "PUT"}:
            report.completed = form_data.get("completed", report.completed)
        if isinstance(form_data.get("attributes"), dict):
            for group in report.grouped_attributes or []:
                for attribute in group.attributes:
                    if attribute.id is None:
                        continue
                    attribute_key = str(attribute.id)
                    if attribute_key not in form_data["attributes"]:
                        continue
                    attribute.value = form_data["attributes"][attribute_key]

        return report

    @classmethod
    def _apply_story_ids_to_report(cls, report: ReportItem, story_ids: Any) -> list[str]:
        dpl = DataPersistenceLayer()
        submitted_ids = cls._normalize_story_ids(story_ids)
        # The editor already classified every linked ID, including those omitted from its readable cards.
        known_ids = set(report.stories or ()) if isinstance(report, ReportEditor) else set()
        missing_ids = [story_id for story_id in submitted_ids if story_id not in known_ids]
        report.stories = submitted_ids
        report.story_context = dict(report.story_context or {})
        creating = cls.is_create_object_id(report.id)
        # Keep ID queries below proxy URL limits and Core's collection page limit.
        for batch in batched(missing_ids, 50):
            paging_data = PagingData(query_params={"story_ids": list(batch), "limit": str(len(batch)), "no_count": "true"})
            try:
                selected_stories = dpl.get_objects(Story, paging_data, use_cache=False)
            except ValueError:
                logger.exception("Failed to load selected stories for report")
                if creating:
                    abort(502, description="Unable to load selected stories.")
                break
            except HTTPException as error:
                if creating or error.code not in {403, 404, 502, 503, 504}:
                    raise
                break
            stories_by_id = {story.id: story for story in selected_stories}
            if creating and any(story_id not in stories_by_id for story_id in batch):
                abort(404, description="Selected story not found.")
            report.story_context.update((story_id, stories_by_id[story_id]) for story_id in batch if story_id in stories_by_id)
        return [story_id for story_id in missing_ids if story_id not in report.story_context]

    @staticmethod
    def _stage_story_action(report: ReportItem, selections: dict[str, list[str]]) -> None:
        """Change only this response's form values. Save owns the revision-checked Core write."""
        action = request.args["story_action"]
        if action == "remove_all":
            report.stories = []
            for selected in selections.values():
                selected.clear()
            return

        source = request.values.get("source_field")
        target = request.values.get("target_field")
        story_id = request.values.get("story") or request.form.get(f"add_story[{target}]")
        if not story_id or story_id not in (report.stories or []):
            abort(400)
        if action == "remove":
            report.stories = [member for member in report.stories or [] if member != story_id]
            for selected in selections.values():
                if story_id in selected:
                    selected.remove(story_id)
        elif action in {"move", "reuse"} and target in selections:
            destination = selections[target]
            if target != source and story_id in destination:
                return
            if action == "move":
                # A field move affects just that placement. A move from the pool replaces all placements.
                for field, selected in selections.items():
                    if (not source or source == field) and story_id in selected:
                        selected.remove(story_id)
            if story_id not in destination:
                index = request.form.get("position", len(destination), type=int)
                destination.insert(max(0, min(index, len(destination))), story_id)
        elif action in {"up", "down", "unassign"} and source in selections and story_id in selections[source]:
            selected = selections[source]
            index = selected.index(story_id)
            selected.remove(story_id)
            if action != "unassign":
                selected.insert(max(0, index + (1 if action == "down" else -1)), story_id)
        else:
            abort(400)

    @classmethod
    def _story_context(cls, report: ReportItem, stage: bool) -> dict[str, Any]:
        fields = {attr.id: attr for group in report.grouped_attributes or [] for attr in group.attributes if attr.type == "STORY" and attr.id}
        members = set(report.stories or [])
        selections = {
            key: list(dict.fromkeys(story.strip() for story in (attr.value or "").split(",") if story.strip() in members))
            for key, attr in fields.items()
        }
        if stage:
            cls._stage_story_action(report, selections)
        placements: dict[str, list[str]] = {story: [] for story in report.stories or []}
        for key, selected in selections.items():
            for story in selected:
                placements[story].append(fields[key].title or key)
        return {"story_fields": fields, "selections": selections, "placements": placements}

    @classmethod
    def get_extra_context(cls, base_context: dict[str, Any]) -> dict[str, Any]:
        stage = request.endpoint == "analyze.report_stories"
        # Apply submitted values before the optional metadata requests below, so a failed request can't revert them.
        if report := base_context.get("report"):
            try:
                submitted_data = cls._get_normalized_form_data() if stage else cls._get_normalized_request_values()
                report = cls._apply_form_data_to_report(report, submitted_data)
                if (cls.is_create_object_id(report.id) or request.method in {"POST", "PUT"}) and "stories" in submitted_data:
                    base_context["unavailable_story_ids"] = cls._apply_story_ids_to_report(report, submitted_data["stories"])
            except HTTPException:
                raise
            except Exception:
                logger.exception("Error applying submitted values for ReportItemView")
                if stage:
                    abort(400)
            base_context["report"] = report
            base_context.update(cls._story_context(report, stage))
            if stage and is_htmx_request():
                return base_context

        try:
            dpl = DataPersistenceLayer()
            report_types = dpl.get_objects(ReportTypes)
            base_context["report_types"] = report_types
            base_context["current_search"] = request.args.get("search", "")
            base_context["current_completed_filter"] = request.args.get("completed", "")
            base_context["current_report_item_type_filter"] = request.args.get("report_item_type_id", "")

            report = base_context.get("report")
            if report:
                if report.id and not cls.is_create_object_id(report.id):
                    base_context["comment_preview"] = discussion_preview("report", str(report.id))
                if review_run := request.args.get("review_run"):
                    from frontend.views.analyst_review_views import AnalystReviewView

                    if report.id and AnalystReviewView.report_review_state(review_run, str(report.id)):
                        base_context["analyst_review_run"] = review_run
                        base_context["form_action"] = url_for(
                            "analyze.report",
                            report_id=report.id,
                            review_run=review_run,
                        )
                if (
                    cls.is_create_object_id(report.id)
                    or base_context.get("analyst_review_run")
                    or "PUBLISH_ACCESS" not in (current_user.permissions or [])
                ):
                    base_context["existing_products"] = []
                else:
                    base_context["existing_products"] = [
                        {
                            "id": product.id,
                            "name": f"{product.title} ({product.product_type_title})",
                        }
                        for product in dpl.get_objects(ProductChoice)
                        if product.id
                    ]
            else:
                base_context["existing_products"] = []

            base_context["actions"] = cls.get_report_actions()
        except HTTPException:
            raise
        except Exception:
            logger.exception("Error getting extra context for ReportItemView")

        return base_context

    @classmethod
    def get_report_actions(cls) -> list[dict[str, Any]]:
        return [
            {
                "label": "Clone Report",
                "icon": "document-duplicate",
                "method": "post",
                "url": url_for("analyze.clone_report", report_id=""),
                "hx_target": "#report",
                "hx_swap": "outerHTML",
            },
            {"label": "Edit", "class": "btn-primary", "icon": "pencil-square", "url": url_for(cls.edit_route, report_id=""), "type": "link"},
            {
                "label": "Delete",
                "icon": "trash",
                "class": "btn-error",
                "method": "delete",
                "url": url_for(cls.edit_route, report_id=""),
                "hx_target_error": "#notification-bar",
                "hx_target": "#report",
                "hx_swap": "outerHTML",
                "type": "button",
                "confirm": "Are you sure you want to delete this item?",
            },
        ]

    @staticmethod
    @auth_required()
    def clone_report(report_id: str) -> tuple[str, int] | ResponseReturnValue:
        if not report_id:
            return abort(400, description="No report ID provided for cloning.")
        CoreApi().clone_report(report_id)
        return ReportItemView.list_view()

    @staticmethod
    @auth_required()
    def cti_dialog(report_id: str) -> tuple[str, int]:
        payload = CoreApi().api_get(f"/analyze/report-items/{report_id}/cti") or {"item_type": "report", "item_id": report_id, "iocs": []}
        return render_template("shared/cti_dialog.html", cti=CTIResponse.model_validate(payload)), 200

    @staticmethod
    @auth_required()
    def trigger_bot_action(report_id: str | None = None) -> ResponseReturnValue:
        bot_id = request.form.get("bot_id")
        if not bot_id:
            return make_response(ReportItemView.render_response_notification({"error": "Bot identifier is required."}), 400)
        if report_id:
            payload = {"report_id": report_id, "bot_id": bot_id}
        elif report_ids := request.form.getlist("report_ids"):
            payload = {"report_ids": report_ids, "bot_id": bot_id}
        else:
            return make_response(ReportItemView.render_response_notification({"error": "No reports selected for bot action."}), 400)

        response = CoreApi().api_post("/analyze/report-items/botactions", json_data=payload)
        status = 200 if getattr(response, "ok", False) else 400
        return make_response(ReportItemView.get_notification_from_response(response), status)

    @classmethod
    @auth_required()
    def stage_stories(cls, report_id: str) -> tuple[str, int]:
        context = cls.get_create_context() if cls.is_create_object_id(report_id) else cls.get_item_context(report_id)
        if not context.get("report"):
            abort(404)
        return render_template("analyze/story_updates.html" if is_htmx_request() else cls.get_edit_template(), **context), 200

    def post(self, *args: Any, **kwargs: Any) -> tuple[str, int] | ResponseReturnValue:
        object_id = self._get_object_id(kwargs) or "0"
        # A tab opened before an upgrade can submit an editor action to the Save URL.
        if "story_action" in request.args or {"layout_switch", "remove_story_id", "remove_all_stories"}.intersection(request.form):
            return self.handle_submit_error(
                object_id, error=gettext("The editor changed. Nothing was saved. Review your draft and try again.")
            )
        if request.form.get("_action") == "delete":
            return self.delete_view(object_id) if not self.is_create_object_id(object_id) else abort(405)
        return self.update_view_table(object_id=object_id)

    def put(self, **kwargs: Any) -> tuple[str, int] | ResponseReturnValue:
        object_id = self._get_object_id(kwargs)
        if object_id is None:
            return abort(405)
        return self.update_view_table(object_id=object_id)

    @staticmethod
    @auth_required()
    def versions_view(report_id: str) -> tuple[str, int] | Response:
        """Display revision history for a report"""
        if not report_id:
            return abort(400, description="No report ID provided.")

        # Get report data
        report = DataPersistenceLayer().get_object(ReportItem, report_id)
        if not report:
            return abort(404, description="Report not found.")

        # Get revisions from core API
        revisions_data = CoreApi().api_get(f"/analyze/report-items/{report_id}/revisions")
        revisions = revisions_data.get("items", []) if revisions_data else []

        context = {
            "report": report,
            "revisions": revisions,
        }

        return render_template("analyze/report_versions.html", **context), 200

    @classmethod
    def handle_submit_error(cls, object_id: str, error: str | None = None, resp_obj: dict[str, Any] | None = None) -> tuple[str, int]:
        if cls.is_create_object_id(object_id):
            return cls.render_submitted_form_error(object_id, error=error, resp_obj=resp_obj)
        try:
            editor = DataPersistenceLayer().get_object(ReportEditor, object_id, use_cache=False)
        except Forbidden:
            # Access may have changed since the form was opened. Render only what the user submitted.
            draft = cls._submitted_form_model(object_id)
            return render_template(
                cls.get_edit_template(),
                report=draft,
                form_action=cls.get_form_action(object_id),
                submit_text="Update Report",
                error=gettext("You no longer have permission to read this Report. Your submitted changes are shown below."),
                unavailable_story_ids=draft.stories if isinstance(draft, ReportItem) else [],
            ), 403
        context = cls.get_update_context(object_id, model_instance=editor or cls._submitted_form_model(object_id), error=error)
        context["conflict"] = bool(resp_obj and resp_obj.get("status") == 409)
        return render_template(cls.get_edit_template(), **context), 409 if context["conflict"] else 400

    @classmethod
    def handle_submit_success(cls, object_id: str, core_response: dict[str, Any]) -> ResponseReturnValue:
        if warning := core_response.get("warning"):
            flash(warning, "warning")
        else:
            cls.add_flash_notification(core_response)
        return cls.redirect_htmx(cls.get_submit_redirect_target(object_id, core_response))

    @classmethod
    def get_submit_redirect_target(cls, object_id: str, core_response: dict[str, Any]) -> str:
        response_object_id = core_response.get("id", object_id)
        if review_run := request.args.get("review_run"):
            from frontend.views.analyst_review_views import AnalystReviewView

            if AnalystReviewView.report_review_state(review_run, response_object_id):
                if request.form.get("continue_to_publish") == "true" and (
                    target := AnalystReviewView.complete_report_review(review_run, response_object_id)
                ):
                    return target
                return url_for("analyze.report", report_id=response_object_id, review_run=review_run)
        if not cls.is_create_object_id(object_id):
            try:
                if cls.get_object_by_id(response_object_id) is None:
                    return cls.get_base_route()
            except Forbidden:
                return cls.get_base_route()
        return cls.get_edit_route(report_id=response_object_id)

    @staticmethod
    @auth_required()
    def diff_view(report_id: str, from_rev: int, to_rev: int) -> tuple[str, int] | Response:
        """Display diff between two revisions"""
        if not report_id:
            return abort(400, description="No report ID provided.")

        core_api = CoreApi()
        from_revision = core_api.api_get(f"/analyze/report-items/{report_id}/revisions/{from_rev}")
        to_revision = core_api.api_get(f"/analyze/report-items/{report_id}/revisions/{to_rev}")
        if not from_revision or not to_revision:
            return abort(404, description="Revision not found.")

        report_title = to_revision.get("data", {}).get("title") or from_revision.get("data", {}).get("title")
        diff = build_report_revision_diff_payload(report_id, report_title, from_revision, to_revision)

        context = {
            "diff": diff,
            "from_rev": from_rev,
            "to_rev": to_rev,
            "report_id": report_id,
        }

        return render_template("analyze/report_diff.html", **context), 200
