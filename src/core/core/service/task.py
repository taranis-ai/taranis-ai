from datetime import UTC, datetime, timedelta
from typing import Any

from models.file_transfer import TransferError
from models.task import FAILURE_MESSAGES, TaskHistoryResponse, TaskResult, TaskRunFilter, TaskSubmission, UserTaskFilter, UserTaskList
from models.task import Task as TaskResponseModel
from redis.exceptions import RedisError

from core.config import Config
from core.log import logger
from core.managers.db_manager import db
from core.managers.realtime_publisher import realtime_publisher
from core.model.asset_sbom import AssetSbomUpload
from core.model.osint_source import CollectorHTTPState, OSINTSource
from core.model.product import Product
from core.model.task import Task as TaskModel
from core.model.token_blacklist import TokenBlacklist
from core.model.word_list import WordList
from core.service import cache_invalidation as cache_invalidation_module
from core.service.misp_auto_update import refresh_misp_auto_update_jobs
from core.service.misp_story_sync import handle_misp_connector_result
from core.service.news_item_tag import NewsItemTagService
from core.service.task_events import notify_task_change


TAGGING_BOTS = {"WORDLIST_BOT", "IOC_BOT", "NLP_BOT", "TAGGING_BOT"}


class TaskService:
    @staticmethod
    def get_task(task_id: str) -> tuple[dict[str, Any], int]:
        if result := TaskModel.get(task_id):
            validated = TaskResponseModel.model_validate(result.to_dict())
            return validated.model_dump(mode="json", exclude_none=False), 200
        return {"status": "PENDING"}, 404

    @staticmethod
    def get_tasks(filter_args: dict[str, Any] | None = None, user: Any = None) -> tuple[dict[str, Any], int]:
        result, status = TaskModel.get_all_for_api(filter_args=filter_args, with_count=True, user=user)
        if status != 200:
            return result, status

        result.update(TaskModel.get_task_statistics())
        validated = TaskHistoryResponse.model_validate(result)
        return validated.model_dump(mode="json", exclude_none=False), status

    @staticmethod
    def get_user_tasks(user_id: str, filters: UserTaskFilter) -> tuple[dict[str, Any], int]:
        from core.managers import queue_manager

        live_tasks = queue_manager.queue_manager.get_user_live_tasks(user_id)
        live_tasks_available = live_tasks is not None
        live_tasks = live_tasks or []
        if search := (filters.search or "").lower():
            live_tasks = [
                task
                for task in live_tasks
                if any(
                    search in str(task.get(field) or "").lower() for field in ("job_id", "name", "task", "worker_id", "worker_type", "status")
                )
            ]
        if not live_tasks:
            result, status = TaskModel.get_user_tasks_for_api(user_id, filters)
        else:
            offset = (filters.page - 1) * filters.limit
            # Live rows can move this page back by at most their count. Keep the SQL window bounded.
            history_offset = max(0, offset - len(live_tasks))
            history_filters = filters.model_copy(update={"page": 1, "limit": filters.limit + offset - history_offset})
            result, status = TaskModel.get_completed_runs_for_api(history_filters, user_id=user_id, offset=history_offset)
            completed_at = {task["job_id"]: task["last_run"] for task in result["items"]}
            live_tasks = [task for task in live_tasks if completed_at.get(task["job_id"], "") < task["last_run"]]
            items = result["items"] + live_tasks
            field, direction = filters.order.rsplit("_", 1)
            items.sort(key=lambda task: task["id"], reverse=True)
            items.sort(key=lambda task: task.get(field) or "", reverse=direction == "desc")
            page_offset = offset - history_offset
            result = {"items": items[page_offset : page_offset + filters.limit], "total_count": result["total_count"] + len(live_tasks)}
        result["live_tasks_available"] = live_tasks_available
        validated = UserTaskList.model_validate(result)
        return validated.model_dump(mode="json", exclude_none=False), status

    @staticmethod
    def get_completed_runs(filters: TaskRunFilter) -> tuple[dict[str, Any], int]:
        result, status = TaskModel.get_completed_runs_for_api(filters)
        for item in result["items"]:
            if item["status"] == "FAILURE":
                reason = item["result"].get("reason")
                item["result"] = {
                    "message": FAILURE_MESSAGES.get(reason, "The task failed. Check worker logs using the job ID."),
                    "reason": reason if reason in FAILURE_MESSAGES else None,
                    "retryable": bool(item["result"].get("retryable")),
                }
        return UserTaskList.model_validate(result).model_dump(mode="json"), status

    @staticmethod
    def delete_task(task_id: str) -> tuple[dict[str, Any], int]:
        task = TaskModel.get(task_id)
        task_kind = TaskService._resolve_task_kind(task.job_id, task.task) if task else None
        worker_id = task.worker_id if task else None
        user_id = task.user_id if task else None
        result, status = TaskModel.delete(task_id)
        if status == 200:
            notify_task_change([user_id] if user_id else None)
            cache_invalidation_module.cache_invalidation_service.invalidate_model("admin_menu_badges")
            if task_kind == "collector_task":
                cache_invalidation_module.cache_invalidation_service.invalidate_model("osint_source", worker_id)
            elif task_kind == "bot_task":
                cache_invalidation_module.cache_invalidation_service.invalidate_model("bot", worker_id)
        return result, status

    @staticmethod
    def cleanup_history() -> tuple[dict[str, Any], int]:
        from core.service.sbom_upload import expire_uploads

        expire_uploads()
        retention_days = Config.TASK_HISTORY_RETENTION_DAYS
        cutoff = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=retention_days)
        user_ids = list(
            db.session.execute(
                db.select(TaskModel.user_id).where((TaskModel.last_run < cutoff) | TaskModel.last_run.is_(None)).distinct()
            ).scalars()
        )
        deleted = TaskModel.delete_older_than_last_run(cutoff)
        if deleted:
            notify_task_change([user_id for user_id in user_ids if user_id])
        return {
            "message": "Task history cleanup completed",
            "deleted": deleted,
            "cutoff": cutoff.isoformat(),
            "retention_days": retention_days,
        }, 200

    @classmethod
    def save_task_result(cls, submission: TaskSubmission, worker_token: str) -> tuple[dict[str, Any], int]:
        if submission.task == "collector_preview" and not OSINTSource.accepts_preview_result(submission.id, submission.worker_id):
            return {"message": "Preview superseded."}, 200
        if submission.task == "sbom_import_task" and submission.status == "FAILURE":
            from core.service.asset_sbom import SbomImportError
            from core.service.sbom_upload import fail_upload, worker_file

            # The worker may have lost the completion response or the failure callback.
            upload = db.session.get(AssetSbomUpload, submission.id, with_for_update=True)
            if upload and upload.status == "READY":
                submission.status = "SUCCESS"
                submission.result = TaskResult(message="SBOM preview ready")
            elif upload and upload.status == "FAILED":
                # Preserve the worker's specific error when RQ reports the same failure.
                existing = TaskModel.get_by_job_id(submission.id)
                if existing and existing.status == "FAILURE" and existing.task == submission.task:
                    validated = TaskResponseModel.model_validate(existing.to_dict())
                    return validated.model_dump(mode="json", exclude_none=False), 200
            elif upload:
                try:
                    worker_file(upload, worker_token)
                except TransferError:
                    pass  # Expired transfers no longer have a worker token.
                except SbomImportError as exc:
                    return {"error": exc.public_message}, exc.status
                except RedisError:
                    return {"error": "Temporary file storage is unavailable. Please retry."}, 503
                fail_upload(upload)
        task_kind = cls._resolve_task_kind(submission.id, submission.task)
        result_data = cls._get_result_dict_data(submission.result)
        if submission.status == "SUCCESS" and result_data and "bot_stages" in result_data:
            from core.service.bot_pipeline import BotPipelineService

            result, status, applied = BotPipelineService.submit(submission)
            if applied:
                notify_task_change([submission.user_id] if submission.user_id else None)
                try:
                    cls._handle_success_result(submission)
                    if submission.user_id:
                        stories: dict[str, list[str]] = {}
                        for stage in result_data["bot_stages"]:
                            for story_id in dict.fromkeys(stage["story_ids"]):
                                bot_types = stories.setdefault(story_id, [])
                                if stage["bot_type"] not in bot_types:
                                    bot_types.append(stage["bot_type"])
                        realtime_publisher.story_bot_finished(stories, submission.user_id)
                    realtime_publisher.assess_changed()
                except Exception:
                    logger.exception("Bot run committed but post-commit notification failed")
            return result, status

        if (
            task_kind in {"bot_task", "bot_pipeline"}
            and (existing := TaskModel.get_by_job_id(submission.id))
            and existing.status == "SUCCESS"
        ):
            validated = TaskResponseModel.model_validate(existing.to_dict())
            return validated.model_dump(mode="json", exclude_none=False), 200
        result_payload = submission.result.model_dump(mode="json", exclude_none=False)
        payload: dict[str, Any] = {
            "id": submission.id,
            "result": result_payload,
            "status": submission.status,
        }
        if submission.name is not None:
            payload["name"] = submission.name
        if submission.task is not None:
            payload["task"] = submission.task
        if submission.user_id is not None:
            payload["user_id"] = submission.user_id
        if submission.worker_id is not None:
            payload["worker_id"] = submission.worker_id
        if submission.worker_type is not None:
            payload["worker_type"] = submission.worker_type

        result, _ = TaskModel.add_or_update(payload)
        owner_id = result.get("user_id")
        notify_task_change([owner_id] if isinstance(owner_id, str) and owner_id else None)
        if task_kind == "collector_task" and submission.worker_id:
            CollectorHTTPState.update_from_task_result(submission.worker_id, result_payload.get("data"))
        if (
            submission.user_id
            and submission.task == "collector_preview"
            and (submission.worker_id or submission.id.startswith("source_preview_"))
            and submission.status in {"PREVIEW", "FAILURE"}
        ):
            realtime_publisher.osint_source_preview_finished(
                submission.worker_id or submission.id.removeprefix("source_preview_"),
                submission.user_id,
                submission.status,
            )
        if submission.status in {"SUCCESS", "WARNING"} and submission.result is not None:
            cls._handle_success_result(submission)
        elif task_kind in {"collector_task", "bot_task"}:
            cache_invalidation_module.cache_invalidation_service.invalidate_model("admin_menu_badges")
            if task_kind == "collector_task":
                cache_invalidation_module.cache_invalidation_service.invalidate_model("osint_source", submission.worker_id)
            elif task_kind == "bot_task":
                cache_invalidation_module.cache_invalidation_service.invalidate_model("bot", submission.worker_id)
        validated = TaskResponseModel.model_validate(result)
        return validated.model_dump(mode="json", exclude_none=False), 200

    @staticmethod
    def _resolve_task_kind(task_id: str, task_name: str | None) -> str | None:
        task_name = task_name or ""

        if task_name == "gather_word_list" or task_id.startswith("gather_word_list"):
            return "gather_word_list"
        if task_name == "cleanup_token_blacklist" or task_id.startswith("cleanup_token_blacklist"):
            return "cleanup_token_blacklist"
        if task_name == "cleanup_task_history" or task_id.startswith("cleanup_task_history"):
            return "cleanup_task_history"
        if task_name == "presenter_task" or task_id.startswith("presenter_task"):
            return "presenter_task"
        if task_name == "collector_task" or task_name.startswith("collect_") or task_id.startswith("collect_"):
            return "collector_task"
        if task_name == "bot_pipeline":
            return "bot_pipeline"
        if task_name == "bot_task" or task_name.startswith("bot_") or task_id.startswith("bot"):
            return "bot_task"
        return "connector_task" if task_name == "connector_task" else None

    @classmethod
    def _handle_success_result(cls, submission: TaskSubmission) -> None:
        cache_invalidation_module.invalidate_frontend_cache_on_success(200, full=True)
        task_kind = cls._resolve_task_kind(submission.id, submission.task)
        if not task_kind:
            return

        if task_kind == "cleanup_token_blacklist":
            check_time = datetime.now(UTC).replace(tzinfo=None) - Config.JWT_ACCESS_TOKEN_EXPIRES
            TokenBlacklist.delete_older(check_time)
            return

        if task_kind == "collector_task":
            logger.info(
                f"Collector task {submission.id} completed with result: {submission.result.model_dump(mode='json', exclude_none=False)}"
            )
            cache_invalidation_module.cache_invalidation_service.invalidate_model("osint_source", submission.worker_id)
            return

        result_data = cls._get_result_dict_data(submission.result)
        if task_kind == "connector_task":
            if result_data is None:
                logger.error("Invalid connector task result payload")
                return
            handle_misp_connector_result(result_data)
            realtime_publisher.assess_changed()
            cache_invalidation_module.invalidate_frontend_cache_on_success(
                200,
                scopes=(
                    cache_invalidation_module.SCOPE_ASSESS_VIEWS,
                    cache_invalidation_module.SCOPE_STORY_REPORT_VIEWS,
                    cache_invalidation_module.SCOPE_SCHEDULE,
                ),
            )
            return

        if task_kind == "gather_word_list":
            if result_data is None:
                logger.error("Invalid gather_word_list result payload")
                return
            WordList.update_word_list(**result_data)
            return

        if task_kind == "presenter_task":
            cls._handle_presenter_result(result_data, submission.user_id)
            return

        if task_kind == "bot_task":
            cls._handle_bot_result(submission, result_data)

    @staticmethod
    def _handle_presenter_result(result_data: dict[str, Any] | None, user_id: str | None) -> None:
        if result_data is None:
            logger.error("Invalid presenter task result payload")
            return

        product_id = result_data.get("product_id")
        rendered_product = result_data.get("render_result")
        render_revision = result_data.get("render_revision")

        if not isinstance(product_id, str) or not isinstance(rendered_product, str) or not isinstance(render_revision, str):
            logger.error(f"Product {product_id} not found or no render result")
            return

        _, status = Product.update_render_for_id(product_id, rendered_product, render_revision)
        if status == 200 and user_id:
            realtime_publisher.product_rendered(product_id, user_id, "completed")

    @staticmethod
    def _handle_bot_result(submission: TaskSubmission, result_data: dict[str, Any] | None) -> None:
        worker_type = submission.worker_type or ""
        worker_id = submission.worker_id or "UNKNOWN_ID"
        if result_data is None:
            logger.error("Invalid bot task result payload")
            return

        if "bot_stages" in result_data:
            if result_data.get("trigger_dependents", True):
                from core.managers import queue_manager

                filter_data = result_data.get("filter")
                queue_manager.queue_manager.schedule_bot_dependents(
                    worker_id,
                    filter_data if isinstance(filter_data, dict) else None,
                    user_id=submission.user_id,
                )
            return

        bot_result = result_data.get("result")
        if not isinstance(bot_result, dict):
            logger.error("Invalid bot task result data payload")
            return

        affected_story_ids = set()
        if worker_type in TAGGING_BOTS:
            affected_story_ids = NewsItemTagService.set_found_bot_tags(bot_result, actor="bot")

        if worker_type == "INTEL_OWL_BOT":
            TaskService._handle_intelowl_bot_result(bot_result, worker_id)
        else:
            affected_story_ids.update(
                NewsItemTagService.set_worker_execution_attribute(worker_type=worker_type, worker_id=worker_id, found_tags=bot_result)
            )

        refresh_misp_auto_update_jobs(affected_story_ids)

        if result_data.get("trigger_dependents", True):
            from core.managers import queue_manager

            filter_data = result_data.get("filter")
            queue_manager.queue_manager.schedule_bot_dependents(
                worker_id,
                filter_data if isinstance(filter_data, dict) else None,
                user_id=submission.user_id,
            )

    @staticmethod
    def _handle_intelowl_bot_result(bot_result: dict[str, Any], worker_id: str) -> None:
        from core.model.ioc import IOC

        enrichments = bot_result.get("enrichments") or []
        if not isinstance(enrichments, list):
            logger.error("Invalid IntelOwl enrichment payload from worker %s", worker_id)
            return
        IOC.upsert_many([item for item in enrichments if isinstance(item, dict)])

    @staticmethod
    def _get_result_dict_data(result: TaskResult) -> dict[str, Any] | None:
        return result.data if isinstance(result.data, dict) else None
