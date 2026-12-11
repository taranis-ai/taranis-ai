"""Probe shared LLM endpoints through the existing worker queue."""

import hashlib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from models.llm import LLM_BOT_FEATURES
from redis.exceptions import RedisError, WatchError
from rq import Retry

from core.config import Config
from core.log import logger
from core.managers import queue_manager
from core.managers.db_manager import db
from core.service.cache_invalidation import invalidate_frontend_cache_on_success
from core.service.task_events import notify_task_change


if TYPE_CHECKING:
    from core.model.bot import Bot

STARTUP_RECHECKS = "taranis:endpoint-health:startup-rechecks"
RETRY_INTERVALS = [10, 30, 120, 300]
MESSAGES = {
    "embedding_dimensions_mismatch": "Embedding output does not match the configured dimensions. Clear the dimension override for Automatic, or choose a supported size.",
    "embedding_dimensions_unsupported": "Embedding output exceeds the supported size of 16000 dimensions. Select a smaller output size.",
    "pending": "Endpoint check pending.",
    "up": "Endpoint check succeeded.",
    "down": "Endpoint check failed. Check the URL, credentials, model, and service availability. Save to test again.",
    "n/a": "Endpoint checks require an enabled worker queue.",
    "disabled": "Endpoint disabled. Health checks and bot scheduling are paused.",
}


def endpoint_config(kind: str, endpoint_id: str) -> dict | None:
    from core.model.settings import Settings

    if kind == "llm":
        return Settings.get_settings()["llm_endpoints"].get(endpoint_id)
    return None


def extraction_probe(endpoint_id: str) -> dict | None:
    from core.model.settings import Settings

    if not Config.HRAG_ENABLED:
        return None
    settings = Settings.get_settings()
    selected = settings.get("llm_extraction_endpoint") or settings.get("llm_default_endpoint")
    endpoint = Settings.get_llm_endpoint("extraction", settings)
    if selected != endpoint_id or not endpoint or endpoint["processing_mode"] != "realtime":
        return None
    effort = settings["hrag_extraction_reasoning_effort"]
    return {"api_format": endpoint["api_format"], "reasoning_effort": None if effort == "default" else effort}


def fingerprint(config: dict) -> str:
    return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()


def state_key(kind: str, endpoint_id: str) -> str:
    return f"taranis:endpoint-health:{kind}:{endpoint_id}"


def read_state(kind: str, endpoint_id: str) -> dict:
    qm = getattr(queue_manager, "queue_manager", None)
    if not Config.QUEUE_ENABLED or not qm or not qm.redis:
        return {}
    try:
        return json.loads(qm.redis.get(state_key(kind, endpoint_id)) or "{}")
    except (RedisError, ValueError):
        logger.exception("Failed to read endpoint health")
        return {}


def get_status(kind: str, endpoint_id: str, config: dict) -> dict:
    if not config.get("enabled", True):
        return {"status": "disabled", "message": MESSAGES["disabled"], "checked_at": None}
    state = read_state(kind, endpoint_id)
    current = state.get("fingerprint") == fingerprint(config)
    status = state.get("status", "pending") if current else "pending"
    if not Config.QUEUE_ENABLED:
        status = "n/a"
    message = MESSAGES.get(state.get("failure_reason") or "", MESSAGES[status]) if current and status == "down" else MESSAGES[status]
    if status == "down" and state.get("enqueue_failed"):
        message = "Endpoint check could not be queued. Save to test again."
    return {
        "status": status,
        "message": message,
        "checked_at": state.get("checked_at") if current else None,
        "embedding_dimensions": state.get("embedding_dimensions") if current else None,
    }


def bot_status(bot: "Bot") -> dict | None:
    from core.model.settings import Settings

    if not bot.enabled:
        return None
    if bot.type.value in LLM_BOT_FEATURES:
        settings = Settings.get_settings()
        endpoint_id = bot.get_llm_endpoint_id(settings)
        if endpoint_id and (config := settings["llm_endpoints"].get(endpoint_id)):
            return get_status("llm", endpoint_id, config)
        return None
    return None


def schedule_check(kind: str, endpoint_id: str, preserve_active: bool = False, preserve_success: bool = False) -> bool:
    from core.model.settings import Settings

    qm = getattr(queue_manager, "queue_manager", None)
    if not Config.QUEUE_ENABLED:
        return True
    if not qm or not qm.redis:
        return False
    key = state_key(kind, endpoint_id)
    attempted = None

    def enqueue(pipe):
        nonlocal attempted
        attempted = None
        # Read live settings after WATCH, bypassing the transaction's cached settings snapshot.
        raw_state = pipe.get(key)
        try:
            state = json.loads(raw_state or "{}")
        except ValueError:
            logger.exception("Failed to read endpoint health")
            state = {}
        query = db.select(Settings.settings).filter_by(singleton_key=Settings.SINGLETON_KEY)
        settings = Settings.with_defaults(db.session.execute(query).scalar_one_or_none())
        config = settings["llm_endpoints"].get(endpoint_id) if kind == "llm" else None
        if not config or not config.get("enabled", True):
            if raw_state:
                pipe.multi()
                pipe.delete(key)
            return
        current_fingerprint = fingerprint(config)
        if state.get("fingerprint") == current_fingerprint:
            if state.get("status") == "up" and preserve_success and not pipe.sismember(STARTUP_RECHECKS, endpoint_id):
                return
            if (
                state.get("status") != "up"
                and preserve_active
                and (check_id := state.get("check_id"))
                and queue_manager.active_job_status(pipe, check_id)
            ):
                return

        check_id = uuid4().hex
        pending = json.dumps({"check_id": check_id, "fingerprint": current_fingerprint, "status": "pending"}).encode()
        attempted = (raw_state, pending, current_fingerprint)
        pipe.multi()
        if not qm.enqueue_task(
            "misc",
            "check_endpoint",
            kind,
            endpoint_id,
            check_id,
            job_id=check_id,
            retry=Retry(max=len(RETRY_INTERVALS), interval=RETRY_INTERVALS),
            job_timeout=180 * len(config.get("api_formats", {"responses": {}})),
            pipeline=pipe,
        ):
            raise RuntimeError("Could not enqueue endpoint check")
        pipe.set(key, pending)

    try:
        changed = qm.redis.transaction(enqueue, key)
        if changed:
            notify_task_change()
    except (RedisError, RuntimeError, ValueError):
        logger.exception("Failed to schedule endpoint check for %s %s", kind, endpoint_id)
        if attempted:
            previous, pending, attempted_fingerprint = attempted

            def mark_failed(pipe):
                if pipe.get(key) in (previous, pending):
                    pipe.multi()
                    pipe.set(key, json.dumps({"fingerprint": attempted_fingerprint, "status": "down", "enqueue_failed": True}))

            try:
                qm.redis.transaction(mark_failed, key)
            except RedisError:
                logger.exception("Failed to record endpoint check submission failure")
        invalidate_frontend_cache_on_success(200, models=("settings", "bot", "core_health", "dashboard", "admin_menu_badges"))
        return False
    if changed or not preserve_active:
        invalidate_frontend_cache_on_success(200, models=("settings", "bot", "core_health", "dashboard", "admin_menu_badges"))
    return True


def schedule_all(only_missing_or_failed: bool = False) -> None:
    from core.model.settings import Settings

    for endpoint_id in Settings.get_settings()["llm_endpoints"]:
        schedule_check("llm", endpoint_id, preserve_active=True, preserve_success=only_missing_or_failed)


def record_result(
    kind: str, endpoint_id: str, check_id: str, healthy: bool, *, embedding_dimensions: int | None = None, failure_reason: str | None = None
) -> bool:
    qm = getattr(queue_manager, "queue_manager", None)
    if not Config.QUEUE_ENABLED or not qm or not qm.redis:
        return False
    config = endpoint_config(kind, endpoint_id)
    if config is None or not config.get("enabled", True):
        return False
    key = state_key(kind, endpoint_id)
    connection = qm.redis
    try:
        with connection.pipeline() as pipe:
            pipe.watch(key)
            state = json.loads(pipe.get(key) or "{}")
            if state.get("check_id") != check_id or state.get("fingerprint") != fingerprint(config):
                return False
            state.update(
                status="up" if healthy else "down",
                checked_at=datetime.now(UTC).isoformat(),
                embedding_dimensions=embedding_dimensions,
                failure_reason=failure_reason,
            )
            pipe.multi()
            pipe.set(key, json.dumps(state))
            pipe.srem(STARTUP_RECHECKS, endpoint_id)
            pipe.execute()
    except WatchError:
        return False
    invalidate_frontend_cache_on_success(200, models=("settings", "bot", "core_health", "dashboard", "admin_menu_badges"))
    return True


def aggregate_status() -> Literal["up", "down", "n/a"]:
    from core.model.settings import Settings

    statuses = [
        get_status("llm", key, config) for key, config in Settings.get_settings()["llm_endpoints"].items() if config.get("enabled", True)
    ]
    if any(item["status"] in {"down", "pending"} for item in statuses):
        return "down"
    return "up" if statuses else "n/a"
