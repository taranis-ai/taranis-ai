from typing import Any
from urllib.parse import unquote, urlparse

from flask import Blueprint, Flask, Response, request
from flask.views import MethodView
from flask_jwt_extended import current_user
from models.assess import (
    ASSESS_FILTER_KEYS,
    ASSESS_FILTER_MULTI_KEYS,
    AnalystReviewActionPayload,
    AssessSearchFilters,
    NewsItemUngroupPayload,
    StoryBookmarkCreatePayload,
    StoryBookmarkMembershipPayload,
    StoryBookmarkOrderPayload,
    StoryBookmarkStoryPayload,
    StoryBookmarkUpdatePayload,
    StoryGroupPayload,
    StoryNewsItemOrderPayload,
    StorySelection,
    StoryUpdatePayload,
)
from pydantic import ValidationError
from werkzeug.utils import secure_filename

from core.api.utils import request_id_list
from core.config import Config
from core.log import logger
from core.managers import queue_manager
from core.managers.auth_manager import auth_required
from core.managers.decorators import extract_args, validate_json
from core.managers.realtime_publisher import realtime_publisher
from core.model import bot, connector, news_item, news_item_tag, osint_source, report_item, story
from core.model.filter_data import FilterData
from core.model.news_item_attachment import NewsItemAttachment
from core.model.revision import check_edit_revision
from core.model.story_conflict import StoryConflict
from core.service.analyst_review import AnalystReviewService
from core.service.assess_asset_matches import asset_filter_lists, story_asset_evidence
from core.service.cache_invalidation import (
    SCOPE_ASSESS_VIEWS,
    SCOPE_REPORT_VIEWS,
    SCOPE_STORY_REPORT_VIEWS,
    SCOPE_STORY_VIEWS,
    invalidate_frontend_cache_on_success,
)
from core.service.cti import CTIService
from core.service.news_item import NewsItemService
from core.service.simple_web_collector import get_simple_web_collector_url
from core.service.story import StoryService


def _validation_error_response(exc: ValidationError) -> tuple[dict[str, str], int]:
    message = exc.errors()[0].get("msg", "Invalid request payload") if exc.errors() else "Invalid request payload"
    return {"error": str(message)}, 400


class OSINTSourceGroupsList(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self):
        return osint_source.OSINTSourceGroup.get_all_for_assess_api(user=current_user)


class OSINTSourcesList(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self):
        return osint_source.OSINTSource.get_all_for_assess_api(user=current_user)


class NewsItems(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self):
        filter_keys = ["search", "read", "important", "relevant", "in_analyze", "range", "sort"]
        filter_args: dict[str, str | int] = {k: v for k, v in request.args.items() if k in filter_keys}

        filter_args["limit"] = min(int(request.args.get("limit", 20)), 1000)
        page = int(request.args.get("page", 0))
        filter_args["offset"] = min(int(request.args.get("offset", page * filter_args["limit"])), (2**31) - 1)
        return news_item.NewsItem.get_all_for_api(filter_args, user=current_user)

    @auth_required("ASSESS_CREATE")
    @validate_json
    def post(self):
        data_json = request.json
        if not data_json:
            return {"error": "No NewsItems in JSON Body"}, 422

        data_json["osint_source_id"] = "manual"
        result, status = story.Story.add_single_news_item(data_json, current_user)
        if 200 <= status < 300:
            realtime_publisher.assess_changed()
        invalidate_frontend_cache_on_success(status, scopes=(SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS))
        return result, status


class NewsItemFetch(MethodView):
    @staticmethod
    def _is_supported_web_url(url: str) -> bool:
        parsed_url = urlparse(url)
        return parsed_url.scheme in {"http", "https"} and bool(parsed_url.netloc)

    @auth_required("ASSESS_CREATE")
    def post(self):
        request_payload = request.get_json(silent=True)
        if not isinstance(request_payload, dict):
            return {"error": "Couldn't create News Item"}, 400

        parameters = request_payload
        url = get_simple_web_collector_url(parameters)
        if not self._is_supported_web_url(url):
            return {"error": "A valid http or https URL is required"}, 400

        return queue_manager.queue_manager.fetch_single_news_item(parameters, current_user.id)


class NewsItemFetchStatus(MethodView):
    @auth_required("ASSESS_CREATE")
    def get(self, fetch_id):
        return queue_manager.queue_manager.get_url_import(fetch_id, current_user.id)


class NewsItem(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self, item_id: str):
        return news_item.NewsItem.get_for_api(item_id, current_user)

    @auth_required("ASSESS_UPDATE")
    @validate_json
    def put(self, item_id: str):
        response, code = NewsItemService.update(item_id, request.json, current_user)
        if 200 <= code < 300:
            realtime_publisher.assess_changed()
        invalidate_frontend_cache_on_success(code, scopes=(SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS), object_ids={"news_item": item_id})
        return response, code

    @auth_required("ASSESS_UPDATE")
    @validate_json
    def patch(self, item_id: str):
        response, code = NewsItemService.update(item_id, request.json, current_user)
        if 200 <= code < 300:
            realtime_publisher.assess_changed()
        invalidate_frontend_cache_on_success(code, scopes=(SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS), object_ids={"news_item": item_id})
        return response, code

    @auth_required("ASSESS_DELETE")
    def delete(self, item_id: str):
        response, code = NewsItemService.delete(item_id, current_user)
        if 200 <= code < 300:
            realtime_publisher.assess_changed()
        invalidate_frontend_cache_on_success(code, scopes=(SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS), object_ids={"news_item": item_id})
        return response, code


class AttachmentContent(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self, attachment_id: str):
        attachment = NewsItemAttachment.get(attachment_id)
        item = news_item.NewsItem.get(attachment.news_item_id) if attachment else None
        if not attachment or not item or not item.story or not item.allowed_to_read(current_user):
            return {"error": "Attachment not found"}, 404
        response = Response(
            attachment.data,
            mimetype=attachment.mime_type,
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )
        if attachment.is_image:
            response.headers["Content-Disposition"] = "inline"
        else:
            filename = secure_filename(attachment.filename or "") or attachment.id
            response.headers.set("Content-Disposition", "attachment", filename=filename)
        return response


class NewsItemCTI(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self, item_id: str):
        return CTIService.get_news_item_cti(item_id, current_user)


class UpdateNewsItemAttributes(MethodView):
    @auth_required("ASSESS_UPDATE")
    @validate_json
    def put(self, news_item_id: str):
        actor = story.Story.last_change_for_user(current_user)
        response, status = NewsItemService.update_attributes(news_item_id, request.json, actor=actor, user=current_user)
        # Attributes can change the Story's TLP, and so who may read it in Reports and Products.
        invalidate_frontend_cache_on_success(
            status, scopes=(SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS), object_ids={"news_item": news_item_id}
        )
        return response, status


class UpdateNewsItemTags(MethodView):
    @auth_required("ASSESS_UPDATE")
    @validate_json
    def put(self, news_item_id: str):
        item = news_item.NewsItem.get(news_item_id)
        if not item:
            return {"error": "NewsItem not found"}, 404
        if not item.allowed_with_acl(current_user, require_write_access=True) or (
            item.story and not item.story.allowed_to_update(current_user)
        ):
            return {"error": "User does not have write access to this news item"}, 403

        if "revision" in request.args:
            if not item.story or item.story_id != request.args.get("story_id"):
                return {"error": "Article ownership changed. Reload the story."}, 409
            if conflict := check_edit_revision(item.story, {"revision": request.args.get("revision", type=int)}):
                return conflict

        tags = request.json
        if not isinstance(tags, (list, dict)):
            return {"error": "Tags must be a list or object"}, 400

        response, status = NewsItemService.update_tags(item, tags, user=current_user)
        invalidate_frontend_cache_on_success(status, models=("story", "news_item", "report_item"), object_ids={"news_item": news_item_id})
        return response, status


class AssetFilterLists(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self):
        if "ASSETS_ACCESS" not in current_user.get_permissions() or not current_user.organization_id:
            return {"error": "Asset access required"}, 403
        return asset_filter_lists(current_user), 200


class StoryAssetMatches(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self, story_id: str):
        if "ASSETS_ACCESS" not in current_user.get_permissions() or not current_user.organization_id:
            return {"error": "Asset access required"}, 403
        try:
            filters = AssessSearchFilters.model_validate({k: v for k, v in request.args.items() if k.startswith("asset_")})
        except ValidationError as exc:
            return _validation_error_response(exc)
        evidence = story_asset_evidence(current_user, story_id, filters.model_dump())
        if not evidence:
            return {"error": "No visible asset matches."}, 404
        return {"items": evidence}, 200


class Stories(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self):
        try:
            raw_filters: dict[str, str | list[str]] = {}
            for key in ASSESS_FILTER_KEYS:
                if key not in request.args:
                    continue
                if key in ASSESS_FILTER_MULTI_KEYS:
                    values = request.args.getlist(key)
                    raw_filters[key] = [unquote(value) for value in values] if key == "tags" else values
                elif value := request.args.get(key):
                    raw_filters[key] = value

            filter_args: dict[str, Any] = AssessSearchFilters.model_validate(raw_filters).to_query_params()
            if filter_args.get("asset_match") and ("ASSETS_ACCESS" not in current_user.get_permissions() or not current_user.organization_id):
                return {"error": "Asset access required"}, 403
            filter_args.update({key: request.args[key] for key in ("no_count", "exclude_attr") if key in request.args})

            filter_args["limit"] = min(int(request.args.get("limit", 20)), 400)
            page = int(request.args.get("page", 0))
            offset = int(request.args.get("offset", page * filter_args["limit"]))
            filter_args["offset"] = min(offset, (2**31) - 1)

            return story.Story.get_by_filter_json(filter_args, current_user)
        except ValidationError as exc:
            return _validation_error_response(exc)
        except Exception:
            logger.exception("Failed to get Stories")
            return {"error": "Failed to get Stories"}, 400

    @auth_required("ASSESS_UPDATE")
    def post(self):
        data_json = request.get_json(silent=True)
        if not isinstance(data_json, dict) or not data_json:
            return {"error": "No story ids provided"}, 400
        story_ids = data_json.get("story_ids")
        payload = data_json.get("payload")
        if not isinstance(story_ids, list) or not story_ids:
            return {"error": "No story ids provided"}, 400
        if any(not isinstance(story_id, str) for story_id in story_ids):
            return {"error": "Story ids must be strings"}, 400
        if payload is not None and not isinstance(payload, dict):
            return {"error": "Invalid payload provided"}, 400

        if payload is not None:
            try:
                payload = StoryUpdatePayload.model_validate(payload).model_dump(mode="json", exclude_unset=True)
            except ValidationError as exc:
                return _validation_error_response(exc)
        else:
            payload = {}

        result, status = StoryService.update_many(story_ids, payload, current_user)
        if status == 200:
            invalidate_frontend_cache_on_success(status, scopes=(SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS))
            realtime_publisher.assess_changed()
        return result, status


class StoryExport(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self):
        try:
            return StoryService.export_selected(request.args.getlist("story_ids"), current_user)
        except Exception:
            logger.exception("Failed to export selected stories")
            return {"error": "Failed to export stories"}, 500


class AnalystReviewSnapshot(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self):
        return {"story_ids": story.Story.get_analyst_review_snapshot(current_user)}, 200


class AnalystReviewAction(MethodView):
    @auth_required("ASSESS_UPDATE")
    @validate_json
    def post(self):
        try:
            payload = AnalystReviewActionPayload.model_validate(request.json)
        except ValidationError as exc:
            return _validation_error_response(exc)

        if payload.action == "add" and "ANALYZE_UPDATE" not in set(current_user.get_permissions()):
            return {"error": "forbidden"}, 403

        response, status = AnalystReviewService.triage(payload, current_user)
        if 200 <= status < 300:
            realtime_publisher.assess_changed()
            scopes = (SCOPE_ASSESS_VIEWS, SCOPE_REPORT_VIEWS) if payload.action == "add" else (SCOPE_STORY_REPORT_VIEWS,)
            object_ids = {"story": payload.story_id}
            if payload.report_id:
                realtime_publisher.report_item_changed(payload.report_id, current_user.organization_id)
                object_ids["report"] = payload.report_id
            invalidate_frontend_cache_on_success(status, scopes=scopes, object_ids=object_ids)
        return response, status


class StoryTagList(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self):
        try:
            search = request.args.get("search", "")
            limit = min(int(request.args.get("limit", 20)), 200)
            offset = min(int(request.args.get("offset", 0)), (2**31) - 1)
            filter_args = {"limit": limit, "offset": offset, "search": search}
            return news_item_tag.NewsItemTag.get_list(filter_args, user=current_user)
        except Exception:
            logger.exception()
            return {"error": "Failed to get Tags"}, 400


class Story(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self, story_id: str):
        return story.Story.get_for_api(story_id, current_user)

    @auth_required("ASSESS_UPDATE")
    @validate_json
    def put(self, story_id):
        try:
            payload = StoryUpdatePayload.model_validate(request.json).model_dump(mode="json", exclude_unset=True)
        except ValidationError as exc:
            return _validation_error_response(exc)
        response, code = StoryService.update(story_id, payload, current_user)
        if 200 <= code < 300:
            realtime_publisher.assess_changed()
        invalidate_frontend_cache_on_success(code, scopes=(SCOPE_STORY_REPORT_VIEWS,), object_ids={"story": story_id})
        return response, code

    @auth_required("ASSESS_DELETE")
    def delete(self, story_id):
        response, code = StoryService.delete(story_id, current_user)
        if 200 <= code < 300:
            realtime_publisher.assess_changed()
        invalidate_frontend_cache_on_success(
            code, models=("story_bookmark",), scopes=(SCOPE_STORY_REPORT_VIEWS,), object_ids={"story": story_id}
        )
        return response, code

    @auth_required("ASSESS_UPDATE")
    @validate_json
    def patch(self, story_id):
        try:
            payload = StoryUpdatePayload.model_validate(request.json).model_dump(mode="json", exclude_unset=True)
        except ValidationError as exc:
            return _validation_error_response(exc)
        response, code = StoryService.update(story_id, payload, current_user)
        if 200 <= code < 300:
            realtime_publisher.assess_changed()
        invalidate_frontend_cache_on_success(code, scopes=(SCOPE_STORY_REPORT_VIEWS,), object_ids={"story": story_id})
        return response, code


class StoryNewsItemOrder(MethodView):
    @auth_required("ASSESS_UPDATE")
    @validate_json
    def put(self, story_id: str):
        try:
            payload = StoryNewsItemOrderPayload.model_validate(request.json)
        except ValidationError as exc:
            return _validation_error_response(exc)
        response, code = StoryService.order_news_items(
            story_id, payload.news_item_ids, payload.expected_news_item_ids, current_user, payload.revision
        )
        if code == 200:
            realtime_publisher.assess_changed()
        invalidate_frontend_cache_on_success(code, scopes=(SCOPE_STORY_REPORT_VIEWS,), object_ids={"story": story_id})
        return response, code


class StoryCTI(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self, story_id: str):
        return CTIService.get_story_cti(story_id, current_user)


class UnGroupNewsItem(MethodView):
    @auth_required("ASSESS_UPDATE")
    @validate_json
    def put(self):
        try:
            payload = NewsItemUngroupPayload.model_validate(request.json)
        except ValidationError as exc:
            return _validation_error_response(exc)
        confirm = request.args.get("confirm", "").lower() == "true"
        response, code = StoryService.ungroup_news_items(payload.expected_owners, current_user, confirm=confirm, revisions=payload.revisions)
        if 200 <= code < 300:
            realtime_publisher.assess_changed()
        invalidate_frontend_cache_on_success(code, scopes=(SCOPE_STORY_VIEWS, SCOPE_REPORT_VIEWS))
        return response, code


class UnGroupStories(MethodView):
    @auth_required("ASSESS_UPDATE")
    @validate_json
    def put(self):
        try:
            selection = StorySelection.model_validate(request.json)
        except ValidationError as exc:
            return _validation_error_response(exc)
        response, code = StoryService.ungroup_stories(selection.revisions, current_user)
        if 200 <= code < 300:
            realtime_publisher.assess_changed()
        invalidate_frontend_cache_on_success(code, scopes=(SCOPE_STORY_VIEWS,))
        return response, code


class GroupAction(MethodView):
    @auth_required("ASSESS_UPDATE")
    @validate_json
    def post(self):
        try:
            payload = StoryGroupPayload.model_validate(request.json)
        except ValidationError as exc:
            return _validation_error_response(exc)
        expected_revisions = {s.id: (s.revision, s.revision_id) for s in payload.stories}
        story_ids = list(expected_revisions)
        response, code = StoryService.group_stories(story_ids, current_user, expected_revisions=expected_revisions)
        if 200 <= code < 300:
            realtime_publisher.assess_changed()
        invalidate_frontend_cache_on_success(code, scopes=(SCOPE_STORY_VIEWS, SCOPE_REPORT_VIEWS))
        return response, code

    put = post


class BotActions(MethodView):
    @auth_required("ASSESS_UPDATE")
    @validate_json
    def post(self):
        if not request.json:
            return {"error": "Please provide bot_id and at least one story_id or report_id"}, 400
        bot_id = request.json.get("bot_id")
        if not bot_id:
            return {"error": "No bot_id provided"}, 400
        story_ids = request_id_list(request.json, "story_id", "story_ids")
        report_ids = request_id_list(request.json, "report_id", "report_ids")
        if not story_ids and not report_ids:
            return {"error": "No story_id or report_id provided"}, 400
        for story_id in story_ids:
            selected_story = story.Story.get(story_id)
            if not selected_story or not selected_story.allowed_to_update(current_user):
                return {"error": "User does not have write access to all requested stories"}, 403
        for report_id in report_ids:
            report = report_item.ReportItem.get(report_id)
            if not report or not report.access_allowed(current_user, require_write_access=True):
                return {"error": "User does not have write access to all requested reports"}, 403

        filter_data: dict[str, str | list[str]] = {}
        if len(story_ids) == 1:
            filter_data["story_id"] = story_ids[0]
        elif story_ids:
            filter_data["story_ids"] = story_ids
        if report_ids:
            filter_data["report_ids"] = report_ids

        if bot_id == "generate_tags":
            response, code = queue_manager.queue_manager.execute_tagging_tasks(filter=filter_data, user_id=current_user.id)
        elif bot_id == "regenerate_image_descriptions":
            if len(story_ids) != 1 or report_ids:
                return {"error": "Select one story to regenerate image descriptions"}, 400
            response, code = queue_manager.queue_manager.regenerate_image_descriptions(story_ids[0], user_id=current_user.id)
        else:
            if selected_bot := bot.Bot.filter_by_type(bot_id):
                bot_id = selected_bot.id
            response, code = queue_manager.queue_manager.execute_bot_task(bot_id=bot_id, filter=filter_data, user_id=current_user.id)
        if code == 200:
            realtime_publisher.assess_changed()
        invalidate_frontend_cache_on_success(code, models=("story", "report_item", "user_task", "job", "active_job"))
        return response, code


class Connectors(MethodView):
    @auth_required("CONNECTOR_USER_ACCESS")
    @extract_args("search", "page", "limit", "offset", "sort", "order", "fetch_all")
    def get(self, connector_id: str | None = None, filter_args: dict | None = None):
        if connector_id:
            return connector.Connector.get_for_api(connector_id)
        return connector.Connector.get_all_for_user_api(filter_args, user=current_user)

    @auth_required("CONNECTOR_USER_ACCESS")
    @validate_json
    def post(self, connector_id: str | None = None):
        """Send stories to an external system."""
        if not connector_id:
            return {"error": "No connector_id provided"}, 400
        if not request.json:
            return {"error": "Invalid JSON payload"}, 400

        story_ids = request.json.get("story_ids")
        if not story_ids:
            return {"error": "No story_id provided"}, 400

        try:
            response, code = queue_manager.queue_manager.push_to_connector(
                connector_id=connector_id, story_ids=story_ids, user_id=current_user.id
            )
            return response, code
        except Exception:
            logger.exception("Failed to push stories to connector %s", connector_id)
            return {"error": "Failed to push stories to connector"}, 500


class FilterLists(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self):
        return FilterData.get_assess_filterlists(user=current_user), 200


class StoryBookmarks(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self):
        filter_keys = {"search", "page", "limit", "offset", "sort", "order", "fetch_all"}
        filter_args: dict[str, str] = {key: value for key, value in request.args.items() if key in filter_keys}
        return story.StoryBookmark.get_all_for_api(filter_args, current_user)

    @auth_required("ASSESS_ACCESS")
    @validate_json
    def post(self):
        try:
            payload = StoryBookmarkCreatePayload.model_validate(request.json or {})
        except ValidationError as exc:
            return _validation_error_response(exc)

        response, status = story.StoryBookmark.add(payload.model_dump(mode="json"), current_user)
        invalidate_frontend_cache_on_success(status, models=("story_bookmark", "story"))
        return response, status


class StoryBookmark(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self, bookmark_id: str):
        return story.StoryBookmark.get_for_api(bookmark_id, current_user)

    @auth_required("ASSESS_ACCESS")
    @validate_json
    def patch(self, bookmark_id: str):
        try:
            payload = StoryBookmarkUpdatePayload.model_validate(request.json or {})
        except ValidationError as exc:
            return _validation_error_response(exc)

        response, status = story.StoryBookmark.update_for_api(bookmark_id, payload.model_dump(mode="json"), current_user)
        invalidate_frontend_cache_on_success(status, models=("story_bookmark", "story"), user_profiles=(current_user.username,))
        return response, status

    @auth_required("ASSESS_ACCESS")
    def delete(self, bookmark_id: str):
        response, status = story.StoryBookmark.delete_for_api(bookmark_id, current_user)
        invalidate_frontend_cache_on_success(
            status, models=("story_bookmark", "story"), object_ids={"story_bookmark": bookmark_id}, user_profiles=(current_user.username,)
        )
        return response, status


class StoryBookmarkOrder(MethodView):
    @auth_required("ASSESS_ACCESS")
    @validate_json
    def patch(self):
        try:
            payload = StoryBookmarkOrderPayload.model_validate(request.json or {})
        except ValidationError as exc:
            return _validation_error_response(exc)

        response, status = story.StoryBookmark.reorder_for_api(payload.bookmark_ids, current_user)
        invalidate_frontend_cache_on_success(status, models=("story_bookmark", "story"))
        return response, status


class StoryBookmarkQuickSave(MethodView):
    @auth_required("ASSESS_ACCESS")
    @validate_json
    def post(self):
        try:
            payload = StoryBookmarkStoryPayload.model_validate(request.json or {})
        except ValidationError as exc:
            return _validation_error_response(exc)
        response, status = story.StoryBookmark.quick_save(payload.story_ids, current_user)
        invalidate_frontend_cache_on_success(status, models=("story_bookmark", "story"), user_profiles=(current_user.username,))
        return response, status


class StoryBookmarkMemberships(MethodView):
    @auth_required("ASSESS_ACCESS")
    @validate_json
    def post(self):
        try:
            payload = StoryBookmarkMembershipPayload.model_validate(request.json or {})
        except ValidationError as exc:
            return _validation_error_response(exc)
        response, status = story.StoryBookmark.update_memberships(payload.model_dump(mode="json"), current_user)
        invalidate_frontend_cache_on_success(status, models=("story_bookmark", "story"), user_profiles=(current_user.username,))
        return response, status


class StoryBookmarkStories(MethodView):
    @auth_required("ASSESS_ACCESS")
    @validate_json
    def post(self, bookmark_id: str):
        try:
            payload = StoryBookmarkStoryPayload.model_validate(request.json or {})
        except ValidationError as exc:
            return _validation_error_response(exc)

        response, status = story.StoryBookmark.add_stories(bookmark_id, payload.story_ids, current_user)
        invalidate_frontend_cache_on_success(status, models=("story_bookmark", "story"), object_ids={"story_bookmark": bookmark_id})
        return response, status


class StoryBookmarkStoryRemoval(MethodView):
    @auth_required("ASSESS_ACCESS")
    @validate_json
    def post(self, bookmark_id: str):
        try:
            payload = StoryBookmarkStoryPayload.model_validate(request.json or {})
        except ValidationError as exc:
            return _validation_error_response(exc)

        response, status = story.StoryBookmark.remove_stories(bookmark_id, payload.story_ids, current_user)
        invalidate_frontend_cache_on_success(status, models=("story_bookmark", "story"), object_ids={"story_bookmark": bookmark_id})
        return response, status


class Proposals(MethodView):
    @auth_required("CONNECTOR_USER_ACCESS")
    def get(self):
        return {"count": StoryConflict.get_proposal_count()}, 200


class StoryRevisions(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self, story_id: str):
        return StoryService.get_story_revisions(story_id)


class StoryRevisionData(MethodView):
    @auth_required("ASSESS_ACCESS")
    def get(self, story_id: str, revision_number: int):
        return StoryService.get_story_revision_data(story_id, revision_number)


class AssessImport(MethodView):
    @auth_required("ASSESS_CREATE")
    @validate_json
    def post(self):
        if not (data_json := request.json):
            return {"error": "No data provided"}, 400

        imported_stories = StoryService.import_stories(data_json, current_user)
        realtime_publisher.assess_changed()
        return imported_stories


def initialize(app: Flask):
    assess_bp = Blueprint("assess", __name__, url_prefix=f"{Config.APPLICATION_ROOT}api/assess")

    assess_bp.add_url_rule("/asset-filter-lists", view_func=AssetFilterLists.as_view("asset_filter_lists"))
    assess_bp.add_url_rule("/stories/<string:story_id>/asset-matches", view_func=StoryAssetMatches.as_view("story_asset_matches"))
    assess_bp.add_url_rule("/stories", view_func=Stories.as_view("stories"))
    assess_bp.add_url_rule("/stories/export", view_func=StoryExport.as_view("story_export"))
    assess_bp.add_url_rule("/analyst-review/snapshot", view_func=AnalystReviewSnapshot.as_view("analyst_review_snapshot"))
    assess_bp.add_url_rule("/analyst-review/actions", view_func=AnalystReviewAction.as_view("analyst_review_action"))
    assess_bp.add_url_rule("/bookmarks", view_func=StoryBookmarks.as_view("bookmarks"))
    assess_bp.add_url_rule("/bookmarks/order", view_func=StoryBookmarkOrder.as_view("bookmark_order"))
    assess_bp.add_url_rule("/bookmarks/quick-save", view_func=StoryBookmarkQuickSave.as_view("bookmark_quick_save"))
    assess_bp.add_url_rule("/bookmarks/memberships", view_func=StoryBookmarkMemberships.as_view("bookmark_memberships"))
    assess_bp.add_url_rule("/bookmarks/<string:bookmark_id>", view_func=StoryBookmark.as_view("bookmark"))
    assess_bp.add_url_rule("/bookmarks/<string:bookmark_id>/stories", view_func=StoryBookmarkStories.as_view("bookmark_stories"))
    assess_bp.add_url_rule(
        "/bookmarks/<string:bookmark_id>/stories/remove", view_func=StoryBookmarkStoryRemoval.as_view("bookmark_story_removal")
    )
    assess_bp.add_url_rule("/stories/<string:story_id>", view_func=Story.as_view("story_"))
    assess_bp.add_url_rule("/stories/<string:story_id>/cti", view_func=StoryCTI.as_view("story_cti"))
    assess_bp.add_url_rule("/story/<string:story_id>", view_func=Story.as_view("story"))
    assess_bp.add_url_rule("/story/<string:connector_id>/share", view_func=Connectors.as_view("share_to_connector"))
    assess_bp.add_url_rule("/osint-source-group-list", view_func=OSINTSourceGroupsList.as_view("osint_source_groups-list"))
    assess_bp.add_url_rule("/osint-sources-list", view_func=OSINTSourcesList.as_view("osint_sources_list"))
    assess_bp.add_url_rule("/taglist", view_func=StoryTagList.as_view("taglist"))
    assess_bp.add_url_rule("/filter-lists", view_func=FilterLists.as_view("filter_lists"))
    assess_bp.add_url_rule("/import", view_func=AssessImport.as_view("import"))
    assess_bp.add_url_rule("/news-items", view_func=NewsItems.as_view("news_items"))
    assess_bp.add_url_rule("/attachments/<string:attachment_id>", view_func=AttachmentContent.as_view("attachment_content"))
    assess_bp.add_url_rule("/news-items/fetch", view_func=NewsItemFetch.as_view("news_item_fetch"))
    assess_bp.add_url_rule("/news-items/fetch/<uuid:fetch_id>", view_func=NewsItemFetchStatus.as_view("news_item_fetch_status"))
    assess_bp.add_url_rule("/news-items/<string:item_id>", view_func=NewsItem.as_view("news_item"))
    assess_bp.add_url_rule("/news-items/<string:item_id>/cti", view_func=NewsItemCTI.as_view("news_item_cti"))
    assess_bp.add_url_rule(
        "/news-items/<string:news_item_id>/attributes", view_func=UpdateNewsItemAttributes.as_view("update_news_item_attributes")
    )
    assess_bp.add_url_rule("/news-items/<string:news_item_id>/tags", view_func=UpdateNewsItemTags.as_view("update_news_item_tags"))
    assess_bp.add_url_rule("/stories/<string:story_id>/news-item-order", view_func=StoryNewsItemOrder.as_view("story_news_item_order"))
    assess_bp.add_url_rule("/stories/group", view_func=GroupAction.as_view("group_action"))
    assess_bp.add_url_rule("/stories/ungroup", view_func=UnGroupStories.as_view("ungroup_stories"))
    assess_bp.add_url_rule("/news-items/ungroup", view_func=UnGroupNewsItem.as_view("ungroup_news_items"))
    assess_bp.add_url_rule("/stories/botactions", view_func=BotActions.as_view("bot_actions"))
    assess_bp.add_url_rule("/stories/bulk_action", view_func=Stories.as_view("bulk_action"))
    assess_bp.add_url_rule("/connectors", view_func=Connectors.as_view("connectors_list"))
    assess_bp.add_url_rule("/connectors/proposals", view_func=Proposals.as_view("proposals"))
    assess_bp.add_url_rule("/stories/<string:story_id>/revisions", view_func=StoryRevisions.as_view("story_revisions"))
    assess_bp.add_url_rule(
        "/stories/<string:story_id>/revisions/<int:revision_number>",
        view_func=StoryRevisionData.as_view("story_revision_data"),
    )

    app.register_blueprint(assess_bp)
