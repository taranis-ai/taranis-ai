"""RQ Bot Tasks

Functions for executing bots to process news items.
"""

from functools import partial
from typing import Any

from models.llm import LLM_BOT_FEATURES
from models.task import BotTokenUsage
from models.types import TLPLevel
from models.worker_parameters import effective_parameter_values
from rq import Retry, get_current_job
from rq.job import Job
from rq.timeouts import JobTimeoutException

import worker.bots
from worker.bot_api import BotServiceUnavailableError, BotTagSaveError
from worker.core_api import CoreApi, build_failure_task_result, build_success_task_result
from worker.http_client import http_session_scope
from worker.llm import LLMConfigurationError, LLMTaskError
from worker.llm_batch import BatchExecutionError
from worker.log import logger
from worker.task_events import task_started
from worker.telemetry import instrument_job


TAGGING_BOTS = {"WORDLIST_BOT", "IOC_BOT", "NLP_BOT", "TAGGING_BOT"}
JOB_TIMEOUT_MESSAGE = "Bot stopped after repeated execution timeouts without progress. Check worker logs or increase EXECUTION_TIMEOUT. Saved tags are retained."


def _save_checkpoint(job: Job, state: dict) -> None:
    state["progress"] = state.get("progress", 0) + 1
    job.save_meta()


def _retry_timeout(job: Job) -> Retry | None:
    # Resume only fully persisted checkpoints, including completed stage/context updates.
    job.refresh()
    state = job.meta.get("bot_pipeline") or job.meta.get("llm_batch") or {}
    progress = state.get("progress", 0)
    previous = job.meta.get("bot_timeout", {"progress": 0, "stalled": 0})
    stalled = previous["stalled"] + 1 if previous["progress"] == progress else 0
    job.meta["bot_timeout"] = {"progress": progress, "stalled": stalled}
    job.save_meta()
    if stalled >= 3:
        return None
    logger.warning(f"Bot job {job.id} exceeded its attempt deadline; requeueing immediately from checkpoint")
    # Batch polling shares RQ's retry counter; only consecutive stalled timeouts limit continuation.
    return Retry(max=(job.number_of_retries or 0) + 1, interval=0)


@instrument_job
@http_session_scope()
@task_started
def bot_task(bot_id: str, filter: dict | None = None, trigger_dependents: bool = True):
    """Execute a bot to process news items.

    Args:
        bot_id: ID of the bot to execute
        filter: Optional filter to limit which items the bot processes

    Returns:
        Result from the bot execution

    Raises:
        ValueError: If bot not found or misconfigured
    """
    job = get_current_job()
    core_api = CoreApi()
    task_name = f"bot_{bot_id}"
    task_id = job.id if job else task_name
    worker_type = "BOT_TASK"

    logger.info(f"Starting bot task with job id {job.id if job else 'manual'}")

    try:
        batch_state = job.meta.get("llm_batch") if job and isinstance(job.meta, dict) else None
        bot_config = batch_state["config"] if batch_state else core_api.get_bot_config(bot_id)
        if not bot_config:
            raise ValueError(f"Bot with id {bot_id} not found")

        worker_type = bot_config.get("type", worker_type).upper()
        if not job and (bot_config.get("llm_endpoint") or {}).get("processing_mode") == "openrouter_batch":
            raise RuntimeError("Batch processing requires a queued job")
        checkpointed = worker_type.lower() in LLM_BOT_FEATURES or worker_type in TAGGING_BOTS
        if job and checkpointed and batch_state is None:
            batch_state = {"config": bot_config}
            job.meta["llm_batch"] = batch_state
            job.save_meta()
        bot = _bot_for_config(bot_config)
        bot_result = _execute_by_config(
            bot_config,
            filter,
            bot=bot,
            batch_state=batch_state,
            save_batch_state=partial(_save_checkpoint, job, batch_state) if job and batch_state is not None else None,
        )
        if isinstance(bot_result, Retry):
            return bot_result
        if bot_result is None:
            raise RuntimeError(f"Bot {bot_id} returned no result")
        saved = core_api.save_task_result(
            task_id,
            task_name,
            "SUCCESS",
            worker_id=bot_id,
            worker_type=worker_type,
            result=build_success_task_result(
                default_message=f"Bot {bot_id} executed successfully",
                output=bot_result,
                base_data={
                    "bot_id": bot_id,
                    "filter": filter,
                    "trigger_dependents": trigger_dependents,
                    "bot_stages": [
                        _stage(
                            bot_id,
                            worker_type,
                            bot_result,
                            list(getattr(bot, "story_revisions", {})),
                            _token_usage(bot_config, batch_state),
                        )
                    ],
                    "story_revisions": getattr(bot, "story_revisions", {}),
                },
                merge_dict_data=False,
            ),
        )
        if not saved:
            raise RuntimeError("Bot result could not be submitted")
        if batch_state is not None:
            assert job is not None
            job.meta.pop("llm_batch", None)
            job.meta.pop("bot_timeout", None)
            job.save_meta()
        return (
            {"worker_id": bot_id, "worker_type": worker_type, **bot_result}
            if isinstance(bot_result, dict)
            else {"worker_id": bot_id, "worker_type": worker_type, "result": bot_result}
        )
    except Exception as exc:
        if isinstance(exc, JobTimeoutException) and job and (retry := _retry_timeout(job)):
            return retry
        not_found = isinstance(exc, ValueError) and exc.args == (f"Bot with id {bot_id} not found",)
        empty_result = isinstance(exc, RuntimeError) and exc.args == (f"Bot {bot_id} returned no result",)
        logger.exception("Bot execution failed")
        if isinstance(exc, JobTimeoutException):
            error_message = JOB_TIMEOUT_MESSAGE
            reason = "job_timeout"
            retryable = True
        elif isinstance(exc, (BotServiceUnavailableError, BotTagSaveError, LLMConfigurationError, LLMTaskError, BatchExecutionError)):
            error_message = exc.public_message
            reason = exc.reason
            retryable = exc.retryable
        elif not_found:
            error_message = f"Bot with id {bot_id} not found"
            reason = "bot_not_found"
            retryable = False
        elif empty_result:
            error_message = f"Bot {bot_id} returned no result"
            reason = "bot_empty_result"
            retryable = False
        else:
            error_message = "Bot execution failed"
            reason = "bot_execution_failed"
            retryable = False
        core_api.save_task_result(
            task_id,
            task_name,
            "FAILURE",
            worker_id=bot_id,
            worker_type=worker_type,
            result=build_failure_task_result(
                error_message,
                reason=reason,
                retryable=retryable,
                data={"bot_id": bot_id, "filter": filter, "trigger_dependents": trigger_dependents},
            ),
        )
        raise


def _bot_for_config(bot_config: dict):
    """Create the configured bot."""
    bot_type = bot_config.get("type")
    if not bot_type:
        raise ValueError("Bot has no type")
    bots = {
        "analyst_bot": worker.bots.AnalystBot,
        "grouping_bot": worker.bots.GroupingBot,
        "tagging_bot": worker.bots.TaggingBot,
        "wordlist_bot": worker.bots.WordlistBot,
        "nlp_bot": worker.bots.NLPBot,
        "story_bot": worker.bots.StoryBot,
        "ioc_bot": worker.bots.IOCBot,
        "image2text_bot": worker.bots.Image2TextBot,
        "intel_owl_bot": worker.bots.IntelOwlBot,
        "summary_bot": worker.bots.SummaryBot,
        "sentiment_analysis_bot": worker.bots.SentimentAnalysisBot,
        "cybersec_classifier_bot": worker.bots.CyberSecClassifierBot,
    }

    bot_class = bots.get(bot_type)
    if not bot_class:
        raise ValueError(f"Bot type '{bot_type}' not implemented")
    return bot_class()


def _execute_by_config(bot_config: dict, filter: dict | None = None, bot=None, batch_state: dict | None = None, save_batch_state=None):
    bot = bot or _bot_for_config(bot_config)
    bot_type = bot_config["type"]
    bot_params: dict[str, Any] = effective_parameter_values(bot_type, bot_config.get("parameters", {}))

    if bot_type in LLM_BOT_FEATURES:
        bot_params["llm_endpoint"] = bot_config.get("llm_endpoint")

    if filter:
        # Runtime filters are transient task data, not persisted parameters.
        bot_params["filter"] = filter

    if batch_state is not None:
        if "stories" not in batch_state:
            batch_state["stories"] = bot.get_stories(dict(bot_params))
        bot.story_revisions = batch_state.setdefault(
            "story_revisions", {story["id"]: story["revision"] for story in batch_state["stories"] if "revision" in story}
        )
        bot.pipeline_stories = batch_state["stories"]
        bot.saved_tag_items = batch_state.setdefault("saved_tag_items", {})
        bot.save_tag_state = save_batch_state
        bot_params["_stories"] = batch_state["stories"]
        bot_params["_llm_batch_state"] = batch_state
        bot_params["_save_llm_batch_state"] = save_batch_state

    return bot.execute(bot_params)


def _stage(bot_id: str, bot_type: str, result: dict, story_ids: list[str], token_usage: dict | None = None) -> dict:
    stage = {"bot_id": bot_id, "bot_type": bot_type, "story_ids": story_ids, "result": result}
    if token_usage:
        stage["token_usage"] = token_usage
    return stage


def _token_usage(config: dict, state: dict | None) -> dict | None:
    endpoint = config.get("llm_endpoint")
    calls = (state or {}).get("usage")
    if not endpoint or not calls:
        return None
    return BotTokenUsage(
        llm_endpoint_id=config.get("llm_endpoint_id"),
        endpoint_name=endpoint["name"],
        model=endpoint.get("model", ""),
        api_format=endpoint.get("api_format", "responses"),
        calls=calls,
    ).model_dump()


def _apply_context(stories: dict[str, dict], aliases: dict[str, str], bot_type: str, result: dict) -> None:
    changes = result.get("changes") or {}
    items = {item["id"]: item for story in stories.values() for item in story.get("news_items", [])}
    if bot_type in TAGGING_BOTS:
        for item_id, tags in result.items():
            if item := items.get(item_id):
                existing = item.setdefault("tags", [])
                if isinstance(existing, dict):
                    existing = list(existing.values())
                    item["tags"] = existing
                names = {tag.get("name") for tag in existing if isinstance(tag, dict)}
                incoming = (
                    ((name, value.get("tag_type", "misc") if isinstance(value, dict) else value) for name, value in tags.items())
                    if isinstance(tags, dict)
                    else ((tag.get("name"), tag.get("tag_type", "misc")) if isinstance(tag, dict) else (tag, "misc") for tag in tags)
                )
                for name, tag_type in incoming:
                    if isinstance(name, str) and name not in names:
                        existing.append({"name": name, "tag_type": tag_type})
                        names.add(name)
    if captions := changes.get("image_descriptions"):
        for item in items.values():
            for image in item.get("images", []):
                if image["id"] in captions:
                    image["description"] = captions[image["id"]]
    for item_id, attributes in changes.get("item_attributes", {}).items():
        if item := items.get(item_id):
            existing = item.setdefault("attributes", [])
            if isinstance(existing, list):
                existing = {attribute["key"]: attribute for attribute in existing}
            for attribute in attributes:
                existing[attribute["key"]] = attribute
            item["attributes"] = list(existing.values())
    for story_id, attributes in changes.get("story_attributes", {}).items():
        if story := stories.get(aliases.get(story_id, story_id)):
            existing = story.setdefault("attributes", {})
            for attribute in attributes:
                existing[attribute["key"]] = attribute
    for story_id, updates in changes.get("story_updates", {}).items():
        if story := stories.get(aliases.get(story_id, story_id)):
            story.update(updates)
    normalized_groups = []
    for group in changes.get("groups", []):
        resolved = list(dict.fromkeys(aliases.get(story_id, story_id) for story_id in group))
        if len(resolved) < 2:
            continue
        normalized_groups.append(resolved)
        if resolved[0] not in stories:
            continue
        target = stories[resolved[0]]
        for source_id in resolved[1:]:
            if source := stories.pop(source_id, None):
                target["news_items"].extend(source.get("news_items", []))
                aliases[source_id] = resolved[0]
        for old_id, current_id in list(aliases.items()):
            if current_id in resolved[1:]:
                aliases[old_id] = resolved[0]
    if "groups" in changes:
        changes["groups"] = normalized_groups
    if bot_type in TAGGING_BOTS or "groups" in changes:
        for story in stories.values():
            story["tags"] = {
                tag["name"]: tag
                for item in story.get("news_items", [])
                for tag in item.get("tags", [])
                if isinstance(tag, dict) and isinstance(tag.get("name"), str)
            }


@instrument_job
@http_session_scope()
@task_started
def bot_pipeline_task(bot_ids: list[str], filter: dict | None = None):
    """Run a configured DAG with one story snapshot and one successful submission."""
    job = get_current_job()
    run_id = job.id if job else "bot_pipeline"
    core_api = CoreApi()
    try:
        state: dict[str, Any] | None = job.meta.get("bot_pipeline") if job and isinstance(job.meta, dict) else None
        if state is None:
            configs = []
            filters = {}
            for bot_id in bot_ids:
                config = core_api.get_bot_config(bot_id)
                if not config:
                    raise ValueError("Bot configuration is unavailable")
                bot = _bot_for_config(config)
                params = effective_parameter_values(config["type"], config.get("parameters", {}))
                if filter:
                    params["filter"] = filter
                filters[bot_id] = bot.get_filter_dict(dict(params))
                configs.append(config)

            uses_batch = any((config.get("llm_endpoint") or {}).get("processing_mode") == "openrouter_batch" for config in configs)
            if uses_batch and not job:
                raise RuntimeError("Batch processing requires a queued job")
            snapshot = core_api.get_pipeline_stories(filters)
            if snapshot is None:
                raise RuntimeError("Bot stories could not be loaded")
            state = {
                "configs": configs,
                "snapshot": snapshot,
                "stories": {story["id"]: story for story in snapshot["stories"]},
                "aliases": {},
                "stages": [],
                "llm_batch": {},
            }
            if job:
                job.meta["bot_pipeline"] = state
                job.save_meta()

        snapshot = state["snapshot"]
        stories = state["stories"]
        aliases = state["aliases"]
        stages = state["stages"]
        for config in state["configs"][len(stages) :]:
            bot = _bot_for_config(config)
            bot_id = config["id"]
            selected = snapshot["selected"][bot_id]
            selected_ids = list(dict.fromkeys(aliases.get(story_id, story_id) for story_id in selected))
            bot.pipeline_stories = [stories[story_id] for story_id in selected_ids if story_id in stories]
            batch_state = state["llm_batch"]
            if isinstance(bot, worker.bots.Image2TextBot) and aliases:
                # Grouping is still uncommitted in Core. Each original member limits the surviving story.
                allowed = TLPLevel(config.get("parameters", {}).get("MAX_TLP", TLPLevel.GREEN)).get_accessible_levels()
                restricted = {aliases.get(story["id"], story["id"]) for story in snapshot["stories"] if story.get("tlp_level") not in allowed}
                bot.pipeline_stories = [story for story in bot.pipeline_stories if story["id"] not in restricted]
                batch_state["stories"] = bot.pipeline_stories
            bot.story_revisions = snapshot["revisions"]
            batch_state["story_revisions"] = snapshot["revisions"]
            result = _execute_by_config(
                config,
                filter,
                bot=bot,
                batch_state=batch_state,
                save_batch_state=partial(_save_checkpoint, job, state) if job else None,
            )
            if isinstance(result, Retry):
                return result
            if result is None:
                raise RuntimeError("Bot returned no result")
            bot_type = config["type"].upper()
            stages.append(
                _stage(bot_id, bot_type, result, [story["id"] for story in bot.pipeline_stories], _token_usage(config, batch_state))
            )
            _apply_context(stories, aliases, bot_type, result)
            state["llm_batch"] = {}
            if job and "bot_pipeline" in job.meta:
                _save_checkpoint(job, state)

        saved = core_api.save_task_result(
            run_id,
            "bot_pipeline",
            "SUCCESS",
            worker_type="BOT_PIPELINE",
            result=build_success_task_result(
                default_message=f"Ran {len(stages)} bots",
                data={
                    "bot_stages": stages,
                    "story_revisions": snapshot["revisions"],
                    "filter": filter,
                    "trigger_dependents": False,
                },
            ),
        )
        if not saved:
            raise RuntimeError("Bot pipeline result could not be submitted")
        if job and "bot_pipeline" in job.meta:
            job.meta.pop("bot_pipeline")
            job.meta.pop("bot_timeout", None)
            job.save_meta()
        return {"worker_type": "BOT_PIPELINE", "bots": bot_ids, "stories": len(snapshot["stories"])}
    except Exception as exc:
        if isinstance(exc, JobTimeoutException) and job and (retry := _retry_timeout(job)):
            return retry
        logger.exception("Bot pipeline failed")
        is_public = isinstance(exc, (BotServiceUnavailableError, BotTagSaveError, LLMConfigurationError, LLMTaskError, BatchExecutionError))
        timed_out = isinstance(exc, JobTimeoutException)
        core_api.save_task_result(
            run_id,
            "bot_pipeline",
            "FAILURE",
            worker_type="BOT_PIPELINE",
            result=build_failure_task_result(
                JOB_TIMEOUT_MESSAGE if timed_out else exc.public_message if is_public else "Bot pipeline failed",
                reason="job_timeout" if timed_out else exc.reason if is_public else "bot_pipeline_failed",
                retryable=timed_out or (exc.retryable if is_public else False),
                data={"bot_ids": bot_ids, "filter": filter},
            ),
        )
        raise
