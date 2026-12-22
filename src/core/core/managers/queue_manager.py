"""Queue Manager for RQ (Redis Queue) task management

This module manages job queues and task scheduling using RQ and Redis.

Architecture:
------------
1. Core Application (this module):
   - Manages RQ queues (collectors, bots, presenters, publishers, etc.)
   - Enqueues immediate tasks via enqueue_task()
   - Stores cron definitions in Redis (`rq:cron:def`)

2. Cron Scheduler (separate worker process):
   - Runs as `taranis-cron`
   - Polls Redis for cron definitions (`rq:cron:def`)
   - Tracks next run timestamps in `rq:cron:next`
   - Uses leader lock `rq:cron:leader` for single active scheduler

3. RQ Workers:
   - Pick up enqueued jobs from queues
   - Execute task functions (collectors, bots, etc.)
   - No self-rescheduling logic needed

Schedule Updates:
----------------
When a source/bot schedule is updated:
1. Changes are saved to the database
2. Core upserts/deletes the job definition in `rq:cron:def`
3. The scheduler process picks up changes on its next poll cycle
"""

import contextlib
import json
import math
import re
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from copy import copy
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, cast

from croniter import croniter
from flask import Flask
from models.admin import CronSpec
from models.queue_suspension import QueueState, watch_queue_state, write_queue_state
from models.scheduler import JobFilter, ScheduledJob, StoredTaskResult
from models.task import COLLECTION_STOPPED_MESSAGE, FAILURE_MESSAGES
from opentelemetry.propagate import inject
from pydantic import TypeAdapter
from redis import Redis
from redis.exceptions import AuthenticationError, AuthorizationError, RedisError, WatchError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from redis.maint_notifications import MaintNotificationsConfig
from rq import Queue
from rq.command import send_stop_execution_command
from rq.exceptions import InvalidJobOperation, NoSuchJobError
from rq.job import Dependency, Job, JobStatus
from rq.registry import ScheduledJobRegistry, StartedJobRegistry
from rq.utils import as_text, utcparse
from sqlalchemy import select

from core.config import Config
from core.log import logger
from core.model.settings import Settings
from core.model.taranis_connector import PULL_FUNC, PULL_TASK, TaranisConnector
from core.service.simple_web_collector import get_simple_web_collector_url
from core.service.task_events import batch_task_changes, notify_task_change


COLLECTOR_REGISTRY_WITNESS = "taranis:queue:collectors:registry-confirmed"
CRON_DEFS_KEY = "rq:cron:def"
CRON_EVENTS_KEY = "rq:cron:events"
CRON_NEXT_KEY = "rq:cron:next"
TOKEN_CLEANUP_JOB_ID = "cleanup_token_blacklist"
TOKEN_CLEANUP_CRON = "0 2 * * *"
TOKEN_CLEANUP_DISPLAY_NAME = "Maintenance: Cleanup Token Blacklist"
TASK_HISTORY_CLEANUP_JOB_ID = "cleanup_task_history"
TASK_HISTORY_CLEANUP_CRON = "0 3 * * *"
TASK_HISTORY_CLEANUP_DISPLAY_NAME = "Maintenance: Cleanup Task History"
RQ_JOB_ID_COMPONENT_RE = re.compile(r"^[A-Za-z0-9_-]+$")


queue_manager: "QueueManager"

# Task name to full module path mapping
TASK_MAP = {
    "check_endpoint": "worker.endpoint_health.check_endpoint",
    "collector_task": "worker.collectors.collector_tasks.collector_task",
    "collector_preview": "worker.collectors.collector_tasks.collector_preview",
    "bot_task": "worker.bots.bot_tasks.bot_task",
    "bot_pipeline_task": "worker.bots.bot_tasks.bot_pipeline_task",
    "presenter_task": "worker.presenters.presenter_tasks.presenter_task",
    "publisher_task": "worker.publishers.publisher_tasks.publisher_task",
    PULL_TASK: PULL_FUNC,
    "connector_task": "worker.connectors.connector_tasks.connector_task",
    "hrag_reconcile": "worker.hrag.reconcile_index",
    "hrag_index": "worker.hrag.index_item",
    "gather_word_list": "worker.misc.misc_tasks.gather_word_list",
    "cleanup_token_blacklist": "worker.misc.misc_tasks.cleanup_token_blacklist",
    "cleanup_task_history": "worker.misc.misc_tasks.cleanup_task_history",
    "fetch_single_news_item": "worker.collectors.collector_tasks.fetch_single_news_item",
}


def active_job_status(connection, job_id: str) -> JobStatus | None:
    return _parse_active_job_status(connection.hget(Job.key_for(job_id), "status"))


def _parse_active_job_status(raw: object) -> JobStatus | None:
    if isinstance(raw, (str, bytes)):
        status = JobStatus(as_text(raw))
        if status not in {JobStatus.FINISHED, JobStatus.FAILED, JobStatus.STOPPED, JobStatus.CANCELED}:
            return status
    return None


class OwnedJob(Job):
    def to_dict(self, include_meta: bool = True, include_result: bool = True) -> dict:
        values = super().to_dict(include_meta=include_meta, include_result=include_result)
        # Keep ownership cheap to read even when metadata contains a large checkpoint.
        values["taranis_user_id"] = self.meta.get("user_id") or ""
        return values


class QueueManager:
    def __init__(self, app: Flask):
        self._redis: Redis | None = None
        self._queues: dict[str, Queue] = {}
        self.error: str = ""
        self.redis_url = Config.REDIS_URL
        self.redis_password: str | None = None
        self.queue_names = ["misc", "bots", "collectors", "presenters", "publishers", "connectors", "embeddings", "hrag"]
        if (redis_password_value := Config.REDIS_PASSWORD) and (secret := redis_password_value.get_secret_value()):
            self.redis_password = secret

        self.init_app(app)

    def init_app(self, app: Flask):
        """Connect only when queues are enabled; an enabled queue must be reachable."""
        app.extensions["rq"] = self
        if not Config.QUEUE_ENABLED:
            self.error = "Queue is disabled"
            logger.info("Queue is disabled")
            return

        self._redis = Redis.from_url(
            self.redis_url,
            password=self.redis_password,
            decode_responses=False,
            maint_notifications_config=MaintNotificationsConfig(enabled=False),
        )

        max_attempts = 5
        for attempt in range(1, max_attempts + 1):
            try:
                self._redis.ping()
                break
            except (AuthenticationError, AuthorizationError):
                # These inherit ConnectionError but cannot recover through retries.
                raise
            except (RedisConnectionError, RedisTimeoutError) as exc:
                if attempt == max_attempts:
                    raise RuntimeError(f"Could not connect to Redis after {max_attempts} attempts.") from exc
                wait_seconds = attempt
                logger.warning("Redis connection attempt %s/%s failed; retrying in %s seconds.", attempt, max_attempts, wait_seconds)
                time.sleep(wait_seconds)

        # Create queue instances
        for queue_name in self.queue_names:
            self._queues[queue_name] = Queue(
                queue_name,
                connection=self._redis,
                default_timeout=Config.RQ_DEFAULT_JOB_TIMEOUT,
                job_class=OwnedJob,
            )

        logger.info("QueueManager initialized")

    def post_init(self):
        """Post-initialization tasks"""
        if self.error:
            return
        if not self.restore_runtime_state(purge_stale_runs=False):
            raise RuntimeError("Could not initialize queue runtime state")

    def restore_for_build(self, build: str, force: bool):
        if self._redis is None:
            return
        key = "taranis:core:queue-bootstrap"
        if force or self._redis.get(key) != build.encode() or not self._redis.exists(CRON_DEFS_KEY):
            from core.service.endpoint_health import STARTUP_RECHECKS

            # Remember requested checks even if a probe cannot reach Redis before WATCH.
            endpoint_ids = [key for key, config in Settings.get_settings()["llm_endpoints"].items() if config.get("enabled", True)]
            with self._redis.pipeline() as pipe:
                pipe.set(key, "")
                pipe.delete(STARTUP_RECHECKS)
                if endpoint_ids:
                    pipe.sadd(STARTUP_RECHECKS, *endpoint_ids)
                pipe.execute()
            self.post_init()
            if not self._redis.set(key, build, xx=True):
                raise RuntimeError("Redis restarted during queue restoration")
        else:
            from core.service.endpoint_health import schedule_all

            if not self._restore_collector_state():
                raise RuntimeError("Could not restore collector state")
            if not self.reschedule_all(purge_stale_runs=False):
                raise RuntimeError("Could not reconcile queue schedules")
            schedule_all(only_missing_or_failed=True)
            if self._redis.get(key) != build.encode():
                raise RuntimeError("Redis restarted during queue reconciliation")

    def _restore_collector_state(self) -> bool:
        from core.managers.db_manager import db

        assert self._redis is not None
        # Initialize the witness before the first admission and serialize with Stop and Resume.
        entry = Settings.get_settings_entry(for_update=True)
        if entry is None:
            return False
        if "collector_state" not in entry.settings:
            state = QueueState(stopped=False, resumed_at=0)
            self._redis.set(COLLECTOR_REGISTRY_WITNESS, "1")
            entry.settings = {**entry.settings, "collector_state": state.model_dump()}
            db.session.commit()
        if not self.set_queue_state("collectors", Settings.get_collector_state(for_update=True)):
            db.session.rollback()
            return False
        db.session.commit()
        return True

    def restore_runtime_state(self, purge_stale_runs: bool = True) -> bool:
        """Rebuild disposable Redis state from the database without clearing queued work."""
        if not Config.QUEUE_ENABLED or self._redis is None:
            return False
        try:
            if not self._restore_collector_state():
                return False
            self.error = ""
            if not self.reschedule_all(purge_stale_runs=purge_stale_runs):
                return False
            self.update_empty_word_lists()
            from core.service.endpoint_health import schedule_all

            schedule_all()
            return True
        except Exception:
            logger.exception("Failed to restore queue runtime state")
            return False

    @batch_task_changes()
    def reschedule_all(self, purge_stale_runs: bool = True) -> bool:
        """Reconcile Redis cron definitions with the currently enabled sources and bots."""
        if self.error or self._redis is None:
            return False

        from core.managers.db_manager import db

        try:
            with self._redis.pipeline() as pipe:
                for attempt in range(3):
                    pipe.watch(CRON_DEFS_KEY, CRON_EVENTS_KEY)
                    saved_specs = TypeAdapter(dict[str, bytes]).validate_python(pipe.hgetall(CRON_DEFS_KEY))
                    managed_specs = self._get_managed_cron_specs()
                    removed_ids = sorted(saved_specs.keys() - managed_specs.keys())
                    pipe.multi()
                    for job_id, spec in managed_specs.items():
                        self._write_cron_job(pipe, spec, saved_specs.get(job_id))
                    for job_id in removed_ids:
                        self._delete_cron_job(pipe, job_id)
                    try:
                        pipe.execute()
                        break
                    except WatchError:
                        if attempt == 2:
                            raise
                        # End the read transaction so the retry reloads models and cached settings.
                        db.session.rollback()
            notify_task_change()
            purged_jobs = 0
            purged_tasks = 0
            if removed_ids and purge_stale_runs:
                purged_jobs, purged_tasks = self.purge_job_artifacts(prefixes=[f"cron_{job_id}_" for job_id in removed_ids])

            logger.info(
                "Reconciled cron definitions, removed %s stale registrations, purged %s stale Redis jobs and %s task rows.",
                len(removed_ids),
                purged_jobs,
                purged_tasks,
            )
            return True
        except Exception:
            logger.exception("Failed to check sources and bots")
            return False

    def _get_managed_cron_specs(self) -> dict[str, CronSpec]:
        from core.model.bot import Bot
        from core.model.osint_source import OSINTSource

        specs: dict[str, CronSpec] = {}

        for source in OSINTSource.get_all_for_collector():
            if not getattr(source, "enabled", True):
                continue
            if not source.get_schedule_with_default():
                continue
            spec = source.get_cron_spec()
            specs[spec.job_id] = spec

        for bot in Bot.get_all_for_collector():
            if not getattr(bot, "enabled", True):
                continue
            if not bot.get_schedule():
                continue
            spec = bot.get_cron_spec()
            specs[spec.job_id] = spec

        state = TaranisConnector.current(refresh=True)
        if state and state.mode == "subscriber":
            spec = state.get_cron_spec()
            specs[spec.job_id] = spec
        specs |= self._get_housekeeping_cron_specs()
        return specs

    @staticmethod
    def _get_housekeeping_cron_specs() -> dict[str, CronSpec]:
        specs = (
            CronSpec(
                meta={
                    **QueueManager._build_task_meta(
                        TOKEN_CLEANUP_JOB_ID,
                        user_id=None,
                        worker_id=TOKEN_CLEANUP_JOB_ID,
                        worker_type=TOKEN_CLEANUP_JOB_ID,
                    ),
                    "name": TOKEN_CLEANUP_DISPLAY_NAME,
                },
                job_id=TOKEN_CLEANUP_JOB_ID,
                cron=TOKEN_CLEANUP_CRON,
                func_path="cleanup_token_blacklist",
                queue_name="misc",
            ),
            CronSpec(
                meta={
                    **QueueManager._build_task_meta(
                        TASK_HISTORY_CLEANUP_JOB_ID,
                        user_id=None,
                        worker_id=TASK_HISTORY_CLEANUP_JOB_ID,
                        worker_type=TASK_HISTORY_CLEANUP_JOB_ID,
                    ),
                    "name": TASK_HISTORY_CLEANUP_DISPLAY_NAME,
                },
                job_id=TASK_HISTORY_CLEANUP_JOB_ID,
                cron=TASK_HISTORY_CLEANUP_CRON,
                func_path="cleanup_task_history",
                queue_name="misc",
            ),
        )
        if hrag_spec := QueueManager._get_hrag_cron_spec():
            specs += (hrag_spec,)
        return {spec.job_id: spec for spec in specs}

    @staticmethod
    def _get_hrag_cron_spec(minutes: int | None = None) -> CronSpec | None:
        if not Config.HRAG_ENABLED:
            return None

        if minutes is None:
            minutes = Settings.get_settings()["hrag_index_interval_minutes"]
        if not minutes:
            return None
        return CronSpec(
            job_id="hrag_reconcile",
            interval=minutes * 60,
            func_path="hrag_reconcile",
            queue_name="misc",
            job_options={"job_timeout": 720},
            meta={"name": "Reconcile HRAG index"},
        )

    def schedule_hrag_indexing(self) -> bool:
        from core.managers.db_manager import db

        if not Config.QUEUE_ENABLED or self.error or self._redis is None:
            return False
        # Redis cannot check a SQL revision. Serialize publication with saves and read the committed interval under their lock.
        entry = Settings.get_settings_entry(for_update=True)
        if entry is None:
            return False
        spec = self._get_hrag_cron_spec(entry.settings["hrag_index_interval_minutes"])
        applied = self.register_cron_job(spec) if spec else self.unregister_cron_job("hrag_reconcile")
        db.session.commit()
        return applied

    def purge_job_artifacts(
        self,
        *,
        exact_ids: set[str] | None = None,
        prefixes: list[str] | None = None,
        commit: bool = True,
    ) -> tuple[int, int]:
        """Require named selectors because treating an exact ID as a prefix can delete unrelated jobs."""
        exact_ids = exact_ids or set()
        prefixes = prefixes or []
        if not exact_ids and not prefixes:
            return 0, 0

        removed_jobs, job_owners = self._purge_rq_jobs(exact_ids=exact_ids, prefixes=prefixes)
        removed_tasks, task_owners = self._purge_task_rows(
            exact_ids=exact_ids,
            prefixes=prefixes,
        )
        if removed_tasks and commit:
            from core.managers.db_manager import db

            db.session.commit()
        if removed_jobs or removed_tasks:
            notify_task_change(list(job_owners | task_owners))
        return removed_jobs, removed_tasks

    def _purge_rq_jobs(self, exact_ids: set[str], prefixes: list[str]) -> tuple[int, set[str]]:
        if self.error or not self._redis:
            return 0, set()

        import rq.registry as rq_registry

        def matches(job_id: str) -> bool:
            return job_id in exact_ids or any(job_id.startswith(prefix) for prefix in prefixes)

        removed_ids: set[str] = set()
        owners: set[str] = set()

        for queue in self._queues.values():
            queued_ids: list[str] = []
            with contextlib.suppress(Exception):
                if hasattr(queue, "get_job_ids"):
                    queued_ids = list(queue.get_job_ids())
                else:
                    job_ids_attr: object | None = getattr(queue, "job_ids", None)
                    if callable(job_ids_attr):
                        job_ids_value = job_ids_attr()
                        if isinstance(job_ids_value, Iterable):
                            queued_ids = list(job_ids_value)
                    elif isinstance(job_ids_attr, Iterable):
                        queued_ids = list(job_ids_attr)

            for job_id in queued_ids:
                if not matches(job_id) or job_id in removed_ids:
                    continue
                with contextlib.suppress(Exception):
                    job = Job.fetch(job_id, connection=self._redis)
                    job.cancel()
                    job.delete()
                    removed_ids.add(job_id)
                    if user_id := job.meta.get("user_id"):
                        owners.add(user_id)

            registry_classes = [rq_registry.FailedJobRegistry, rq_registry.ScheduledJobRegistry]
            deferred_registry = getattr(rq_registry, "DeferredJobRegistry", None)
            if deferred_registry is not None:
                registry_classes.append(deferred_registry)

            for registry_cls in registry_classes:
                with contextlib.suppress(Exception):
                    registry = registry_cls(queue=queue)
                    for job_id in list(registry.get_job_ids()):
                        if not matches(job_id) or job_id in removed_ids:
                            continue
                        with contextlib.suppress(NoSuchJobError):
                            job = Job.fetch(job_id, connection=self._redis)
                            if user_id := job.meta.get("user_id"):
                                owners.add(user_id)
                        try:
                            registry.remove(job_id, delete_job=True)
                        except TypeError:
                            registry.remove(job_id)
                            with contextlib.suppress(Exception):
                                Job.fetch(job_id, connection=self._redis).delete()
                        removed_ids.add(job_id)

        return len(removed_ids), owners

    def _purge_task_rows(self, exact_ids: set[str], prefixes: list[str]) -> tuple[int, set[str]]:
        from sqlalchemy import or_

        from core.managers.db_manager import db
        from core.model.task import Task as TaskModel

        conditions = [TaskModel.job_id.startswith(prefix, autoescape=True) for prefix in prefixes]
        if exact_ids:
            conditions.append(TaskModel.job_id.in_(exact_ids))
        if not conditions:
            return 0, set()

        tasks = list(db.session.execute(db.select(TaskModel).where(or_(*conditions))).scalars())
        if not tasks:
            return 0, set()

        owners = {task.user_id for task in tasks if task.user_id}
        for task in tasks:
            db.session.delete(task)
        db.session.flush()
        return len(tasks), owners

    def clear_queues(self):
        """Clear pending jobs for an explicit administrator reset."""
        if self.error:
            return
        try:
            for queue in self._queues.values():
                queue.empty()
            logger.info("All queues cleared")
        except Exception as e:
            logger.error(f"Failed to clear queues: {e}")

    @property
    def redis(self) -> Redis | None:
        return self._redis

    def get_queue(self, queue_name: str) -> Queue | None:
        """Get a queue by name"""
        return self._queues.get(queue_name)

    @staticmethod
    def _is_user_triggered(meta: dict[str, Any] | None) -> bool:
        return bool(meta and meta.get("user_id"))

    @staticmethod
    def _prioritize_dependencies(depends_on: Any) -> Dependency:
        if isinstance(depends_on, Dependency):
            prioritized = copy(depends_on)
            prioritized.enqueue_at_front = True
            return prioritized
        return Dependency(depends_on, enqueue_at_front=True)

    @classmethod
    def _prepare_user_priority(cls, meta: dict[str, Any] | None, kwargs: dict[str, Any]) -> bool:
        user_triggered = cls._is_user_triggered(meta)
        if user_triggered and (depends_on := kwargs.get("depends_on")) is not None:
            kwargs["depends_on"] = cls._prioritize_dependencies(depends_on)
        return user_triggered

    @staticmethod
    def _build_task_meta(
        task: str,
        user_id: str | None,
        worker_id: str,
        worker_type: str,
    ) -> dict[str, str | None]:
        return {
            "task": task,
            "user_id": user_id,
            "worker_id": worker_id,
            "worker_type": worker_type,
        }

    @batch_task_changes()
    def update_empty_word_lists(self):
        """Restore missing downloads while preserving queued work and its owner."""
        from core.model.word_list import WordList

        if self.error or self._redis is None:
            return

        for word_list in WordList.get_all_empty() or []:
            self._enqueue_word_list(word_list.id)

    def _enqueue_word_list(self, word_list_id: str, user_id: str | None = None):
        if self.error or self._redis is None:
            raise RuntimeError("The word-list queue is unavailable")

        job_id = f"gather_word_list_{word_list_id}"
        job_key = Job.key_for(job_id)
        queue_key = self._queues["misc"].key
        already_claimed = False

        def enqueue(pipe):
            nonlocal already_claimed
            status = active_job_status(pipe, job_id)
            already_claimed = status == JobStatus.STARTED or (status == JobStatus.QUEUED and pipe.lpos(queue_key, job_id) is None)
            if status is not None:
                if user_id and status == JobStatus.QUEUED and not already_claimed:
                    try:
                        job = OwnedJob.fetch(job_id, connection=pipe)
                    except NoSuchJobError:
                        return  # Redis will retry if the watched job disappeared.
                    if not job.meta.get("user_id"):
                        job.meta["user_id"] = user_id
                        pipe.multi()
                        job.save_meta()
                        pipe.hset(job_key, "taranis_user_id", user_id)
                return

            # EXEC can save a queued hash even when the list push fails with WRONGTYPE.
            pipe.watch(queue_key)
            pipe.llen(queue_key)
            pipe.multi()
            if not self.enqueue_task(
                "misc",
                "gather_word_list",
                word_list_id,
                job_id=job_id,
                pipeline=pipe,
                meta=self._build_task_meta("gather_word_list", user_id=user_id, worker_id=word_list_id, worker_type="gather_word_list"),
            ):
                raise RuntimeError("Could not enqueue word-list download")

        if self._redis.transaction(enqueue, job_key):
            notify_task_change([user_id] if user_id else None)
        return already_claimed

    @batch_task_changes()
    def gather_all_word_lists(self, user_id: str | None = None):
        """Gather all word lists"""
        from core.model.word_list import WordList

        if self.error:
            return {"error": self.error}, 503 if not Config.QUEUE_ENABLED else 500

        word_lists = WordList.get_all_for_gathering() or []
        accepted = 0
        skipped = 0
        for word_list in word_lists:
            result, status = self.gather_word_list(word_list.id, user_id=user_id)
            if status == 200:
                accepted += 1
            elif status == 409:
                skipped += 1
            else:
                not_attempted = len(word_lists) - accepted - skipped - 1
                return {
                    "error": f"{result['error']}. Accepted {accepted} word lists, skipped {skipped}. {not_attempted} were not attempted.",
                    "accepted": accepted,
                    "skipped": skipped,
                    "not_attempted": not_attempted,
                }, status
        return {
            "message": f"Accepted {accepted} word lists for download. Skipped {skipped} already in progress.",
            "accepted": accepted,
            "skipped": skipped,
        }, 200

    def get_queued_tasks(self):
        """Get queued tasks from all queues"""
        if self.error:
            return {"error": self.error}, 503 if not Config.QUEUE_ENABLED else 500

        try:
            tasks = [{"name": queue_name, "messages": len(queue)} for queue_name, queue in self._queues.items()]
            logger.debug(f"Queued tasks: {tasks}")
            return tasks, 200
        except Exception as e:
            logger.error(f"Failed to get queued tasks: {e}")
            return {"error": self.error or "Could not reach Redis"}, 503 if not Config.QUEUE_ENABLED else 500

    def ping_workers(self):
        """Check worker status"""
        if self.error:
            logger.error("QueueManager not initialized")
            return {"error": self.error}, 503 if not Config.QUEUE_ENABLED else 500

        try:
            from rq.worker import Worker

            workers = Worker.all(connection=self._redis)
            self.error = ""
            return [
                {
                    "name": worker.name,
                    "status": "ok" if worker.state in ("busy", "idle") else worker.state,
                }
                for worker in workers
            ]
        except Exception as e:
            logger.error(f"Failed to ping workers: {e}")
            return {"error": "Could not reach Redis"}, 503 if not Config.QUEUE_ENABLED else 500

    def enqueue_task(self, queue_name: str, task_name: str, *args, **kwargs):
        return self._enqueue(None, queue_name, task_name, *args, **kwargs)

    def _enqueue(
        self,
        scheduled_time: datetime | None,
        queue_name: str,
        task_name: str,
        /,
        *args,
        job_id: str | None = None,
        meta: dict[str, Any] | None = None,
        **kwargs,
    ):
        """Enqueue an immediate or delayed task."""
        if self.error:
            return False

        try:
            queue = self.get_queue(queue_name)
            if not queue:
                logger.error(f"Queue {queue_name} not found")
                return False

            task_func = TASK_MAP.get(task_name)
            if not task_func:
                logger.error(f"Unknown task: {task_name}")
                return False

            kwargs["meta"] = dict(meta or {})
            inject(kwargs["meta"])

            user_triggered = self._prepare_user_priority(meta, kwargs)
            enqueue = queue.enqueue if scheduled_time is None else partial(queue.enqueue_at, scheduled_time)
            if queue_name == "collectors":
                with queue.connection.pipeline() as pipe:
                    if not self._begin_collector_enqueue(pipe, kwargs["meta"]):
                        return False
                    job = enqueue(task_func, *args, job_id=job_id, at_front=user_triggered, pipeline=pipe, **kwargs)
                    pipe.execute()
            else:
                job = enqueue(task_func, *args, job_id=job_id, at_front=user_triggered, **kwargs)
            if kwargs.get("pipeline") is None:
                user_id = (meta or {}).get("user_id")
                notify_task_change([user_id] if user_id else None)
            return job
        except WatchError:
            return False
        except Exception as e:
            logger.error(f"Failed to enqueue task {task_name}: {e}")
            return False

    @staticmethod
    def _begin_collector_enqueue(pipe, meta: dict) -> bool:
        state = watch_queue_state(pipe, "collectors")
        pipe.multi()
        if state is None:
            # Only Core may restore the queue from its durable setting.
            entry = Settings.get_settings_entry(for_update=True)
            if entry is None or "collector_state" not in entry.settings:
                return False
            state = QueueState.model_validate(entry.settings["collector_state"])
            write_queue_state(pipe, "collectors", state)
        if state.stopped or meta.setdefault("collector_resumed_at", state.resumed_at) != state.resumed_at:
            pipe.execute()
            return False
        return True

    def enqueue_at(
        self,
        queue_name: str,
        task_name: str,
        scheduled_time: datetime,
        *args,
        job_id: str | None = None,
        meta: dict[str, Any] | None = None,
        **kwargs,
    ):
        return self._enqueue(scheduled_time, queue_name, task_name, *args, job_id=job_id, meta=meta, **kwargs)

    def cancel_job(self, job_id: str) -> bool:
        """Cancel a scheduled or queued job (including cron jobs)

        This method handles both:
        1. Cancelling any currently queued/running job instance
        2. Removing the cron job definition so it won't reschedule

        Args:
            job_id: The job ID to cancel

        Returns:
            True if at least one (job or cron entry) was cancelled, False if neither existed
        """
        if self.error or not self._redis:
            return False

        cancelled = False

        # Try to fetch and cancel any existing job instance
        try:
            job = Job.fetch(job_id, connection=self._redis)
            job.cancel()
            job.delete()
            user_id = job.meta.get("user_id")
            notify_task_change([user_id] if user_id else None)
            logger.info(f"Cancelled and deleted job instance {job_id}")
            cancelled = True
        except Exception as e:
            logger.debug(f"No job instance found for {job_id}: {e}")

        try:
            cron_registered = False
            if hasattr(self._redis, "hexists"):
                cron_registered = bool(self._redis.hexists(CRON_DEFS_KEY, job_id))
            elif hasattr(self._redis, "hget"):
                cron_registered = self._redis.hget(CRON_DEFS_KEY, job_id) is not None

            if not cron_registered and hasattr(self._redis, "zscore"):
                cron_registered = self._redis.zscore(CRON_NEXT_KEY, job_id) is not None

            if cron_registered and self.unregister_cron_job(job_id):
                logger.info(f"Removed cron job registration {job_id}")
                cancelled = True
            else:
                logger.debug(f"No cron registration found for {job_id}")
        except Exception as e:
            logger.debug(f"Failed to remove cron registration for {job_id}: {e}")

        if not cancelled:
            logger.warning(f"Job {job_id} not found (neither job instance nor cron registration)")

        return cancelled

    def get_queue_status(self) -> tuple[dict, int]:
        """Get queue status"""
        if not Config.QUEUE_ENABLED:
            return {"status": "Disabled", "url": ""}, 200
        if self.error:
            return {"error": "Could not reach Redis", "url": ""}, 500
        return {"status": "🚀 Up and running 🏃", "url": self.redis_url}, 200

    def queue_action_error(self) -> tuple[dict[str, str], int] | None:
        """Reject unavailable queue actions before validation or side effects."""
        if not Config.QUEUE_ENABLED:
            return {"error": "Queue is disabled"}, 503
        if self.error:
            return {"error": self.error}, 500
        return None

    def set_queue_state(self, queue_name: str, state: QueueState | None) -> bool:
        if self._redis is None:
            return False
        try:
            write_queue_state(self._redis, queue_name, state)
            return True
        except RedisError:
            logger.exception("Could not update suspension for queue %s", queue_name)
            return False

    def interrupt_collector_jobs(self) -> int | None:
        """Request interruption of active collector executions."""
        queue = self.get_queue("collectors")
        if queue is None:
            return None
        try:
            for job_id, execution_id in queue.started_job_registry.get_job_and_execution_ids(cleanup=False):
                with contextlib.suppress(InvalidJobOperation):
                    send_stop_execution_command(queue.connection, job_id, execution_id)
        except Exception:
            logger.exception("Could not interrupt collector jobs")
            return None
        return self.active_collector_count()

    def active_collector_count(self, confirm_workers: bool = False) -> int | None:
        """Count active executions only when Redis confirms the collector stop."""
        queue = self.get_queue("collectors")
        if queue is None:
            return None
        try:
            with queue.connection.pipeline() as pipe:
                state = watch_queue_state(pipe, queue.name, COLLECTOR_REGISTRY_WITNESS, queue.started_job_registry.key)
                if state is None or not state.stopped:
                    return None
                witnessed = pipe.exists(COLLECTOR_REGISTRY_WITNESS)
                if not witnessed and not confirm_workers:
                    return None
                if confirm_workers and pipe.zcard(queue.started_job_registry.key):
                    return None
                pipe.multi()
                pipe.zcard(queue.started_job_registry.key)
                if confirm_workers:
                    pipe.set(COLLECTOR_REGISTRY_WITNESS, "1")
                return pipe.execute()[0]
        except (RedisError, ValueError):
            logger.exception("Could not verify active collector executions")
            return None

    def _collector_enqueue_error(self):
        if error := self.queue_action_error():
            return error
        if Settings.get_collector_state().stopped:
            return {"error": COLLECTION_STOPPED_MESSAGE}, 409
        return {"error": "Collector queue unavailable. Retry collection."}, 503

    @batch_task_changes()
    def collect_osint_sources(self, source_id: str | None = None, user_id: str | None = None):
        """Collect one source, or all enabled sources when no ID is supplied."""
        from core.model.osint_source import CONNECTOR_MANAGED_MESSAGE, OSINTSource
        from core.service.worker_parameters import effective_parameters

        state = Settings.get_collector_state()
        if state.stopped:
            return {"error": COLLECTION_STOPPED_MESSAGE}, 409
        if error := self.queue_action_error():
            return error
        if source_id is None:
            sources = OSINTSource.get_all_for_collector()
        elif source := OSINTSource.get(source_id):
            if source.connector_managed:
                return {"error": CONNECTOR_MANAGED_MESSAGE}, 409
            sources = [source]
        else:
            return {"error": "OSINT source not found"}, 404
        for source in sources:
            try:
                effective_parameters(source.type, source.parameters)
            except ValueError:
                logger.exception("Invalid OSINT source configuration for %s", source.id)
                return {"error": "Invalid OSINT source configuration"}, 400
        for queued, source in enumerate(sources):
            if not self.enqueue_task(
                "collectors",
                "collector_task",
                source.id,
                True,
                job_id=state.job_id(source.task_id),
                meta={"collector_resumed_at": state.resumed_at}
                | self._build_task_meta(
                    "collector_task",
                    user_id=user_id,
                    worker_id=source.id,
                    worker_type=source.type.value,
                ),
            ):
                response, status = self._collector_enqueue_error()
                if queued:
                    response["error"] += f" Queued {queued} of {len(sources)} sources."
                return response, status
            logger.info(f"Collect for source {source.id} scheduled")
        if source_id is not None:
            return {"message": "Refresh for source scheduled"}, 200
        return {"message": f"Refresh for {len(sources)} sources scheduled"}, 200

    def clear_source_preview_jobs(self, source, bases, owners):
        state = Settings.get_collector_state()
        queue = self.get_queue("collectors")
        if queue:
            try:
                for base in bases:
                    if not RQ_JOB_ID_COMPONENT_RE.fullmatch(base):
                        continue
                    job_id = state.job_id(base)
                    with queue.connection.pipeline() as pipe:
                        # Only withdraw an entry still waiting in this queue. A worker owns it as soon as it dequeues it.
                        pipe.watch(Job.key_for(job_id), queue.key)
                        job = queue.fetch_job(job_id)
                        if not job or not job.args or job.args[0] not in (source.id, source.key):
                            continue
                        if job.get_status(refresh=False) != JobStatus.QUEUED or pipe.lpos(queue.key, job_id) is None:
                            continue
                        pipe.multi()
                        try:
                            job.delete(pipeline=pipe)
                            pipe.execute()
                        except (InvalidJobOperation, WatchError):
                            continue
                        if owner := job.meta.get("user_id"):
                            owners.add(owner)
            except RedisError:
                logger.warning("Could not clear queued source preview")
        notify_task_change(list(owners))

    def preview_osint_source(self, source_id: str, user_id: str | None = None, retrigger: bool = False):
        """Read a saved or pending preview, or explicitly request a fresh run."""
        from core.model.osint_source import CONNECTOR_MANAGED_MESSAGE, OSINTSource

        state = Settings.get_collector_state()
        blocked = self.queue_action_error()
        if state.stopped:
            message = COLLECTION_STOPPED_MESSAGE if retrigger else "No saved preview. Collection is stopped."
            blocked = {"error": message}, 409
        if retrigger and blocked:
            return blocked
        if not (source := OSINTSource.get(source_id)):
            return {"error": "OSINT source not found"}, 404
        if source.connector_managed:
            return {"error": CONNECTOR_MANAGED_MESSAGE}, 409

        bases = source.preview_bases
        if not blocked:
            response = self._queue_source_preview(source, bases, state, user_id, retrigger)
            if response is not None:
                return response
        # Redis may be offline or may have closed admission since the request started.
        if not retrigger and (saved := next(source.saved_previews(bases), None)):
            return saved.to_dict(), 200
        return blocked or self._collector_enqueue_error()

    def _queue_source_preview(self, source, bases: list[str], state: QueueState, user_id: str | None, retrigger: bool):
        from core.managers.db_manager import db
        from core.service.worker_parameters import effective_parameters

        queue = self.get_queue("collectors")
        if queue is None:
            return None
        task_id = state.job_id(bases[0])
        meta: dict[str, Any] = self._build_task_meta("collector_preview", user_id=user_id, worker_id=source.id, worker_type=source.type.value)
        meta["collector_resumed_at"] = state.resumed_at
        inject(meta)
        # A concurrent request or Stop can win WATCH. Reread both keys before reporting the outcome.
        for _ in range(2):
            try:
                with queue.connection.pipeline() as pipe:
                    job_key = Job.key_for(task_id)
                    pipe.watch(job_key)
                    raw_status, enqueued_at = pipe.hmget(job_key, "status", "enqueued_at")
                    pending_status = _parse_active_job_status(raw_status)
                    if not retrigger and (saved := next(source.saved_previews(bases), None)):
                        # The worker publishes the result before RQ marks the job finished.
                        current_run_saved = (
                            saved.job_id == task_id
                            and enqueued_at
                            and saved.last_run
                            and saved.last_run.replace(tzinfo=UTC) >= utcparse(as_text(enqueued_at))
                        )
                        if pending_status is None or current_run_saved:
                            return saved.to_dict(), 200
                    if pending_status is None:
                        try:
                            effective_parameters(source.type, source.parameters)
                        except ValueError:
                            logger.exception("Invalid OSINT source configuration for %s", source.id)
                            return {"error": "Invalid OSINT source configuration"}, 400
                    if not self._begin_collector_enqueue(pipe, meta):
                        break
                    if pending_status is not None:
                        pipe.execute()
                        return {"id": task_id, "status": pending_status.name, "worker_id": source.id}, 202
                    queue.enqueue(
                        TASK_MAP["collector_preview"],
                        source.id,
                        job_id=task_id,
                        meta=meta,
                        at_front=self._is_user_triggered(meta),
                        pipeline=pipe,
                    )
                    pipe.execute()
                db.session.commit()
                notify_task_change([user_id] if user_id else None)
                return {"message": "Preview for source scheduled", "id": task_id, "status": "STARTED", "worker_id": source.id}, 201
            except WatchError:
                db.session.rollback()
            except (RedisError, ValueError):
                logger.exception("Could not enqueue source preview")
                break
        db.session.rollback()
        return None

    def fetch_single_news_item(self, parameters: dict[str, Any], user_id: str):
        from core.managers.db_manager import db
        from core.model.osint_source import OSINTSource

        state = Settings.get_collector_state()
        if state.stopped:
            return {"error": COLLECTION_STOPPED_MESSAGE}, 409
        fetch_id = uuid.uuid4()
        job = self.enqueue_task(
            "collectors",
            "fetch_single_news_item",
            {**parameters, "id": OSINTSource.get_manual().id},
            job_id=f"url_import_{fetch_id}",
            meta={"collector_resumed_at": state.resumed_at}
            | self._build_task_meta(
                "collector_task", user_id=user_id, worker_id=get_simple_web_collector_url(parameters), worker_type="simple_web_collector"
            ),
        )
        if not job:
            return self._collector_enqueue_error()
        db.session.commit()
        return {"id": str(fetch_id)}, 202

    def get_url_import(self, fetch_id: uuid.UUID, user_id: str) -> tuple[dict, int]:
        from core.model.task import Task

        job_id = f"url_import_{fetch_id}"
        missing = {"error": "URL import not found."}, 404
        failed = {"error": "Failed to fetch news items. Check the URL and collection settings."}, 400
        # Task history survives the expiry of a completed RQ job.
        if saved := Task.get_by_job_id(job_id):
            if saved.user_id != user_id:
                return missing
            if saved.status == "NOT_MODIFIED":
                return {"message": "No changes detected."}, 200
            if saved.status not in {"SUCCESS", "WARNING"}:
                return failed
            result = saved.stored_result().get("data")
        else:
            queue = self.get_queue("collectors")
            if queue is None:
                return {"error": "Collector queue unavailable."}, 503
            try:
                job = queue.fetch_job(job_id)
                if job is None or job.meta.get("user_id") != user_id:
                    return missing
                status = job.get_status(refresh=False)
                if status in {JobStatus.STOPPED, JobStatus.CANCELED}:
                    return {"error": "The collection request was interrupted."}, 409
                if status == JobStatus.FAILED:
                    return failed
                if status != JobStatus.FINISHED:
                    return {"id": str(fetch_id)}, 202
                result = job.return_value()
                if isinstance(result, tuple):
                    # The worker skipped this import before collection began.
                    return {**result[0], "skipped": True}, result[1]
            except RedisError:
                logger.exception("Could not read URL import %s", fetch_id)
                return {"error": "Collector queue unavailable."}, 503
        if isinstance(result, dict):
            return result, 200
        return {"error": "The worker did not return a saved import result."}, 502

    def push_to_connector(self, connector_id: str, story_ids: list, user_id: str | None = None):
        """Push stories to connector"""
        from core.model.connector import Connector
        from core.service.worker_parameters import effective_parameters

        if not (connector := Connector.get(connector_id)) or connector.is_taranis:
            return {"error": "Connector not found"}, 404
        try:
            effective_parameters(connector.type, connector.parameters)
        except ValueError:
            logger.exception("Invalid connector configuration for %s", connector_id)
            return {"error": "Invalid connector configuration"}, 400

        if self.enqueue_task(
            "connectors",
            "connector_task",
            connector_id,
            story_ids,
            meta=self._build_task_meta(
                "connector_task",
                user_id=user_id,
                worker_id=connector_id,
                worker_type=self._resolve_worker_type(
                    Connector.get,
                    connector_id,
                    fallback="connector_task",
                ),
            ),
        ):
            logger.info(f"Connector with id: {connector_id} scheduled")
            return {"message": "Connector scheduled"}, 200
        return {"error": self.error or "Could not reach Redis"}, 503 if not Config.QUEUE_ENABLED else 500

    def pull_from_connector(self, connector_id: str, user_id: str | None = None):
        """Pull from connector"""
        from core.model.connector import Connector
        from core.service.worker_parameters import effective_parameters

        if not (connector := Connector.get(connector_id)) or connector.is_taranis:
            return {"error": "Connector not found"}, 404
        try:
            effective_parameters(connector.type, connector.parameters)
        except ValueError:
            logger.exception("Invalid connector configuration for %s", connector_id)
            return {"error": "Invalid connector configuration"}, 400

        if self.enqueue_task(
            "connectors",
            "connector_task",
            connector_id,
            None,
            meta=self._build_task_meta(
                "connector_task",
                user_id=user_id,
                worker_id=connector_id,
                worker_type=self._resolve_worker_type(
                    Connector.get,
                    connector_id,
                    fallback="connector_task",
                ),
            ),
        ):
            logger.info(f"Connector with id: {connector_id} scheduled")
            return {"message": "Connector scheduled"}, 200
        return {"error": self.error or "Could not reach Redis"}, 503 if not Config.QUEUE_ENABLED else 500

    def gather_word_list(self, word_list_id: str, user_id: str | None = None):
        """Gather word list"""
        try:
            if self._enqueue_word_list(word_list_id, user_id=user_id):
                return {"error": "The previous download is no longer waiting. Check its status and retry after it finishes."}, 409
        except (RedisError, RuntimeError):
            logger.exception("Could not gather word list %s", word_list_id)
            return {"error": self.error or "Could not reach Redis"}, 503 if not Config.QUEUE_ENABLED else 500
        return {"message": "Gathering for WordList scheduled"}, 200

    def execute_bot_task(
        self,
        bot_id: str,
        filter: dict | None = None,
        user_id: str | None = None,
        trigger_dependents: bool = True,
    ):
        from core.model.bot import Bot
        from core.service.worker_parameters import effective_parameters

        if error := self.queue_action_error():
            return error

        if not isinstance(bot_id, str) or not RQ_JOB_ID_COMPONENT_RE.fullmatch(bot_id):
            return {"error": "Invalid bot_id"}, 400
        if not (bot := Bot.get(bot_id)):
            return {"error": "Bot not found"}, 404
        if not bot.is_llm_endpoint_available():
            return {"error": "LLM endpoint is disabled or lacks a compatible API format"}, 400
        try:
            effective_parameters(bot.type, bot.parameters)
        except ValueError:
            logger.exception("Invalid bot configuration for %s", bot_id)
            return {"error": "Invalid bot configuration"}, 400

        bot_args: dict[str, str | dict | bool] = {"bot_id": bot_id, "trigger_dependents": trigger_dependents}
        if filter:
            bot_args["filter"] = filter

        if self.enqueue_task(
            "bots",
            "bot_task",
            job_id=self._build_unique_job_id(f"bot_{bot_id}", "manual"),
            job_timeout=bot.job_timeout,
            meta=self._build_task_meta(
                f"bot_{bot_id}",
                user_id=user_id,
                worker_id=bot_id,
                worker_type=self._resolve_worker_type(
                    Bot.get,
                    bot_id,
                    fallback="BOT_TASK",
                    transform=lambda value: value.upper(),
                ),
            )
            | {"name": self._bot_job_name(bot.name, filter)},
            **bot_args,
        ):
            logger.info(f"Executing Bot {bot_id} scheduled")
            return {"message": "Executing Bot scheduled"}, 200
        return {"error": self.error or "Could not reach Redis"}, 503 if not Config.QUEUE_ENABLED else 500

    def regenerate_image_descriptions(self, story_id: str, user_id: str):
        from core.model.bot import Bot

        if error := self.queue_action_error():
            return error
        if not (bot := Bot.filter_by_type("image2text_bot")):
            return {"error": "Image2Text bot not found"}, 404
        if not bot.enabled:
            return {"error": "Image2Text bot is disabled"}, 400
        return self.execute_bot_task(
            bot.id, filter={"story_id": story_id, "missing_image_description": False}, user_id=user_id, trigger_dependents=False
        )

    def execute_tagging_tasks(self, filter: dict, user_id: str):
        from core.model.bot import Bot

        if error := self.queue_action_error():
            return error

        bots = []
        for bot_type in ("wordlist_bot", "ioc_bot", "nlp_bot"):
            if not (bot := Bot.filter_by_type(bot_type)):
                return {"error": "Generate Tags requires configured Wordlist, IOC, and NER bots"}, 400
            if not bot.enabled:
                return {"error": "Generate Tags requires enabled Wordlist, IOC, and NER bots"}, 400
            if not bot.is_llm_endpoint_available():
                return {"error": "LLM endpoint is disabled or lacks a compatible API format"}, 400
            bots.append(bot)

        try:
            # Share one pipeline context so tagging writes cannot race each other's story revisions.
            queued = self._enqueue_bot_graph(bots, filter=filter, job_suffix="generate_tags", user_id=user_id)
        except ValueError:
            logger.exception("Invalid tagging bot configuration")
            return {"error": "Invalid bot configuration"}, 400
        if queued:
            return {"message": "Tag generation scheduled"}, 200
        return {"error": self.error or "Could not reach Redis"}, 500

    def generate_product(self, product_id: str, countdown: int = 0, user_id: str | None = None):
        """Generate product"""
        from datetime import timedelta

        from core.model.product import Product
        from core.service.worker_parameters import effective_parameters

        if not (product := Product.get(product_id)) or not product.product_type:
            return {"error": "Product not found"}, 404
        if user_id and (error := product.get_action_error(user_id)):
            return {"error": error}, 403
        try:
            effective_parameters(product.product_type.type, product.product_type.parameters)
        except ValueError as exc:
            logger.warning("Invalid product type configuration for product %s: %s", product_id, exc)
            return {"error": "Invalid product type configuration"}, 400

        self._record_queued_render(f"presenter_task_{product_id}", product_id, user_id)
        if countdown > 0:
            scheduled_time = datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=countdown)
            job = self.enqueue_at(
                "presenters",
                "presenter_task",
                scheduled_time,
                product_id,
                job_id=f"presenter_task_{product_id}",
                meta=self._build_task_meta(
                    "presenter_task",
                    user_id=user_id,
                    worker_id=product_id,
                    worker_type="presenter_task",
                ),
            )
        else:
            job = self.enqueue_task(
                "presenters",
                "presenter_task",
                product_id,
                job_id=f"presenter_task_{product_id}",
                meta=self._build_task_meta(
                    "presenter_task",
                    user_id=user_id,
                    worker_id=product_id,
                    worker_type="presenter_task",
                ),
            )

        if job:
            logger.info(f"Generating Product {product_id} scheduled")
            return {"message": "Generating Product scheduled"}, 200
        self._record_queued_render(f"presenter_task_{product_id}", product_id, user_id, "FAILURE")
        return {"error": self.error or "Could not reach Redis"}, 503 if not Config.QUEUE_ENABLED else 500

    @staticmethod
    def _record_queued_render(job_id: str, product_id: str, user_id: str | None, status: str = "QUEUED") -> None:
        """Supersede an earlier presenter result before enqueueing, as the worker can report first; a failed enqueue stores FAILURE."""
        from core.model.task import Task

        Task.add_or_update(
            {
                "id": job_id,
                "task": "presenter_task",
                "status": status,
                "user_id": user_id,
                "worker_id": product_id,
                "result": {"message": "Render queued" if status == "QUEUED" else "Render could not be queued"},
            }
        )

    def publish_product(self, product_id: str, publisher_id: str, user_id: str | None = None):
        """Publish product"""
        from core.model.product import Product
        from core.model.publisher_preset import PublisherPreset
        from core.service.worker_parameters import effective_parameters

        if not (product := Product.get(product_id)) or not product.product_type:
            return {"error": "Product not found"}, 404
        if user_id and (error := product.get_action_error(user_id)):
            return {"error": error}, 403
        if not product.render_result:
            return {"error": "Product has no current render. Wait for rendering to finish, then try publishing again."}, 409
        if not (publisher := PublisherPreset.get(publisher_id)):
            return {"error": "Publisher preset not found"}, 404
        try:
            effective_parameters(publisher.type, publisher.parameters)
        except ValueError:
            logger.exception("Invalid publisher configuration for %s", publisher_id)
            return {"error": "Invalid publisher configuration"}, 400

        if self.enqueue_task(
            "publishers",
            "publisher_task",
            product_id,
            publisher_id,
            job_id=f"publisher_task_{product_id}",
            meta=self._build_task_meta(
                "publisher_task",
                user_id=user_id,
                worker_id=publisher_id,
                worker_type=self._resolve_worker_type(
                    PublisherPreset.get,
                    publisher_id,
                    fallback="publisher_task",
                ),
            ),
        ):
            logger.info(f"Publishing Product: {product_id} with publisher: {publisher_id} scheduled")
            return {"message": "Publishing Product scheduled"}, 200
        logger.error(f"Could not schedule publishing for product {product_id} with publisher {publisher_id}")
        return {"error": self.error or "Could not reach Redis"}, 503 if not Config.QUEUE_ENABLED else 500

    def post_collection_bots(self, source_id: str, story_ids: list[str], user_id: str | None = None):
        """Run post-collection bots"""
        from core.model.bot import Bot

        if error := self.queue_action_error():
            return error

        if not story_ids:
            return {"message": "No changed stories found"}, 200

        post_collection_bots, _ = Bot.get_collector_run_graph()
        if not post_collection_bots:
            return {"message": "No post collection bots found"}, 200

        if not self._enqueue_bot_graph(
            post_collection_bots,
            filter={"SOURCE": source_id, "STORY_IDS": story_ids, "skip_processed": True},
            job_suffix=source_id,
            user_id=user_id,
        ):
            return {"error": "Could not schedule post collection bot"}, 500

        return {"message": "Post collection bots scheduled"}, 200

    def schedule_bot_dependents(self, bot_id: str, filter: dict | None = None, user_id: str | None = None):
        """Schedule bots that depend on a completed bot instance."""
        from core.model.bot import Bot

        if error := self.queue_action_error():
            return error

        dependent_bots, _ = Bot.get_dependent_run_graph(bot_id)
        if not dependent_bots:
            return {"message": "No dependent bots found"}, 200

        if not self._enqueue_bot_graph(
            dependent_bots,
            filter=filter,
            job_suffix=bot_id,
            user_id=user_id,
        ):
            return {"error": "Could not schedule dependent bot"}, 500
        return {"message": "Dependent bots scheduled"}, 200

    def _enqueue_bot_graph(
        self,
        bots: Sequence[Any],
        filter: dict | None,
        job_suffix: str,
        user_id: str | None,
    ) -> bool:
        from core.service.worker_parameters import effective_parameters

        for bot in bots:
            effective_parameters(bot.type, bot.parameters)

        timeout = math.ceil(1.2 * sum(bot.job_timeout for bot in bots))
        return bool(
            self.enqueue_task(
                "bots",
                "bot_pipeline_task",
                [bot.id for bot in bots],
                filter=filter,
                job_id=self._build_unique_job_id("bot_pipeline", job_suffix),
                job_timeout=timeout,
                meta=self._build_task_meta(
                    "bot_pipeline",
                    user_id=user_id,
                    worker_id="bot_pipeline",
                    worker_type="BOT_PIPELINE",
                )
                | {"name": self._bot_job_name("Generate Tags" if job_suffix == "generate_tags" else "Bot pipeline", filter)},
            )
        )

    @staticmethod
    def _bot_job_name(action: str, filters: dict | None) -> str:
        filters = filters or {}
        story_ids = [filters["story_id"]] if filters.get("story_id") else filters.get("story_ids") or filters.get("STORY_IDS") or []
        if len(story_ids) == 1:
            return f"{action} · Story: {story_ids[0]}"
        return f"{action} · {len(story_ids)} stories" if story_ids else action

    def _get_job_display_name(self, job: Job) -> str:
        """Get human-readable name for a job based on its function and args"""
        if func_name := job.func_name:
            return job.meta.get("name", func_name.split(".")[-1].replace("_", " ").title())
        return job.id or "Unknown Task"

    @staticmethod
    def _pending_registries(queue: Queue):
        return queue.scheduled_job_registry, queue.deferred_job_registry, queue.ready_job_registry

    @classmethod
    def _pending_job_ids(cls, queue: Queue) -> set[str]:
        # Read jobs in promotion order and leave ready-job recovery to RQ workers.
        job_ids = set()
        for registry in cls._pending_registries(queue):
            job_ids.update(registry.get_job_ids(cleanup=False))
        return job_ids.union(queue.get_job_ids())

    def _live_jobs(self, running: bool, pending: bool, user_id: str | None = None) -> list[Job]:
        """Read current RQ state; registries can briefly retain jobs after a transition."""
        from core.managers.db_manager import db
        from core.model.task import Task

        if self._redis is None:
            return []

        statuses = set()
        if pending:
            statuses.update({JobStatus.QUEUED, JobStatus.SCHEDULED, JobStatus.DEFERRED, JobStatus.READY_TO_ENQUEUE})
        if running:
            statuses.add(JobStatus.STARTED)
        job_ids = set()
        for queue in self._queues.values():
            if pending:
                job_ids.update(self._pending_job_ids(queue))
            if running:
                job_ids.update(StartedJobRegistry(queue=queue).get_job_ids(cleanup=False))
        if not job_ids:
            return []

        if user_id is not None:
            candidates = list(job_ids)
            with self._redis.pipeline() as pipeline:
                for job_id in candidates:
                    pipeline.hget(Job.key_for(job_id), "taranis_user_id")
                owners = pipeline.execute()
            # Jobs created by older core/cron processes have no ownership projection yet.
            missing = [job_id for job_id, owner in zip(candidates, owners, strict=True) if owner is None]
            legacy_owners = {}
            if missing:
                with self._redis.pipeline() as ownership:
                    ownership.watch(*(Job.key_for(job_id) for job_id in missing))
                    with self._redis.pipeline() as pipeline:
                        for job_id in missing:
                            pipeline.hget(Job.key_for(job_id), "meta")
                        metadata = pipeline.execute()
                    ownership.multi()
                    for job_id, raw in zip(missing, metadata, strict=True):
                        meta = Job(job_id, connection=self._redis).serializer.loads(raw) if raw else {}
                        owner = (meta.get("user_id") or "").encode()
                        legacy_owners[job_id] = owner
                        if raw is not None:
                            ownership.hsetnx(Job.key_for(job_id), "taranis_user_id", owner)
                    # Cache only an unchanged snapshot; never recreate an expired job hash.
                    with contextlib.suppress(WatchError):
                        ownership.execute()
            job_ids = {
                job_id
                for job_id, owner in zip(candidates, owners, strict=True)
                if (owner if owner is not None else legacy_owners[job_id]) == user_id.encode()
            }

        jobs: dict[str, Job] = {}
        for job in Job.fetch_many(job_ids, connection=self._redis):
            if job is None or job.get_status(refresh=False) not in statuses:
                continue
            if user_id is None or job.meta.get("user_id") == user_id:
                jobs[job.id] = job

        if jobs:
            # Workers persist the outcome before RQ removes the running entry.
            completed = db.session.execute(
                select(Task.job_id, Task.last_run).where(Task.job_id.in_(jobs), Task.status.in_(Task.USER_TASK_TERMINAL_STATUSES))
            )
            for job_id, last_run in completed:
                job = jobs[job_id]
                enqueued_at = job.enqueued_at or job.created_at
                if last_run and last_run >= enqueued_at.astimezone(UTC).replace(tzinfo=None):
                    del jobs[job_id]
        return list(jobs.values())

    def get_user_live_tasks(self, user_id: str) -> list[dict[str, Any]] | None:
        if self.error or not self._redis:
            return []
        try:
            jobs = self._live_jobs(running=True, pending=True, user_id=user_id)
            tasks = []
            for job in jobs:
                is_running = job.get_status(refresh=False) == JobStatus.STARTED
                updated_at = (job.started_at if is_running else job.enqueued_at) or job.created_at
                tasks.append(
                    {
                        "id": job.id,
                        "job_id": job.id,
                        "name": self._get_job_display_name(job),
                        "task": job.meta.get("task"),
                        "worker_id": job.meta.get("worker_id"),
                        "worker_type": job.meta.get("worker_type"),
                        "status": "RUNNING" if is_running else "QUEUED",
                        "last_run": updated_at.astimezone(UTC).replace(tzinfo=None).isoformat(),
                        "result": {"message": ""},
                    }
                )
            return tasks
        except RedisError:
            logger.exception("Failed to read live user tasks; showing persisted history")
            return None

    @staticmethod
    def build_cron_schedule_entry(
        job_id: str,
        name: str,
        queue: str,
        cron_schedule: str,
        now: datetime | None = None,
        **extra_fields: Any,
    ) -> dict[str, Any]:
        """Build a normalized cron schedule entry."""
        if now is None:
            now = datetime.now(UTC).replace(tzinfo=None)

        cron = croniter(cron_schedule, now)
        next_run = cron.get_next(datetime)
        prev_run = croniter(cron_schedule, now).get_prev(datetime)

        entry: dict[str, Any] = {
            "id": job_id,
            "name": name,
            "queue": queue,
            "next_run_time": next_run,
            "previous_run_time": prev_run or None,
            "schedule": cron_schedule,
            "type": "cron",
            "last_run": None,
            "last_success": None,
            "last_status": None,
        }
        entry.update(extra_fields)
        return entry

    def _get_cron_schedule_entries(self) -> list[dict[str, Any]]:
        """Fetch recurring schedule entries from the current RQ-backed configuration."""
        if not self._redis:
            return []

        all_jobs: list[dict[str, Any]] = []
        try:
            from core.model.bot import Bot
            from core.model.osint_source import OSINTSource

            all_jobs.extend(OSINTSource.get_enabled_schedule_entries())
            all_jobs.extend(Bot.get_enabled_schedule_entries())
            state = TaranisConnector.current()
            if state and state.mode == "subscriber":
                spec = state.get_cron_spec()
                due = self._redis.zscore(CRON_NEXT_KEY, spec.job_id)
                next_run = datetime.fromtimestamp(due, UTC) if due is not None else None
                previous_run = None
                if next_run and next_run > datetime.now(UTC):
                    previous_run = next_run - timedelta(minutes=state.interval_minutes)
                all_jobs.append(
                    {
                        "id": spec.job_id,
                        "name": spec.meta["name"],
                        "queue": spec.queue_name,
                        "type": "cron",
                        "schedule": f"Every {state.interval_minutes} minutes",
                        "last_run": state.last_run or state.last_success,
                        "last_success": state.last_success,
                        "next_run_time": next_run,
                        "previous_run_time": previous_run,
                    }
                )

            all_jobs.append(
                self._build_housekeeping_schedule_entry(
                    job_id=TOKEN_CLEANUP_JOB_ID,
                    name=TOKEN_CLEANUP_DISPLAY_NAME,
                    cron_schedule=TOKEN_CLEANUP_CRON,
                )
            )
            all_jobs.append(
                self._build_housekeeping_schedule_entry(
                    job_id=TASK_HISTORY_CLEANUP_JOB_ID,
                    name=TASK_HISTORY_CLEANUP_DISPLAY_NAME,
                    cron_schedule=TASK_HISTORY_CLEANUP_CRON,
                )
            )
            if hrag_spec := self._get_hrag_cron_spec():
                next_ts = self._redis.zscore(CRON_NEXT_KEY, hrag_spec.job_id)
                result = self._get_latest_task_result(exact_ids={hrag_spec.job_id}, prefixes=["cron_hrag_reconcile_"])
                all_jobs.append(
                    {
                        "id": hrag_spec.job_id,
                        "name": "Reconcile HRAG index",
                        "queue": "misc",
                        "type": "scheduled",
                        "schedule": f"Every {(hrag_spec.interval or 0) // 60} minutes",
                        "next_run_time": datetime.fromtimestamp(float(next_ts), UTC) if next_ts is not None else None,
                        "last_run": result.last_run if result else None,
                        "last_success": result.last_success if result else None,
                        "last_status": result.status if result else None,
                        "last_reason": StoredTaskResult.model_validate(result).result.reason if result else None,
                    }
                )
        except Exception as e:
            logger.warning(f"Failed to fetch cron schedules: {e}")
            # Don't fail the whole request if cron scheduler is not available

        return all_jobs

    @staticmethod
    def _get_latest_task_result(exact_ids: set[str] | None = None, prefixes: list[str] | None = None, task_name: str | None = None):
        from core.model.task import Task as TaskModel

        return TaskModel.get_latest_matching(exact_ids=exact_ids, prefixes=prefixes, task_name=task_name)

    def _build_housekeeping_schedule_entry(self, job_id: str, name: str, cron_schedule: str) -> dict[str, Any]:
        result = self._get_latest_task_result(
            exact_ids={job_id},
            prefixes=[f"cron_{job_id}_"],
            task_name=job_id,
        )
        return self.build_cron_schedule_entry(
            job_id=job_id,
            name=name,
            queue="misc",
            cron_schedule=cron_schedule,
            task_id=job_id,
            last_run=result.last_run if result else None,
            last_success=result.last_success if result else None,
            last_status=result.status if result else None,
            last_reason=StoredTaskResult.model_validate(result).result.reason if result else None,
        )

    def get_scheduled_job(self, task_id: str) -> tuple[dict, int]:
        if self.error or self._redis is None:
            return {"error": self.error or "Queue unavailable"}, 503 if not Config.QUEUE_ENABLED else 500
        try:
            job = Job.fetch(task_id, connection=self._redis)
            return {
                "id": job.id,
                "name": self._get_job_display_name(job),
                "scheduled_for": job.enqueued_at.isoformat() if job.enqueued_at else None,
                "status": job.get_status(),
            }, 200
        except Exception:
            cron_job = next((entry for entry in self._get_cron_schedule_entries() if entry.get("id") == task_id), None)
            if not cron_job:
                return {"error": "Job not found"}, 404

            return ScheduledJob.model_validate(cron_job).model_dump(mode="json"), 200

    def get_scheduled_job_count(self) -> int:
        if self.error or not self._redis:
            return 0

        try:
            job_ids = set(self._get_managed_cron_specs())
            for queue in self._queues.values():
                job_ids.update(self._pending_job_ids(queue))
            return len(job_ids)
        except Exception:
            logger.exception("Failed to count scheduled jobs")
            return 0

    def get_scheduled_jobs(self, filter_args: dict[str, Any]) -> tuple[dict, int]:
        """List immediate, deferred, delayed, and recurring jobs awaiting execution."""
        from core.managers.db_manager import db
        from core.model.task import Task

        if self.error or not self._redis:
            return {"error": self.error or "Queue unavailable"}, 503 if not Config.QUEUE_ENABLED else 500

        try:
            live_jobs = self._live_jobs(running=False, pending=True)
            task_results = {}
            if live_jobs:
                query = select(Task).where(Task.job_id.in_([job.id for job in live_jobs]))
                task_results = {task.job_id: task for task in db.session.scalars(query)}
            all_jobs = []
            for job in live_jobs:
                scheduled_for = None
                if job.get_status(refresh=False) == JobStatus.SCHEDULED:
                    try:
                        scheduled_for = ScheduledJobRegistry(name=job.origin, connection=self._redis).get_scheduled_time(job.id)
                    except NoSuchJobError:
                        # RQ may promote or cancel the job after the snapshot was read.
                        continue
                task_result = task_results.get(job.id)
                all_jobs.append(
                    {
                        "id": job.id,
                        "name": self._get_job_display_name(job),
                        "queue": job.origin,
                        "next_run_time": scheduled_for,
                        "type": "scheduled",
                        "last_run": task_result.last_run if task_result else None,
                        "last_success": task_result.last_success if task_result else None,
                        "last_status": task_result.status if task_result else None,
                        "last_reason": StoredTaskResult.model_validate(task_result).result.reason if task_result else None,
                    }
                )
            all_jobs.extend(self._get_cron_schedule_entries())

            jobs = [ScheduledJob.model_validate(job).model_dump(mode="json") for job in all_jobs]
            result = JobFilter.model_validate(filter_args).paginate(jobs, default_order="next_run_time_asc")
            logger.info(f"get_scheduled_jobs: returning {len(result['items'])} of {result['total_count']} jobs")
            return result, 200
        except Exception as e:
            logger.exception(f"Failed to get scheduled jobs: {e}")
            return {"error": "Failed to get scheduled jobs"}, 500

    @staticmethod
    def _write_cron_job(pipe, spec: CronSpec, saved_definition: bytes | None = None):
        payload = json.dumps(spec.model_dump(mode="json")).encode()
        next_ts: float | None = None
        try:
            next_ts = cast(float, croniter(spec.cron, datetime.now(UTC)).get_next(float)) if spec.cron else time.time() + (spec.interval or 0)
        except Exception as exc:
            logger.warning(f"Unable to precompute next run for cron job {spec.job_id}: {exc}")

        pipe.hset(CRON_DEFS_KEY, spec.job_id, payload)
        if next_ts is not None:
            # During recovery an unchanged job may already be due or advancing in cron.
            pipe.zadd(CRON_NEXT_KEY, {spec.job_id: next_ts}, nx=saved_definition == payload)
        pipe.xadd(CRON_EVENTS_KEY, {"op": "upsert", "job_id": spec.job_id})

    @staticmethod
    def _delete_cron_job(pipe, job_id: str):
        pipe.hdel(CRON_DEFS_KEY, job_id)
        pipe.zrem(CRON_NEXT_KEY, job_id)
        pipe.xadd(CRON_EVENTS_KEY, {"op": "delete", "job_id": job_id})

    def sync_pull_schedule(self) -> bool:
        def reconcile(pipe):
            # Read SQL after WATCH, including on retry if another save changed cron.
            state = TaranisConnector.current(refresh=True)
            saved = pipe.hget(CRON_DEFS_KEY, PULL_TASK)
            pipe.multi()
            if state and state.mode == "subscriber":
                self._write_cron_job(pipe, state.get_cron_spec(), saved)
            else:
                self._delete_cron_job(pipe, PULL_TASK)

        try:
            if self.error or self._redis is None:
                return False
            self._redis.transaction(reconcile, CRON_DEFS_KEY, CRON_EVENTS_KEY)
            return True
        except Exception:
            logger.exception("Failed to update the Taranis pull schedule")
            return False
        finally:
            # The dashboard also reads the committed subscription from SQL.
            notify_task_change()

    def register_cron_job(self, spec: CronSpec) -> bool:
        if self.error or not self._redis:
            logger.error("QueueManager not initialized, cannot register cron job")
            return False

        def register(pipe):
            saved = pipe.hget(CRON_DEFS_KEY, spec.job_id)
            pipe.multi()
            self._write_cron_job(pipe, spec, saved)

        try:
            self._redis.transaction(register, CRON_DEFS_KEY)
            notify_task_change()
            return True
        except Exception:
            logger.exception("Failed to register cron job %s", spec.job_id)
            return False

    def unregister_cron_job(self, job_id: str) -> bool:
        if self.error or not self._redis:
            logger.error("QueueManager not initialized, cannot unregister cron job")
            return False
        try:
            with self._redis.pipeline() as pipe:
                self._delete_cron_job(pipe, job_id)
                pipe.execute()
            notify_task_change()
            return True
        except Exception:
            logger.exception("Failed to unregister cron job %s", job_id)
            return False

    def get_cron_job_configs(self) -> tuple[dict[str, list[dict[str, Any]]] | dict[str, str], int]:
        try:
            from core.model.bot import Bot
            from core.model.osint_source import OSINTSource

            cron_jobs: list[dict[str, Any]] = []

            for source in OSINTSource.get_all_for_collector():
                source_cron_schedule = source.get_schedule_with_default()
                if not source_cron_schedule:
                    continue

                cron_jobs.append(
                    {
                        "task": "collector_task",
                        "queue": "collectors",
                        "args": [source.id, False],
                        "cron": source_cron_schedule,
                        "task_id": source.task_id,
                        "name": source.name,
                    }
                )

            for bot_item in Bot.get_all_for_collector():
                bot_cron_schedule = bot_item.get_schedule()
                if not bot_cron_schedule:
                    continue

                cron_jobs.append(
                    {
                        "task": "bot_task",
                        "queue": "bots",
                        "args": [bot_item.id],
                        "cron": bot_cron_schedule,
                        "task_id": bot_item.task_id,
                        "name": bot_item.name,
                    }
                )

            cron_jobs.append(
                {
                    "task": TOKEN_CLEANUP_JOB_ID,
                    "queue": "misc",
                    "args": [],
                    "cron": TOKEN_CLEANUP_CRON,
                    "task_id": TOKEN_CLEANUP_JOB_ID,
                    "name": "Cleanup Token Blacklist",
                }
            )
            cron_jobs.append(
                {
                    "task": TASK_HISTORY_CLEANUP_JOB_ID,
                    "queue": "misc",
                    "args": [],
                    "cron": TASK_HISTORY_CLEANUP_CRON,
                    "task_id": TASK_HISTORY_CLEANUP_JOB_ID,
                    "name": "Cleanup Task History",
                }
            )
            if hrag_spec := self._get_hrag_cron_spec():
                cron_jobs.append(
                    {
                        "task": "hrag_reconcile",
                        "queue": "misc",
                        "task_id": "hrag_reconcile",
                        "interval": hrag_spec.interval,
                        "job_options": hrag_spec.job_options,
                        "args": [],
                        "name": "Reconcile HRAG index",
                    }
                )
            state = TaranisConnector.current()
            if state and state.mode == "subscriber":
                spec = state.get_cron_spec()
                cron_jobs.append(
                    {
                        "task": spec.func_path,
                        "queue": spec.queue_name,
                        "args": [],
                        "interval": spec.interval,
                        "task_id": spec.job_id,
                        "name": spec.meta["name"],
                    }
                )
            return {"cron_jobs": cron_jobs}, 200
        except Exception:
            logger.exception("Failed to get cron job configurations")
            return {"error": "Failed to get cron job configurations"}, 500

    def get_active_jobs(self, filter_args: dict[str, Any]) -> tuple[dict, int]:
        """Get currently running jobs from StartedJobRegistry"""
        if self.error or not self._redis:
            return {"error": self.error or "Queue unavailable"}, 503 if not Config.QUEUE_ENABLED else 500

        try:
            active_jobs = [
                {
                    "id": job.id,
                    "name": self._get_job_display_name(job),
                    "queue": job.origin,
                    "started_at": job.started_at.isoformat() if job.started_at else None,
                    "status": "running",
                    "tracks_completion": job.func_name != TASK_MAP["check_endpoint"],
                }
                for job in self._live_jobs(running=True, pending=False)
            ]

            return JobFilter.model_validate(filter_args).paginate(active_jobs, default_order="started_at_asc"), 200
        except Exception as e:
            logger.exception(f"Failed to get active jobs: {e}")
            return {"error": "Failed to get active jobs"}, 500

    def get_failed_jobs(self, filter_args: dict[str, Any]) -> tuple[dict, int]:
        """Get failed jobs from FailedJobRegistry"""
        if self.error or not self._redis:
            return {"error": self.error or "Queue unavailable"}, 503 if not Config.QUEUE_ENABLED else 500

        try:
            from rq.registry import FailedJobRegistry

            failed_jobs: list[dict[str, Any]] = []
            jobs_by_id = {}
            for queue_name, queue in self._queues.items():
                registry = FailedJobRegistry(queue=queue)
                job_ids = list(registry.get_job_ids())
                if not job_ids:
                    continue
                try:
                    jobs = Job.fetch_many(job_ids, connection=self._redis)
                except Exception:
                    # Isolate malformed jobs with the existing per-job recovery path.
                    logger.exception("Failed to read failed jobs in bulk")
                    jobs = None

                for index, job_id in enumerate(job_ids):
                    try:
                        job = jobs[index] if jobs is not None else Job.fetch(job_id, connection=self._redis)
                        if job is None:
                            raise NoSuchJobError
                        jobs_by_id[job.id] = job
                        job_name = self._get_job_display_name(job)
                        failed_jobs.append(
                            {
                                "id": job.id,
                                "name": job_name,
                                "queue": queue_name,
                                "failed_at": job.ended_at.isoformat() if job.ended_at else None,
                                "error": "Task failed",
                                "status": "failed",
                            }
                        )
                    except NoSuchJobError:
                        try:
                            registry.remove(job_id, delete_job=False)
                        except Exception as cleanup_error:
                            logger.debug(f"Failed to remove stale failed job {job_id}: {cleanup_error}")
                        continue
                    except Exception as e:
                        # Skip jobs that can't be fetched (might have been cleaned up)
                        logger.debug(f"Skipping failed job {job_id}: {e}")
                        continue

            if failed_jobs:
                from core.managers.db_manager import db
                from core.model.task import Task

                tasks = db.session.execute(db.select(Task).where(Task.job_id.in_(jobs_by_id))).scalars()
                reasons = {task.job_id: StoredTaskResult.model_validate(task).result.reason for task in tasks}
                for entry in failed_jobs:
                    entry["error"] = self._failed_job_details(jobs_by_id[entry["id"]], reasons.get(entry["id"]))
            return JobFilter.model_validate(filter_args).paginate(failed_jobs, default_order="failed_at_desc"), 200
        except Exception as e:
            logger.exception(f"Failed to get failed jobs: {e}")
            return {"error": "Failed to get failed jobs"}, 500

    @staticmethod
    def _failed_job_details(job: Job, reason: str | None) -> str:
        # Historical task messages and RQ tracebacks may contain credentials or raw exceptions.
        message = FAILURE_MESSAGES.get(reason or "", "No detailed failure result was recorded. Check worker logs using this job ID.")
        lines = [message]
        if reason in FAILURE_MESSAGES:
            lines.append(f"Reason: {reason}")
        if timeout := getattr(job, "timeout", None):
            lines.append(f"Execution budget per attempt: {timeout} seconds")
        lines.append(f"Attempts: {(getattr(job, 'number_of_retries', None) or 0) + 1}")
        meta = job.meta or {}
        state = meta.get("bot_pipeline") or meta.get("llm_batch")
        if state:
            configs = state.get("configs") or [state["config"]]
            completed = len(state.get("stages", []))
            lines.append(f"Completed bots: {completed}/{len(configs)}")
            if completed < len(configs):
                config = configs[completed]
                lines.append(f"Failed bot: {config.get('name') or config.get('type')} ({config['id']})")
            else:
                lines.append("Failed step: final result submission")
            current = state.get("llm_batch", state)
            processed = len(current.get("responses", [])) or current.get("completed_items", 0)
            lines.append(f"Completed LLM requests in current bot: {processed}")
            lines.append("Checkpoint retained. Previously saved tags are retained.")
        elif meta.get("worker_type") == "BOT_PIPELINE":
            lines.append("No checkpoint was recorded for this run. A rerun starts from the beginning; previously saved tags remain.")
        if (meta.get("bot_timeout") or {}).get("stalled", 0) >= 3:
            lines.append("Automatic continuation stopped after three consecutive execution timeouts without progress.")
        lines.append(f"Worker log reference: {job.id}")
        return "\n".join(lines)

    def get_worker_stats(self) -> tuple[dict, int]:
        """Get worker statistics"""
        if self.error or not self._redis:
            return {"error": self.error or "Queue unavailable"}, 503 if not Config.QUEUE_ENABLED else 500

        try:
            from rq.worker import Worker

            workers = Worker.all(connection=self._redis)
            worker_entries = []
            busy_workers = 0
            idle_workers = 0
            for worker in workers:
                if worker.state == "busy":
                    busy_workers += 1
                elif worker.state == "idle":
                    idle_workers += 1

                current_job = worker.get_current_job()
                worker_entries.append(
                    {
                        "name": worker.name,
                        "state": worker.state,
                        "queues": [q.name for q in worker.queues],
                        "current_job": current_job.id if current_job else None,
                    }
                )

            worker_stats = {
                "total_workers": len(workers),
                "busy_workers": busy_workers,
                "idle_workers": idle_workers,
                "workers": worker_entries,
            }

            return worker_stats, 200
        except Exception as e:
            logger.exception(f"Failed to get worker stats: {e}")
            return {"error": "Failed to get worker stats"}, 500

    @staticmethod
    def _build_unique_job_id(task_name: str, product_id: str) -> str:
        return f"{task_name}_{product_id}_{time.time_ns()}"

    @staticmethod
    def _resolve_worker_type(
        getter: Callable[[str], Any],
        item_id: str,
        fallback: str,
        transform: Callable[[str], str] | None = None,
    ) -> str:
        try:
            item = getter(item_id)
        except Exception:
            return fallback
        if item and getattr(item, "type", None):
            value = item.type.value
            return transform(value) if transform else value
        return fallback

    def autopublish_product(self, product_id: str, auto_publisher_id: str | None, user_id: str | None = None) -> tuple[dict[str, Any], int]:
        """Render a product and publish it once rendering finishes."""
        from core.model.product import Product
        from core.model.publisher_preset import PublisherPreset
        from core.service.worker_parameters import effective_parameters

        if self.error or not self._redis:
            logger.error("QueueManager not initialized, cannot autopublish product %s", product_id)
            return {"error": self.error or "Queue unavailable"}, 503 if not Config.QUEUE_ENABLED else 500

        if not (product := Product.get(product_id)) or not product.product_type:
            return {"error": "Product not found"}, 404
        if user_id and (error := product.get_action_error(user_id)):
            return {"error": error}, 403
        if not auto_publisher_id:
            return {"error": "No default publisher configured"}, 400
        if not (publisher := PublisherPreset.get(auto_publisher_id)):
            return {"error": "Publisher preset not found"}, 404
        try:
            effective_parameters(product.product_type.type, product.product_type.parameters)
            effective_parameters(publisher.type, publisher.parameters)
        except ValueError:
            logger.exception("Invalid autopublish configuration for product %s", product_id)
            return {"error": "Invalid autopublish configuration"}, 400

        presenter_job_id = self._build_unique_job_id("presenter_task", product_id)
        self._record_queued_render(presenter_job_id, product_id, user_id)
        presenter_job = self.enqueue_task(
            "presenters",
            "presenter_task",
            product_id,
            job_id=presenter_job_id,
            meta=self._build_task_meta(
                "presenter_task",
                user_id=user_id,
                worker_id=product_id,
                worker_type="presenter_task",
            ),
        )

        if not presenter_job:
            logger.error("Could not schedule presenter job %s for product %s", presenter_job_id, product_id)
            self._record_queued_render(presenter_job_id, product_id, user_id, "FAILURE")
            return {"error": "Could not schedule presenter job for product"}, 500

        publisher_job_id = self._build_unique_job_id("publisher_task", product_id)
        publisher_job = self.enqueue_task(
            "publishers",
            "publisher_task",
            product_id,
            auto_publisher_id,
            job_id=publisher_job_id,
            depends_on=presenter_job,
            meta=self._build_task_meta(
                "publisher_task",
                user_id=user_id,
                worker_id=auto_publisher_id,
                worker_type=self._resolve_worker_type(
                    PublisherPreset.get,
                    auto_publisher_id,
                    fallback="publisher_task",
                ),
            ),
        )

        if not publisher_job:
            logger.error("Could not schedule publisher job %s for product %s", publisher_job_id, product_id)
            return {"error": "Could not schedule publisher job for product"}, 500

        logger.info(
            "Autopublish scheduled: presenter job %s -> publisher job %s for product %s",
            presenter_job_id,
            publisher_job_id,
            product_id,
        )
        return {
            "message": "Autopublishing Product scheduled",
            "presenter_job_id": presenter_job_id,
            "publisher_job_id": publisher_job_id,
        }, 200


def initialize(app: Flask, initial_setup: bool = True):
    """Initialize the queue manager"""
    global queue_manager
    queue_manager = QueueManager(app)

    if not Config.QUEUE_ENABLED:
        return

    if initial_setup:
        queue_manager.post_init()
        logger.info("QueueManager initialized successfully")
