from datetime import timedelta

from flask import Blueprint, Flask, Response, jsonify, make_response, request, send_file
from flask.views import MethodView
from models.task import BotPipelineStoriesRequest, TaskChangeNotice
from models.types import TLPLevel
from pydantic import ValidationError
from sqlalchemy import select
from werkzeug.datastructures import FileStorage

from core.config import Config
from core.log import logger
from core.managers import queue_manager
from core.managers.auth_manager import api_key_required
from core.managers.db_manager import db
from core.managers.decorators import extract_args
from core.managers.realtime_publisher import realtime_publisher
from core.model.bot import Bot, BotIndexConflictError
from core.model.connector import Connector
from core.model.ioc import IOC
from core.model.news_item import NewsItem
from core.model.news_item_attachment import NewsItemAttachment
from core.model.news_item_tag import NewsItemTag
from core.model.osint_source import InvalidOSINTSourceIconError, OSINTSource
from core.model.product import Product
from core.model.product_type import ProductType
from core.model.publisher_preset import PublisherPreset
from core.model.report_item import ReportItem
from core.model.settings import Settings
from core.model.story import Story
from core.model.word_list import WordList
from core.service.cache_invalidation import (
    SCOPE_ASSESS_VIEWS,
    SCOPE_PUBLISH_VIEWS,
    SCOPE_STORY_REPORT_VIEWS,
    invalidate_frontend_cache_on_success,
)
from core.service.collection import CollectionService
from core.service.misp_import import import_misp_stories
from core.service.news_item import NewsItemService
from core.service.news_item_tag import NewsItemTagService
from core.service.product import ProductService
from core.service.story_import import import_story
from core.service.task import TaskService
from core.service.task_events import notify_task_change


class AddNewsItems(MethodView):
    @api_key_required
    def post(self, defer_images: bool = False):
        json_data = request.json

        if not isinstance(json_data, list):
            logger.debug(f"Received invalid news items payload type: {type(json_data).__name__}")
            return {"error": "Expected a list of news items"}, 400
        logger.debug(f"Received {len(json_data)} news items for worker ingestion")
        result, status = CollectionService.ingest(json_data, defer_images=defer_images)
        if result.get("needs_images") and len(result["needs_images"]) == len(json_data):
            return result, status
        if result.get("news_item_ids"):
            realtime_publisher.assess_changed()
        invalidate_frontend_cache_on_success(
            200 if result.get("news_item_ids") else status, scopes=(SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS)
        )
        return result, status


class StoredImage(MethodView):
    @api_key_required
    def get(self, image_id: str):
        limit = request.args.get("image_max_tlp", TLPLevel.GREEN)
        query = (
            select(NewsItemAttachment.data, NewsItemAttachment.mime_type)
            .join(NewsItem, NewsItem.id == NewsItemAttachment.news_item_id)
            .join(Story, Story.id == NewsItem.story_id)
            .where(NewsItemAttachment.id == image_id, NewsItemAttachment.is_image, Story.within_tlp_limit(limit))
        )
        if image := db.session.execute(query).one_or_none():
            data, mime_type = image
            return Response(data, mimetype=mime_type, headers={"Cache-Control": "no-store"})
        return {"error": "Image not found"}, 404


class Products(MethodView):
    @api_key_required
    def get(self, product_id: str):
        return Product.get_for_worker(product_id)


class ProductsRender(MethodView):
    @api_key_required
    def get(self, product_id: str):
        if product_data := Product.get_render(product_id):
            return Response(product_data["blob"], headers={"Content-Type": product_data["mime_type"]}, status=200)
        return {"error": "Product not found"}, 404


class ProductsPublish(MethodView):
    @api_key_required
    def post(self, product_id: str):
        response, status = ProductService.publish_to_taranis(product_id)
        invalidate_frontend_cache_on_success(status, scopes=(SCOPE_PUBLISH_VIEWS,), object_ids={"product": product_id})
        return response, status


class Presenters(MethodView):
    @api_key_required
    def get(self, presenter: str):
        try:
            if (pres := ProductType.get(presenter)) and (tmpl := pres.get_template()):
                return send_file(tmpl)
            return {"error": "Presenter not found"}, 404
        except Exception:
            logger.exception("Failed to get presenter %s", presenter)
            return {"error": "Failed to get presenter"}, 500


class Publishers(MethodView):
    @api_key_required
    def get(self, publisher: str):
        if preset := PublisherPreset.get(publisher):
            return preset.to_worker_dict(), 200
        return {"error": "Publisher preset not found"}, 404


class Sources(MethodView):
    @api_key_required
    def get(self, source_id: str | None = None):
        try:
            # Get all sources (for cron scheduler)
            if source_id is None:
                sources = OSINTSource.get_all_for_collector()
                return {"sources": [source.to_worker_dict() for source in sources]}, 200

            # Get specific source
            if not (source := OSINTSource.get(source_id)):
                return {"error": "Source not found"}, 404

            data = source.to_worker_dict()
            data_with_defaults = OSINTSource.get_with_defaults(data)
            return data_with_defaults, 200

        except Exception:
            logger.exception(f"Error fetching source {source_id}")
            return {"error": "Internal server error"}, 500


class CronJobs(MethodView):
    @api_key_required
    def get(self):
        return queue_manager.queue_manager.get_cron_job_configs()

    @api_key_required
    def post(self):
        if queue_manager.queue_manager.restore_runtime_state():
            return {"message": "Queue runtime state restored"}, 200
        return {"error": "Could not restore queue runtime state"}, 503


class TaskChanges(MethodView):
    @api_key_required
    def post(self):
        try:
            notice = TaskChangeNotice.model_validate(request.get_json(silent=True))
        except ValidationError:
            return {"error": "Invalid task change notice"}, 400
        notify_task_change(notice.user_ids)
        return {"message": "Task views invalidated"}, 200


class EndpointHealth(MethodView):
    @api_key_required
    def get(self, kind: str, endpoint_id: str):
        from core.service.endpoint_health import endpoint_config, extraction_probe, fingerprint, read_state

        config = endpoint_config(kind, endpoint_id)
        state = read_state(kind, endpoint_id)
        if (
            not config
            or not config.get("enabled", True)
            or not state.get("check_id")
            or state.get("check_id") != request.args.get("check_id")
            or state.get("fingerprint") != fingerprint(config)
        ):
            response = jsonify({"skip": True})
        else:
            response = jsonify(
                {
                    "config": config,
                    "extraction": extraction_probe(endpoint_id),
                }
            )
        response.headers["Cache-Control"] = "no-store"
        return response

    @api_key_required
    def post(self, kind: str, endpoint_id: str):
        from models.llm import EndpointCheckResult

        from core.service.endpoint_health import record_result

        try:
            data = EndpointCheckResult.model_validate(request.get_json(silent=True))
        except ValidationError:
            return {"error": "Invalid endpoint check result"}, 400
        accepted = record_result(
            kind, endpoint_id, data.check_id, data.healthy, embedding_dimensions=data.embedding_dimensions, failure_reason=data.failure_reason
        )
        return {"accepted": accepted}, 200


class TaskHistoryCleanup(MethodView):
    @api_key_required
    def post(self):
        return TaskService.cleanup_history()


class SourceIcon(MethodView):
    @api_key_required
    def put(self, source_id: str):
        try:
            if source := OSINTSource.get(source_id):
                file: FileStorage = request.files["file"]
                try:
                    source.update_icon(file.read())
                except InvalidOSINTSourceIconError as exc:
                    logger.warning(f"Invalid icon upload for source {source_id}: {exc}")
                    return {"error": exc.public_message}, 400
                return {"message": "Icon uploaded"}, 200
            return {"error": "Source not found"}, 404
        except Exception:
            logger.exception("Failed to update icon for source %s", source_id)
            return {"error": "Internal server error"}, 500


class Stories(MethodView):
    @staticmethod
    def supported_filters(values) -> dict:
        filter_keys = {
            "search",
            "source",
            "in_report",
            "timefrom",
            "sort",
            "range",
            "limit",
            "worker",
            "exclude_attr",
            "missing_image_description",
            "image_max_tlp",
            "include_attr",
            "story_id",
            "story_ids",
            "classification",
            "group",
        }
        return {key: value for key, value in values.items() if key in filter_keys}

    @api_key_required
    def get(self):
        filter_args: dict[str, str | int | list] = self.supported_filters(request.args)
        for key in ("source", "group", "story_ids"):
            filter_args[key] = request.args.getlist(key)

        is_bot_query = str(filter_args.get("worker", "")).lower() == "true"
        targets_stories = filter_args.get("story_id") or filter_args.get("story_ids")
        if is_bot_query and not targets_stories and "timefrom" not in filter_args:
            default_lookback_days = Settings.get_settings()["default_bot_lookback_days"]
            if default_lookback_days > 0:
                filter_args["timefrom"] = (Story.utcnow() - timedelta(days=default_lookback_days)).isoformat()

        if story := Story.get_for_worker(filter_args):
            return jsonify(story), 200
        return {"error": "No stories found"}, 404

    @api_key_required
    def post(self):
        response, status = import_story(request.json)
        invalidate_frontend_cache_on_success(status, scopes=(SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS))
        return make_response(jsonify(response), status)


class BotPipelineStories(MethodView):
    @api_key_required
    def post(self):
        try:
            payload = BotPipelineStoriesRequest.model_validate(request.get_json(silent=True))
        except ValidationError:
            return {"error": "Invalid bot pipeline filters"}, 400

        selected: dict[str, list[str]] = {}
        try:
            for bot_id, raw_filter in payload.filters.items():
                filter_args = Stories.supported_filters(raw_filter)
                for key in ("source", "group", "story_ids"):
                    if key in filter_args and not isinstance(filter_args[key], list):
                        filter_args[key] = [filter_args[key]]
                if not filter_args.get("story_id") and not filter_args.get("story_ids") and "timefrom" not in filter_args:
                    days = Settings.get_settings()["default_bot_lookback_days"]
                    if days > 0:
                        filter_args["timefrom"] = (Story.utcnow() - timedelta(days=days)).isoformat()
                query = Story._add_paging_to_query(filter_args, Story._add_sorting_to_query(filter_args, Story.get_filter_query(filter_args)))
                selected[bot_id] = list(dict.fromkeys(db.session.execute(query.with_only_columns(Story.id)).scalars()))
        except (TypeError, ValueError):
            return {"error": "Invalid bot pipeline filters"}, 400
        except Exception:
            logger.exception("Failed to select bot pipeline stories")
            return {"error": "Could not select bot pipeline stories"}, 500

        story_ids = list(dict.fromkeys(story_id for ids in selected.values() for story_id in ids))
        stories = {story.id: story for story in Story.get_bulk(story_ids)}
        return {
            "stories": [stories[story_id].to_worker_dict() for story_id in story_ids if story_id in stories],
            "selected": selected,
            "revisions": {story_id: stories[story_id].revision for story_id in story_ids if story_id in stories},
        }, 200


class MISPStories(MethodView):
    @api_key_required
    def post(self):
        if not (data := request.json):
            return {"error": "No data provided"}, 400
        if not isinstance(data, list):
            return {"error": "Expected a list of stories"}, 400
        result, status = import_misp_stories(data)
        if result.get("details", {}).get("story_ids"):
            realtime_publisher.assess_changed()
            invalidate_frontend_cache_on_success(200, scopes=(SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS))
        return make_response(jsonify(result), status)

    @api_key_required
    def put(self):
        data = request.json
        if not data:
            return {"error": "Missing story_ids or news_item_ids"}, 400
        result, code = {"error": "Couldn't get last changed"}, 500
        if story_ids := data.get("stories"):
            result, code = Connector.update_story_last_change(story_ids)
        if news_item_ids := data.get("news_items"):
            result, code = Connector.update_news_item_last_change(news_item_ids)
        if 200 <= code < 300:
            realtime_publisher.assess_changed()
        return make_response(jsonify(result), code)


class Tags(MethodView):
    @api_key_required
    def get(self):
        if tags := NewsItemTag.get_all_for_collector():
            return {tag.name: tag.to_dict() for tag in tags}, 200
        return {"error": "No tags found"}, 404

    @api_key_required
    def put(self):
        if not (data := request.json):
            return {"error": "No data provided"}, 400

        errors = {}
        updated = False
        replace = request.args.get("replace", "true").lower()
        if replace not in {"true", "false"}:
            return {"error": "Invalid replace parameter"}, 400
        if not isinstance(data, dict):
            return {"error": "Expected a dict for tags"}, 400
        for news_item_id, tags in data.items():
            if not isinstance(tags, (list, dict)) or not tags:
                errors[news_item_id] = f"Invalid tags for news item {news_item_id}"
                continue

            news_item = NewsItem.get(news_item_id)
            if not news_item:
                errors[news_item_id] = "News item not found"
                continue
            actor = Story.resolve_actor(actor=news_item.story.last_change) if news_item.story else None
            result, status = NewsItemService.update_tags(news_item, tags, actor=actor, replace=replace == "true")
            if status != 200:
                errors[news_item_id] = result.get("error", status)
            else:
                updated = True
        if updated:
            realtime_publisher.assess_changed()
            invalidate_frontend_cache_on_success(200, scopes=(SCOPE_ASSESS_VIEWS, SCOPE_STORY_REPORT_VIEWS))
        if errors:
            return {"message": "Some tags failed to update", "errors": errors}, 207
        return {"message": "Tags updated"}, 200


class DropTags(MethodView):
    @api_key_required
    def post(self):
        return NewsItemTagService.delete_all()


class IOCs(MethodView):
    @api_key_required
    def post(self):
        payload = request.json or {}
        iocs = payload.get("iocs", [])
        if not isinstance(iocs, list):
            return {"error": "Expected iocs list"}, 400
        keys = set()
        for ioc in iocs:
            if not isinstance(ioc, dict):
                continue
            keys.add((str(ioc.get("ioc_type") or ""), str(ioc.get("value") or "")))
        rows = IOC.get_for_iocs(keys)
        return {"items": [row.to_cti_model().model_dump(mode="json", exclude_none=False) for row in rows.values()]}, 200


class BotInfo(MethodView):
    def dispatch_request(self, *args, **kwargs):
        response = make_response(super().dispatch_request(*args, **kwargs))
        response.headers["Cache-Control"] = "no-store"
        return response

    @api_key_required
    @extract_args("search", "fetch_all")
    def get(self, bot_id=None, filter_args=None):
        if not bot_id:
            response, status = Bot.get_all_for_api(filter_args)
            items = response.get("items", [])
            stored_by_id = {stored.id: stored for stored in Bot.get_bulk([item["id"] for item in items])}
            for item in items:
                if stored := stored_by_id.get(item["id"]):
                    item.update(stored.to_worker_dict())
            return response, status

        if result := Bot.get(bot_id):
            return result.to_worker_dict(), 200
        return {"error": "Bot not found"}, 404

    @api_key_required
    def put(self, bot_id):
        data = request.json
        if not isinstance(data, dict) or not data:
            return {"error": "No data provided"}, 400
        try:
            if bot := Bot.update(bot_id, data):
                return bot.to_worker_dict(), 200
        except BotIndexConflictError:
            return {"error": BotIndexConflictError.public_message}, 400
        except (TypeError, ValueError):
            return {"error": "Invalid bot update payload"}, 400
        return {"error": "Bot not found"}, 404


class PostCollectionBots(MethodView):
    @api_key_required
    def put(self):
        if not (data := request.json):
            return {"error": "No data provided"}, 400
        if source_id := data.get("source_id", None):
            story_ids = data.get("story_ids")
            if not isinstance(story_ids, list) or any(not isinstance(item, str) or not item for item in story_ids):
                return {"error": "Invalid story IDs"}, 400
            return queue_manager.queue_manager.post_collection_bots(source_id=source_id, user_id=data.get("user_id"), story_ids=story_ids)
        return {"error": "No source_id provided"}, 400


class WordLists(MethodView):
    @api_key_required
    @extract_args("search", "usage", "with_entries", "fetch_all")
    def get(self, word_list_id=None, filter_args=None):
        if word_list_id:
            return WordList.get_for_api(word_list_id)
        return WordList.get_all_for_api(filter_args)

    @api_key_required
    def put(self, word_list_id):
        if request.content_type == "application/json":
            content = request.json
        elif request.content_type == "text/csv":
            content = request.data.decode("utf-8")
        else:
            return {"error": "Unsupported content type"}, 400

        if not content:
            return {"error": "No content provided"}, 400

        if wls := WordList.update_word_list(content=content, content_type=request.content_type, word_list_id=word_list_id):
            return {"word_lists": f"{wls.id}", "message": "Successfully updated wordlist"}
        return {"error": "Unable to import"}, 400


class Connectors(MethodView):
    @api_key_required
    def get(self, connector_id: str):
        if (connector := Connector.get(connector_id)) and not connector.is_taranis:
            return connector.to_worker_dict(), 200
        return {"error": "Connector not found"}, 404


class Reports(MethodView):
    @api_key_required
    def get(self, report_id: str):
        return ReportItem.get_for_api(report_id)


class HragReconcile(MethodView):
    @api_key_required
    def post(self):
        from models.hrag import IndexAction

        from core.service.hrag.indexing import DispatchError, reconcile, resume_pending

        data = request.get_json(silent=True) if request.get_data() else {"action": "reconcile"}
        try:
            if data == {"action": "resume"}:
                return resume_pending(), 200
            if data == {"action": "scheduled"}:
                return reconcile(scheduled=True), 200
            payload = IndexAction.model_validate(data)
            if payload.action != "reconcile":
                return {"error": "Invalid HRAG reconciliation request"}, 400
            return reconcile(
                payload.generation_id or None, reset=payload.reset, cursor=payload.cursor, user_id=request.headers.get("X-Task-User-Id")
            ), 200
        except ValidationError:
            return {"error": "Invalid HRAG reconciliation request"}, 400
        except DispatchError:
            db.session.rollback()
            logger.exception("HRAG indexing dispatch failed")
            return {"error": "HRAG work saved but dispatch failed. Worker maintenance will retry."}, 503
        except Exception:
            db.session.rollback()
            logger.exception("HRAG reconciliation failed")
            return {"error": "HRAG reconciliation failed"}, 503


class HragIndex(MethodView):
    @api_key_required
    def post(self, index_id: str):
        from core.service.hrag.indexing import claim

        try:
            payload = claim(index_id, request.headers.get("X-Task-User-Id"))
            response = make_response(payload or {"skip": True}, 200)
            response.headers["Cache-Control"] = "no-store"
            return response
        except Exception:
            db.session.rollback()
            logger.exception("HRAG claim failed")
            return {"error": "HRAG index unavailable"}, 503

    @api_key_required
    def put(self, index_id: str):
        from models.hrag import IndexSubmission

        from core.service.hrag.indexing import submit

        data = request.get_json(silent=True)
        try:
            result, status = submit(index_id, IndexSubmission.model_validate(data), request.headers.get("X-Task-User-Id"))
            if status >= 400:
                db.session.rollback()
            return result, status
        except ValidationError:
            db.session.rollback()
            return {"error": "Invalid HRAG submission"}, 400
        except Exception:
            db.session.rollback()
            logger.exception("HRAG submission failed")
            return {"error": "HRAG submission failed"}, 503


def initialize(app: Flask):
    worker_bp = Blueprint("worker", __name__, url_prefix=f"{Config.APPLICATION_ROOT}api/worker")

    worker_bp.add_url_rule("/hrag/reconcile", view_func=HragReconcile.as_view("hrag_reconcile"))
    worker_bp.add_url_rule("/hrag/index/<string:index_id>", view_func=HragIndex.as_view("hrag_index"))
    worker_bp.add_url_rule("/osint-sources", view_func=Sources.as_view("osint_sources_all_worker"))
    worker_bp.add_url_rule("/osint-sources/<string:source_id>", view_func=Sources.as_view("osint_sources_worker"))
    worker_bp.add_url_rule("/osint-sources/<string:source_id>/icon", view_func=SourceIcon.as_view("osint_sources_worker_icon"))
    worker_bp.add_url_rule("/cron-jobs", view_func=CronJobs.as_view("cron_jobs_worker"))
    worker_bp.add_url_rule("/tasks/history/cleanup", view_func=TaskHistoryCleanup.as_view("task_history_cleanup_worker"))
    worker_bp.add_url_rule("/tasks/changed", view_func=TaskChanges.as_view("task_changes_worker"))
    worker_bp.add_url_rule("/products/<string:product_id>", view_func=Products.as_view("products_worker"))
    worker_bp.add_url_rule("/products/<string:product_id>/render", view_func=ProductsRender.as_view("products_render_worker"))
    worker_bp.add_url_rule("/products/<string:product_id>/publish", view_func=ProductsPublish.as_view("products_publish_worker"))
    worker_bp.add_url_rule("/presenters/<string:presenter>", view_func=Presenters.as_view("presenters_worker"))
    worker_bp.add_url_rule("/publishers/<string:publisher>", view_func=Publishers.as_view("publishers_worker"))
    worker_bp.add_url_rule("/connectors/<string:connector_id>", view_func=Connectors.as_view("connectors_worker"))
    worker_bp.add_url_rule("/images/<string:image_id>", view_func=StoredImage.as_view("image_worker"))
    worker_bp.add_url_rule("/news-items", view_func=AddNewsItems.as_view("news_items_worker"))
    worker_bp.add_url_rule(
        "/news-items/prepare", view_func=AddNewsItems.as_view("prepare_news_items_worker"), defaults={"defer_images": True}
    )
    worker_bp.add_url_rule("/endpoint-health/<string:kind>/<string:endpoint_id>", view_func=EndpointHealth.as_view("endpoint_health_worker"))
    worker_bp.add_url_rule("/bots", view_func=BotInfo.as_view("bots_worker"))
    worker_bp.add_url_rule("/tags", view_func=Tags.as_view("tags_worker"))
    worker_bp.add_url_rule("/iocs", view_func=IOCs.as_view("iocs_worker"))
    worker_bp.add_url_rule("/bots/<string:bot_id>", view_func=BotInfo.as_view("bot_info_worker"))
    worker_bp.add_url_rule("/post-collection-bots", view_func=PostCollectionBots.as_view("post_collection_bots_worker"))
    worker_bp.add_url_rule("/stories", view_func=Stories.as_view("stories_worker"))
    worker_bp.add_url_rule("/bot-pipeline/stories", view_func=BotPipelineStories.as_view("bot_pipeline_stories_worker"))
    worker_bp.add_url_rule("/misp/stories", view_func=MISPStories.as_view("misp_stories_worker"))
    worker_bp.add_url_rule("/misp/last-change", view_func=MISPStories.as_view("last_change"))
    worker_bp.add_url_rule("/word-lists", view_func=WordLists.as_view("word_lists_worker"))
    worker_bp.add_url_rule("/word-list/<string:word_list_id>", view_func=WordLists.as_view("word_list_by_id_worker"))
    worker_bp.add_url_rule("/report-items/<string:report_id>", view_func=Reports.as_view("report_by_id_worker"))
    app.register_blueprint(worker_bp)
