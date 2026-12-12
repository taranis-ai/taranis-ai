from flask import Blueprint, Flask, request
from flask.views import MethodView
from flask_jwt_extended import current_user

from core.config import Config
from core.log import logger
from core.managers.auth_manager import auth_required
from core.managers.db_manager import db
from core.managers.decorators import validate_json
from core.managers.realtime_publisher import realtime_publisher
from core.model.news_item_conflict import ImportArticles, NewsItemConflict
from core.model.story import Story
from core.model.story_conflict import EDITABLE_STORY_FIELDS, StoryConflict
from core.service.cache_invalidation import SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS, invalidate_frontend_cache_on_success
from core.service.news_item_conflict import NewsItemConflictService, can_access_incoming, review_version, visible_story_conflicts


class StoryConflicts(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self, story_id=None):
        conflicts = [
            draft.editor_form(story.to_worker_dict(), version) for draft, story, version in visible_story_conflicts(current_user, story_id)
        ]
        if story_id:
            return (conflicts[0], 200) if conflicts else ({"error": "No conflict found"}, 404)
        return {"conflicts": conflicts}, 200

    @auth_required("ASSESS_UPDATE")
    @validate_json
    def put(self, story_id=None):
        if not story_id or not isinstance(request.json, dict) or not isinstance(resolution := request.json.get("resolution"), dict):
            return {"error": "Invalid story resolution"}, 400
        conflict = StoryConflict.get(story_id)
        story = Story.get(story_id)
        if not story or not conflict:
            return {"error": "No conflict found"}, 404
        version = review_version(conflict, [story], current_user, write=True)
        if not version:
            return {"error": "User is not allowed to resolve this conflict"}, 403
        if request.json.get("version") != version:
            return {"error": "Conflict changed. Reload before resolving."}, 409

        data = {k: v for k, v in (conflict.incoming_story | resolution).items() if k in EDITABLE_STORY_FIELDS}
        if not can_access_incoming(data, current_user, write=True):
            return {"error": "User is not allowed to import this content"}, 403
        try:
            articles = ImportArticles.lookup(data.get("news_items", []))
        except ValueError:
            return {"error": "Invalid or ambiguous article data"}, 400
        if articles.fresh and "ASSESS_CREATE" not in current_user.get_permissions():
            return {"error": "Creating articles is not allowed"}, 403
        data["id"] = story.id
        db.session.delete(conflict)
        if any(item.story_id != story.id for item in articles.matches.values()):
            return Story.handle_conflicting_news_items(data, articles, conflict.replace_membership, reviewed=True)
        response, code = story.apply_import(data, articles, user=current_user, replace=conflict.replace_membership)
        if code != 200:
            db.session.rollback()
        invalidate_frontend_cache_on_success(code, scopes=(SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS), object_ids={"story": story_id})
        return response, code


class NewsItemConflicts(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self):
        return {"items": NewsItemConflictService.visible(current_user)}, 200

    @auth_required("ASSESS_UPDATE")
    @validate_json
    def post(self):
        return self.resolve(replace=False)

    @auth_required("ASSESS_UPDATE")
    @validate_json
    def put(self):
        return self.resolve(replace=True)

    def resolve(self, replace: bool):
        if not isinstance(request.json, dict):
            return {"error": "Invalid conflict resolution"}, 400
        result, code = NewsItemConflictService.resolve(request.json, current_user, replace)
        if code == 200:
            realtime_publisher.assess_changed()
        invalidate_frontend_cache_on_success(code, scopes=(SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS))
        return result, code


class StoryInfo(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self, story_id):
        stories, _ = Story.get_visible_bulk([story_id], current_user)
        if (story := next(iter(stories), None)) and all(
            item.tlp_level.value in current_user.get_highest_tlp().get_accessible_levels() for item in story.news_items
        ):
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

    conflicts_bp.add_url_rule("/conflicts/stories", view_func=StoryConflicts.as_view("story_conflicts"))
    conflicts_bp.add_url_rule("/conflicts/stories/<string:story_id>", view_func=StoryConflicts.as_view("story_conflict"))
    conflicts_bp.add_url_rule("/conflicts/news-items", view_func=NewsItemConflicts.as_view("news_item_conflicts"))
    conflicts_bp.add_url_rule("/story-summary/<string:story_id>", view_func=StoryInfo.as_view("story_summary"))
    conflicts_bp.add_url_rule("/conflicts/clear", view_func=ConflictStore.as_view("clear_conflicts"))

    app.register_blueprint(conflicts_bp)
