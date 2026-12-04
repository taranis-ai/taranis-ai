from time import time

from flask import Blueprint, Flask, jsonify, request, url_for
from flask.views import MethodView
from models.llm import LLM_API_FORMATS
from models.llm_catalog import LLMModelCatalogQuery
from models.queue_suspension import QueueState
from pydantic import ValidationError
from sqlalchemy.exc import NoResultFound

from core.config import Config
from core.managers import queue_manager
from core.managers.auth_manager import auth_required
from core.managers.db_manager import db
from core.managers.realtime_publisher import realtime_publisher
from core.model.settings import Settings
from core.service.admin import AdminService
from core.service.cache_invalidation import cache_invalidation_service, invalidate_frontend_cache_on_success
from core.service.llm_catalog import get_model_suggestions
from core.service.news_item_tag import NewsItemTagService
from core.service.story import StoryService


class DeleteTags(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    def post(self):
        response, status = NewsItemTagService.delete_all()
        invalidate_frontend_cache_on_success(status, full=True)
        return response, status


class DeleteStories(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    def post(self):
        response, status = StoryService.delete_all()
        invalidate_frontend_cache_on_success(status, full=True)
        return response, status


class UngroupStories(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    def post(self):
        return {"error": "TODO IMPLEMENT"}, 501


class ResetDatabase(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    def post(self):
        return {"error": "TODO IMPLEMENT"}, 501


class CollectorControl(MethodView):
    @auth_required()
    def get(self):
        try:
            state = Settings.get_collector_state()
        except NoResultFound:
            return {"error": "Collector status unavailable."}, 503
        response = state.model_dump()
        if state.stopped and request.args.get("progress") == "true":
            response["job_count"] = queue_manager.queue_manager.active_collector_count()
        return response, 200

    @auth_required("ADMIN_OPERATIONS")
    def post(self, action: str):
        entry = Settings.get_settings_entry(for_update=True)
        if entry is None:
            return {"error": "Collector status unavailable."}, 503
        state = Settings.get_collector_state()
        stop = action == "stop"
        manager = queue_manager.queue_manager
        if action == "confirm-interruption":
            if not state.stopped or manager.active_collector_count(confirm_workers=True) != 0:
                return {"error": "Confirmation requires a reachable, stopped queue with no registered active jobs."}, 409
            db.session.commit()
            realtime_publisher.publish("global:events", "collectors.changed", "updated")
            return self._stop_response(0)
        changed = state.stopped != stop
        if changed:
            if not stop and manager.active_collector_count() != 0:
                return {"error": "Resume after the collector queue is reachable and interruptions are confirmed."}, 409
            state = QueueState(stopped=stop, resumed_at=state.resumed_at if stop else time())
            # A missing key closes admission until Core restores the committed state, even after a crash.
            if not manager.set_queue_state("collectors", None) and not stop:
                return {"error": "Collector queue unavailable. Retry Resume collectors."}, 503
            entry.settings = {**entry.settings, "collector_state": state.model_dump()}
            db.session.commit()
            state = Settings.get_collector_state(for_update=True)

        # Repeated actions also repair a broker write interrupted after the database commit.
        synced = manager.set_queue_state("collectors", state)
        if state.stopped:
            response = self._stop_response(manager.interrupt_collector_jobs() if synced else None)
        elif synced:
            response = {"message": "Collection is enabled."}, 200
        else:
            response = {"message": "Resume saved. Collection will resume when the collector queue recovers."}, 202
        db.session.commit()
        if changed:
            realtime_publisher.publish("global:events", "collectors.changed", "updated")
        return response

    @staticmethod
    def _stop_response(remaining: int | None):
        duration = "Collection stays stopped until an administrator selects Resume collectors."
        if remaining is None:
            return {"message": f"{duration} Queue stop unconfirmed. Retry interruption."}, 202
        if remaining:
            return {"message": f"{duration} Waiting for active jobs to stop."}, 202
        return {"message": f"{duration} No collectors are running."}, 200


class ClearQueues(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    def post(self):
        queue_manager.queue_manager.clear_queues()
        return {"message": "All queues cleared"}, 200


class CacheInvalidate(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    def post(self):
        payload = request.get_json(silent=True) or {}
        mode = payload.get("mode")

        if mode == "all":
            deleted = cache_invalidation_service.invalidate_all()
            return {"message": "Frontend cache invalidated", "deleted": deleted, "mode": mode}, 200

        if mode == "model":
            if not (model_name := str(payload.get("model") or "").strip()):
                return {"error": "model is required for mode=model"}, 400
            deleted = cache_invalidation_service.invalidate_model(model_name, payload.get("object_id"))
            return jsonify({"message": "Frontend model cache invalidated", "deleted": deleted, "mode": mode, "model": model_name}), 200

        if mode == "scope":
            if not (scope_name := str(payload.get("scope") or "").strip()):
                return {"error": "scope is required for mode=scope"}, 400
            if scope_name not in cache_invalidation_service.scope_names:
                return {"error": "Unknown scope"}, 400
            deleted = cache_invalidation_service.invalidate_scope(scope_name)
            return jsonify({"message": "Frontend cache scope invalidated", "deleted": deleted, "mode": mode, "scope": scope_name}), 200

        return {"error": "Invalid mode"}, 400


class RebuildStorySearchVectors(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    def post(self):
        count = StoryService.rebuild_search_vectors()
        return {"message": f"Rebuilt search vectors for {count} stories", "updated": count}, 200


class ExportStories(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    def get(self):
        return AdminService.export_stories(request.args)


class SettingsView(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    def get(self):
        settings_data, return_code = Settings.get_all_for_api({})
        settings_data["_links"] = {
            "delete_tags": url_for("settings.delete_tags"),
            "delete_stories": url_for("settings.delete_stories"),
            "ungroup_stories": url_for("settings.ungroup_all_stories"),
            "reset_database": url_for("settings.reset_database"),
            "clear_queues": url_for("settings.clear_queue"),
            "rebuild_story_search_vectors": url_for("settings.rebuild_story_search_vectors"),
            "export_stories": url_for("settings.export_stories"),
            "update_settings": url_for("settings.settings"),
        }

        return settings_data, return_code

    @auth_required("ADMIN_OPERATIONS")
    def put(self):
        if data := request.json:
            response, status = Settings.update(data)
            invalidate_frontend_cache_on_success(
                status, models=("settings", "bot", "core_health", "dashboard", "admin_menu_badges"), user_profiles=("*",)
            )
            return response, status
        return {"error": "No data provided"}, 400

    @auth_required("ADMIN_OPERATIONS")
    def post(self):
        if data := request.json:
            response, status = Settings.update(data)
            invalidate_frontend_cache_on_success(
                status, models=("settings", "bot", "core_health", "dashboard", "admin_menu_badges"), user_profiles=("*",)
            )
            return response, status
        return {"error": "No data provided"}, 400

    @auth_required("ADMIN_OPERATIONS")
    def patch(self):
        if data := request.json:
            response, status = Settings.update(data)
            invalidate_frontend_cache_on_success(
                status, models=("settings", "bot", "core_health", "dashboard", "admin_menu_badges"), user_profiles=("*",)
            )
            return response, status
        return {"error": "No data provided"}, 400


class LLMEndpoints(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    def post(self, endpoint_id: str | None = None):
        response, status = Settings.save_llm_endpoint(request.get_json(silent=True), endpoint_id)
        invalidate_frontend_cache_on_success(status, models=("settings", "bot", "core_health", "dashboard", "admin_menu_badges"))
        return jsonify(response), status


class LLMModelSuggestions(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    def get(self):
        try:
            query = LLMModelCatalogQuery.model_validate(
                {
                    "api_urls": {api_format: request.args.get(api_format, "") for api_format in LLM_API_FORMATS},
                    "processing_mode": request.args.get("processing_mode", "realtime"),
                }
            )
        except ValidationError:
            return {"error": "Invalid model suggestions request"}, 400
        suggestions = get_model_suggestions(query)
        return {api_format: [model.model_dump() for model in models] for api_format, models in suggestions.items()}, 200


class DeleteLLMEndpoint(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    def post(self, endpoint_id: str):
        response, status = Settings.save_llm_endpoint({}, endpoint_id, delete=True)
        invalidate_frontend_cache_on_success(status, models=("settings", "bot", "core_health", "dashboard", "admin_menu_badges"))
        return jsonify(response), status


class HragIndex(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    def get(self):
        from core.service.hrag.indexing import index_status

        return index_status(request.args.getlist("news_item_id")[:500]), 200

    @auth_required("ADMIN_OPERATIONS")
    def post(self):
        from models.hrag import IndexAction
        from pydantic import ValidationError

        from core.log import logger
        from core.managers.db_manager import db
        from core.service.hrag.indexing import activate, reprocess

        try:
            data = IndexAction.model_validate(request.get_json(silent=True)).model_dump()
        except ValidationError:
            return {"error": "Invalid HRAG index action"}, 400
        if not Config.HRAG_ENABLED:
            return {"error": "HRAG is disabled"}, 503
        try:
            if data.get("action") in {"reconcile", "backfill"}:
                job = queue_manager.queue_manager.enqueue_task("misc", "hrag_reconcile", job_timeout=720)
                return ({"message": "HRAG reconciliation queued"}, 202) if job else ({"error": "Queue unavailable"}, 503)
            if data.get("action") == "activate":
                result, status = activate(data.get("generation_id", ""))
            elif data.get("action") == "reprocess":
                result, status = reprocess(data.get("generation_id", ""))
            else:
                return {"error": "Unknown HRAG action"}, 400
            if status >= 400:
                db.session.rollback()
            return result, status
        except Exception:
            db.session.rollback()
            logger.exception("HRAG index action failed")
            return {"error": "HRAG index action failed"}, 503


def initialize(app: Flask):
    settings_bp = Blueprint("settings", __name__, url_prefix=f"{Config.APPLICATION_ROOT}api/settings")

    settings_bp.add_url_rule("/hrag", view_func=HragIndex.as_view("hrag"))
    settings_bp.add_url_rule("/delete-tags", view_func=DeleteTags.as_view("delete_tags"))
    settings_bp.add_url_rule("/delete-stories", view_func=DeleteStories.as_view("delete_stories"))
    settings_bp.add_url_rule("/ungroup-stories", view_func=UngroupStories.as_view("ungroup_all_stories"))
    settings_bp.add_url_rule("/reset-database", view_func=ResetDatabase.as_view("reset_database"))
    control = CollectorControl.as_view("collector_control")
    settings_bp.add_url_rule("/collectors", view_func=control, methods=["GET"])
    settings_bp.add_url_rule("/collectors/<any(stop,resume,'confirm-interruption'):action>", view_func=control, methods=["POST"])
    settings_bp.add_url_rule("/clear-queues", view_func=ClearQueues.as_view("clear_queue"))
    settings_bp.add_url_rule(
        "/rebuild-story-search-vectors",
        view_func=RebuildStorySearchVectors.as_view("rebuild_story_search_vectors"),
    )
    settings_bp.add_url_rule("/export-stories", view_func=ExportStories.as_view("export_stories"))
    settings_bp.add_url_rule("/settings", view_func=SettingsView.as_view("settings"))
    settings_bp.add_url_rule("/llm-endpoints", view_func=LLMEndpoints.as_view("llm_endpoints"))
    settings_bp.add_url_rule("/llm-model-suggestions", view_func=LLMModelSuggestions.as_view("llm_model_suggestions"))
    settings_bp.add_url_rule("/llm-endpoints/<string:endpoint_id>", view_func=LLMEndpoints.as_view("llm_endpoint"))
    settings_bp.add_url_rule("/llm-endpoints/<string:endpoint_id>/delete", view_func=DeleteLLMEndpoint.as_view("delete_llm_endpoint"))

    app.register_blueprint(settings_bp)
    app.add_url_rule(
        f"{Config.APPLICATION_ROOT}api/admin/cache/invalidate",
        view_func=CacheInvalidate.as_view("admin_cache_invalidate"),
        methods=["POST"],
    )
