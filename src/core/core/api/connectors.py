from flask import Blueprint, Flask, request
from flask.views import MethodView
from flask_jwt_extended import current_user
from sqlalchemy.exc import IntegrityError

from core.config import Config
from core.log import logger
from core.managers.auth_manager import auth_required
from core.managers.db_manager import db, handle_import_integrity_error
from core.managers.decorators import validate_json
from core.managers.realtime_publisher import realtime_publisher
from core.model.news_item_conflict import NewsItemConflict
from core.model.pending_conflict import ConflictAccess
from core.model.story import Story
from core.model.story_conflict import StoryConflict
from core.service.cache_invalidation import SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS, invalidate_frontend_cache_on_success
from core.service.news_item_conflict import NewsItemConflictService


class StoryConflicts(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self, story_id=None):
        conflicts = [conflict.editor_form(story) for story, conflict in StoryConflict.visible(ConflictAccess(current_user), story_id)]
        if story_id:
            return (conflicts[0], 200) if conflicts else ({"error": "No pending conflict"}, 404)
        return {"conflicts": conflicts}, 200

    @auth_required("ASSESS_UPDATE")
    @validate_json
    def put(self, story_id):
        if not isinstance(request.json, dict) or not request.json:
            return {"error": "Invalid JSON payload"}, 400
        if not story_id:
            return {"error": "No story_id provided"}, 400
        resolved_story = request.json.get("resolution")
        if not isinstance(resolved_story, dict):
            return {"error": "Missing story resolution"}, 400
        version = request.json.get("version")
        if not isinstance(version, str) or not version:
            return {"error": "Reload the conflict before resolving it."}, 409
        response, code = StoryConflict.resolve(story_id, version, resolved_story, user=current_user)
        if code == 200:
            NewsItemConflictService.reevaluate_conflicts()
        invalidate_frontend_cache_on_success(code, scopes=(SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS), object_ids={"story": story_id})
        return response, code


class NewsItemConflicts(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self):
        return {"items": list(NewsItemConflict.visible_forms(ConflictAccess(current_user)))}, 200

    @auth_required("ASSESS_UPDATE")
    @validate_json
    def post(self):
        data_json = request.json
        if not isinstance(data_json, dict) or not data_json:
            return {"error": "No NewsItems in JSON Body"}, 422

        result, code = NewsItemConflictService.add_news_items_and_clear_from_store(data_json, current_user)
        if code != 200:
            return result, code

        realtime_publisher.assess_changed()
        invalidate_frontend_cache_on_success(code, scopes=(SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS))
        return result, 200

    @auth_required("ASSESS_UPDATE")
    @validate_json
    def put(self):
        data = request.json
        if not data:
            return {"error": "Missing story_ids or news_item_ids"}, 400
        result, code = NewsItemConflictService.ingest_incoming_ungroup_internal_clear_store(data, current_user)
        if 200 <= code < 300:
            realtime_publisher.assess_changed()
        invalidate_frontend_cache_on_success(code, scopes=(SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS))
        return result, code


class StoryInfo(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self, story_id):
        stories, _ = Story.get_visible_bulk([story_id], current_user)
        if (story := next(iter(stories), None)) and ConflictAccess(current_user).permits_articles(story):
            is_misp_story = any(attribute.key == "misp_event_uuid" for attribute in story.attributes)
            news_item_data = [{"title": item.title, "id": item.id} for item in story.news_items if hasattr(item, "title")]
            return {
                "id": story.id,
                "title": story.title,
                "is_misp_story": is_misp_story,
                "news_item_count": len(story.news_items),
                "relevance": story.relevance,
                "news_item_data": news_item_data,
            }, 200
        return {"error": "Story not found"}, 404


class ConflictStore(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    def post(self):
        db.session.execute(db.delete(StoryConflict))
        db.session.execute(db.delete(NewsItemConflict))
        db.session.commit()
        logger.info("Cleared all conflicts from the store.")
        return {"message": "All conflicts cleared"}, 200


def initialize(app: Flask):
    conflicts_bp = Blueprint("connectors", __name__, url_prefix=f"{Config.APPLICATION_ROOT}api/connectors")

    conflicts_bp.register_error_handler(IntegrityError, handle_import_integrity_error)
    conflicts_bp.add_url_rule("/conflicts/stories", view_func=StoryConflicts.as_view("story_conflicts"), methods=["GET"])
    conflicts_bp.add_url_rule("/conflicts/stories/<string:story_id>", view_func=StoryConflicts.as_view("story_conflict"), methods=["GET"])
    conflicts_bp.add_url_rule(
        "/conflicts/stories/<string:story_id>/resolve", view_func=StoryConflicts.as_view("resolve_story_conflict"), methods=["PUT"]
    )
    conflicts_bp.add_url_rule("/conflicts/news-items", view_func=NewsItemConflicts.as_view("news_item_conflicts"), methods=["GET"])
    conflicts_bp.add_url_rule(
        "/conflicts/news-items/resolve", view_func=NewsItemConflicts.as_view("resolve_news_item_conflict"), methods=["POST", "PUT"]
    )
    conflicts_bp.add_url_rule("/story-summary/<string:story_id>", view_func=StoryInfo.as_view("story_summary"))
    conflicts_bp.add_url_rule("/conflicts/clear", view_func=ConflictStore.as_view("clear_conflicts"))

    app.register_blueprint(conflicts_bp)
