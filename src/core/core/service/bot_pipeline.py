"""Apply a bot run's staged changes and task result in one database transaction."""

from datetime import UTC, datetime
from typing import Any

from models.news_image import image_caption
from models.task import Task as TaskResponseModel
from models.task import TaskSubmission
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from core.log import logger
from core.managers.db_manager import TRANSACTION_ERRORS, db
from core.model.base_model import UUID_STR_LENGTH
from core.model.bot import Bot
from core.model.ioc import IOC
from core.model.news_item import NewsItem
from core.model.news_item_attachment import NewsItemAttachment
from core.model.news_item_attribute import NewsItemAttribute
from core.model.revision import advance_revisions
from core.model.story import Story
from core.model.task import Task
from core.model.token_usage import TokenUsage
from core.service.misp_auto_update import refresh_misp_auto_update_jobs


TAGGING_BOTS = {"WORDLIST_BOT", "IOC_BOT", "NLP_BOT", "TAGGING_BOT"}
CHANGE_KEYS = {"image_descriptions", "groups", "item_attributes", "story_attributes", "story_updates"}


class InvalidBotRun(ValueError):
    pass


class StaleBotRun(ValueError):
    pass


class BotPipelineService:
    @staticmethod
    def _attributes(value: list) -> list[NewsItemAttribute]:
        try:
            return NewsItemAttribute.load_multiple(value)
        except (TypeError, ValueError) as exc:
            raise InvalidBotRun from exc

    @classmethod
    def submit(cls, submission: TaskSubmission) -> tuple[dict[str, Any], int, bool]:
        if submission.task != "bot_pipeline" and not (submission.task or "").startswith("bot_"):
            return {"error": "Invalid bot run"}, 400, False
        data = submission.result.data
        if not isinstance(data, dict) or not isinstance(data.get("bot_stages"), list):
            return {"error": "Invalid bot run"}, 400, False
        stages = data["bot_stages"]
        revisions = data.get("story_revisions")
        if (
            not stages
            or not isinstance(revisions, dict)
            or any(not isinstance(story_id, str) or type(revision) is not int or revision < 0 for story_id, revision in revisions.items())
        ):
            return {"error": "Invalid bot run"}, 400, False
        try:
            existing = Task.get_by_job_id(submission.id)
            if existing and existing.status == "SUCCESS":
                result = TaskResponseModel.model_validate(existing.to_dict()).model_dump(mode="json", exclude_none=False)
                db.session.commit()
                return result, 200, False

            stories = {story.id: story for story in Story.get_bulk(list(revisions))}
            if len(stories) != len(revisions) or any(stories[story_id].revision != revision for story_id, revision in revisions.items()):
                raise StaleBotRun
            allowed_items = {item.id: item for story in stories.values() for item in story.news_items}
            run_filter = data.get("filter")
            regenerate_story_id = (
                run_filter.get("story_id") if isinstance(run_filter, dict) and run_filter.get("missing_image_description") is False else None
            )
            # Stage order is significant. Advance the first revision for every write
            # in ID order before applying any stage, including grouping.
            affected_story_ids = cls._write_set(stages, stories, allowed_items, regenerate_story_id)
            writable = {key: stories[key] for key in sorted(affected_story_ids)}
            advance_revisions(writable.values())
            numbers = {key: story.revision for key, story in writable.items()}
            for stage in stages:
                cls._apply_stage(stage, writable, allowed_items, numbers, regenerate_story_id)

            result_payload = submission.result.model_dump(mode="json", exclude_none=False)
            task_data: dict[str, Any] = {
                "id": submission.id,
                "name": submission.name,
                "task": submission.task,
                "user_id": submission.user_id,
                "worker_id": submission.worker_id,
                "worker_type": submission.worker_type,
                "result": result_payload,
                "status": submission.status,
            }
            result, _ = Task.add_or_update(task_data, commit=False)
            if submission.task == "bot_pipeline":
                run = Task.get_by_job_id(submission.id)
                assert run is not None
                cls.record_stage_results(run)
            db.session.commit()
        except StaleBotRun:
            db.session.rollback()
            return {"error": "Stories changed during bot run. Retry the run."}, 409, False
        except InvalidBotRun:
            db.session.rollback()
            return {"error": "Invalid bot run"}, 400, False
        except IntegrityError:
            db.session.rollback()
            if (existing := Task.get_by_job_id(submission.id)) and existing.status == "SUCCESS":
                return TaskResponseModel.model_validate(existing.to_dict()).model_dump(mode="json", exclude_none=False), 200, False
            logger.exception("Failed to commit bot run %s", submission.id)
            return {"error": "Bot run could not be saved"}, 500, False
        except TRANSACTION_ERRORS:
            raise
        except Exception:
            db.session.rollback()
            logger.exception("Failed to apply bot run %s", submission.id)
            return {"error": "Bot run could not be saved"}, 500, False

        if affected_story_ids:
            try:
                refresh_misp_auto_update_jobs(affected_story_ids)
            except Exception:
                logger.exception("Bot run committed but MISP refresh failed")
        return TaskResponseModel.model_validate(result).model_dump(mode="json", exclude_none=False), 200, True

    @staticmethod
    def record_stage_results(run: Task) -> None:
        """Project committed pipeline stages into each bot's execution history."""
        data = run.to_dict()["result"].get("data") or {}
        if run.task != "bot_pipeline" or run.status != "SUCCESS" or not isinstance(data, dict):
            return
        for stage in data.get("bot_stages", []):
            bot_id = stage["bot_id"]
            job_id = f"{run.job_id}:bot:{bot_id}"
            if Task.get_by_job_id(job_id) or not Bot.get(bot_id):
                continue
            warning = bool(stage["result"].get("errors"))
            entry = Task(
                id=job_id,
                name=run.name,
                task=f"bot_{bot_id}",
                worker_id=bot_id,
                worker_type=stage["bot_type"],
                user_id=run.user_id,
                status="WARNING" if warning else "SUCCESS",
                result={
                    "message": "Pipeline step completed with warnings." if warning else "Pipeline step completed successfully.",
                    "data": {"pipeline_job_id": run.job_id},
                },
            )
            entry.last_run = run.last_run
            entry.last_success = run.last_run
            db.session.add(entry)

    @staticmethod
    def _caption_change(image: NewsItemAttachment, value: Any, regenerate: bool) -> str | None:
        if not image.is_image:
            raise InvalidBotRun
        try:
            caption = image_caption.validate_python(value)
        except ValidationError:
            raise InvalidBotRun from None
        if image.description is None or (regenerate and image.description != caption):
            return caption
        return None

    @classmethod
    def _write_set(cls, stages: list, stories: dict[str, Story], items: dict[str, NewsItem], regenerate_story_id: str | None) -> set[str]:
        affected = set()
        for stage in stages:
            if not isinstance(stage, dict) or not isinstance(result := stage.get("result"), dict):
                raise InvalidBotRun
            ids = stage.get("story_ids")
            if not isinstance(ids, list) or any(not isinstance(key, str) or key not in stories for key in ids):
                raise InvalidBotRun
            if not result.get("errors"):
                # Even a successful stage with no findings writes its completion attribute.
                affected.update(ids)
            elif stage.get("bot_type") == "IMAGE2TEXT_BOT":
                # Partial stages only change stories with a usable caption.
                changes = result.get("changes") or {}
                if not isinstance(changes, dict) or not isinstance(captions := changes.get("image_descriptions", {}), dict):
                    raise InvalidBotRun
                for image in NewsItemAttachment.get_bulk(list(captions)):
                    item = items.get(image.news_item_id)
                    if (
                        item
                        and item.story_id
                        and item.story_id in ids
                        and cls._caption_change(image, captions[image.id], item.story_id == regenerate_story_id)
                    ):
                        affected.add(item.story_id)
        return affected

    @staticmethod
    def _record_token_usage(bot: Bot, token_usage: Any) -> None:
        """Add one row per provider call of a successful stage; the run's commit makes this exactly once."""
        if (
            not isinstance(token_usage, dict)
            or not isinstance(endpoint_id := token_usage.get("llm_endpoint_id"), str | None)
            or len(endpoint_id or "") > UUID_STR_LENGTH
            or any(not isinstance(token_usage.get(key), str) for key in ("endpoint_name", "model", "api_format"))
            or not isinstance(token_usage.get("calls"), list)
        ):
            raise InvalidBotRun
        # The bot may have lost its LLM feature during the run, e.g. Image2Text switched to Media Miner.
        if not (feature := bot.llm_feature):
            return
        for usage in token_usage["calls"]:
            TokenUsage.record(
                feature,
                endpoint_id,
                token_usage["endpoint_name"],
                token_usage["model"],
                token_usage["api_format"],
                usage,
            )

    @classmethod
    def _apply_stage(
        cls,
        stage: Any,
        stories: dict[str, Story],
        allowed_items: dict[str, NewsItem],
        numbers: dict[str, int],
        regenerate_story_id: str | None,
    ) -> None:
        bot_id, bot_type, result = stage.get("bot_id"), stage.get("bot_type"), stage["result"]
        bot = Bot.get(bot_id) if isinstance(bot_id, str) else None
        if not bot or bot.type.name != bot_type:
            raise InvalidBotRun
        story_ids = set(stage["story_ids"])
        changes = result.get("changes") or {}
        if not isinstance(changes, dict) or set(changes) - CHANGE_KEYS:
            raise InvalidBotRun

        def record(story: Story, note: str) -> None:
            if story.id not in stories:
                raise InvalidBotRun
            story.record_revision(note=note, number=numbers.pop(story.id, None))

        tag_counts: dict[str, int] = {}
        if bot_type in TAGGING_BOTS:
            for item_id, tags in result.items():
                if item_id in {"message", "changes"}:
                    continue
                if item_id not in allowed_items or not isinstance(tags, (dict, list)):
                    raise InvalidBotRun
                if not tags:
                    continue
                item = allowed_items[item_id]
                if not (story := item.story):
                    raise InvalidBotRun
                _, status = item.set_tags(tags, replace=False, update_story=False, commit=False)
                if status != 200:
                    raise InvalidBotRun
                story.update_status(change="bot")
                record(story, "set_news_item_tags")
                tag_counts[story.id] = tag_counts.get(story.id, 0) + len(tags)

        if "image_descriptions" in changes:
            captions = changes["image_descriptions"]
            if bot_type != "IMAGE2TEXT_BOT" or not isinstance(captions, dict):
                raise InvalidBotRun
            images = NewsItemAttachment.get_bulk(list(captions))
            if len(images) != len(captions):
                raise InvalidBotRun
            changes_by_story: dict[Story, list[tuple[NewsItemAttachment, str]]] = {}
            for image in images:
                item = allowed_items.get(image.news_item_id)
                if not item or not item.story or item.story.id not in story_ids:
                    raise InvalidBotRun
                if caption := cls._caption_change(image, captions[image.id], item.story_id == regenerate_story_id):
                    changes_by_story.setdefault(item.story, []).append((image, caption))

            for story, edits in changes_by_story.items():
                for image, caption in edits:
                    image.description = caption
                story.updated = story.utcnow()
                story.update_status(change="bot", refresh_timestamps=False)
                record(story, "image_descriptions")

        item_attributes = changes.get("item_attributes", {})
        if not isinstance(item_attributes, dict):
            raise InvalidBotRun
        for item_id, attributes in item_attributes.items():
            if item_id not in allowed_items or not isinstance(attributes, list):
                raise InvalidBotRun
            item = allowed_items[item_id]
            if not item.story:
                raise InvalidBotRun
            item.apply_attributes(cls._attributes(attributes), "bot")
            record(item.story, "update_news_item_attributes")

        story_attributes = changes.get("story_attributes", {})
        if not isinstance(story_attributes, dict):
            raise InvalidBotRun
        for story_id, attributes in story_attributes.items():
            if story_id not in stories or not isinstance(attributes, list):
                raise InvalidBotRun
            story = Story.get(story_id)
            if not story:
                raise InvalidBotRun
            story.patch_attributes(cls._attributes(attributes))
            story.update_status(change="bot")
            record(story, "update_story_attributes")

        updates = changes.get("story_updates", {})
        if not isinstance(updates, dict):
            raise InvalidBotRun
        for story_id, values in updates.items():
            if story_id not in stories or not isinstance(values, dict) or not values or set(values) - {"title", "summary"}:
                raise InvalidBotRun
            story = Story.get(story_id)
            if not story or any(not isinstance(value, str) for value in values.values()):
                raise InvalidBotRun
            for key, value in values.items():
                setattr(story, key, value)
            story.update_status(change="bot")
            record(story, "update")

        groups = changes.get("groups", [])
        if not isinstance(groups, list):
            raise InvalidBotRun
        for group in groups:
            if not isinstance(group, list) or len(group) < 2 or any(story_id not in stories for story_id in group):
                raise InvalidBotRun
            _, status = Story.group_stories(group, actor="bot", commit=False, batch_stories=stories, reserved_revisions=numbers)
            if status == 409:
                raise StaleBotRun
            if status != 200:
                raise InvalidBotRun

        if (token_usage := stage.get("token_usage")) is not None:
            cls._record_token_usage(bot, token_usage)

        if bot_type == "INTEL_OWL_BOT":
            enrichments = result.get("enrichments", [])
            if not isinstance(enrichments, list) or any(not isinstance(item, dict) for item in enrichments):
                raise InvalidBotRun
            IOC.upsert_many(enrichments, commit=False)

        # Empty findings still complete a run; partial enrichment errors remain eligible for retry.
        if not result.get("errors"):
            now = datetime.now(UTC).isoformat()
            for story_id in sorted(story_ids):
                if story := Story.get(story_id):
                    count = f"|count={tag_counts.get(story_id, 0)}" if bot_type in TAGGING_BOTS else ""
                    story.upsert_attribute(NewsItemAttribute(bot_type, f"worker_id={bot_id}{count}|{now}"))
                    record(story, "set_worker_execution_attribute")
