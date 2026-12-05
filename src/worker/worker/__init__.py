"""RQ Worker for Taranis AI

This module sets up RQ workers for different job types:
- collectors: Collect news from OSINT sources
- bots: Process news items with bots
- presenters: Generate products/reports
- publishers: Publish products to external systems
- connectors: Handle external integrations

Usage:
    rq worker presenters publishers connectors misc bots collectors
"""

import sys

import redis
from redis.maint_notifications import MaintNotificationsConfig
from rq import Queue, Worker

from worker.config import WORKER_TYPE_PRIORITIES, Config
from worker.core_api import CoreApi
from worker.log import logger
from worker.rq_failure_bridge import rq_failure_exception_handler, rq_work_horse_killed_handler
from worker.task_events import TaskEventForkWorker, TaskEventSpawnWorker


def get_redis_connection(redis_url: str, redis_password: str | None, *, decode_responses: bool = False):
    """Get Redis connection from config."""
    return redis.from_url(
        redis_url,
        password=redis_password,
        decode_responses=decode_responses,
        # RQ drops maintenance settings when rebuilding scheduler and spawned-worker connections.
        protocol=2,
        maint_notifications_config=MaintNotificationsConfig(enabled=False),
    )


def get_queues():
    """Get enabled queue names in dequeue-priority order."""
    worker_types = Config.WORKER_TYPES
    return [worker_type.lower() for worker_type in WORKER_TYPE_PRIORITIES if worker_type in worker_types]


def register_task_modules():
    """Import task modules so RQ can resolve task callables."""
    from worker.tasks import register_tasks

    register_tasks()


def resolve_worker_class() -> type[Worker]:
    """Resolve the RQ worker implementation for the current platform."""
    worker_class = Config.RQ_WORKER_CLASS

    if worker_class == "spawn":
        return TaskEventSpawnWorker

    if worker_class == "fork":
        return TaskEventForkWorker

    if sys.platform == "darwin":
        return TaskEventSpawnWorker

    return TaskEventForkWorker


def start_worker():
    """Start RQ worker with configured queues."""
    register_task_modules()

    queue_names = get_queues()
    if not queue_names:
        logger.error("No worker types configured. Set WORKER_TYPES in config.")
        sys.exit(1)

    CoreApi().wait_until_ready()
    worker_class = resolve_worker_class()

    redis_conn = get_redis_connection(Config.REDIS_URL, Config.REDIS_PASSWORD)

    queues = [Queue(name, connection=redis_conn) for name in queue_names]

    logger.info(f"Starting RQ worker for queues: {', '.join(queue_names)}")
    logger.info(f"Using RQ worker class: {worker_class.__name__} (RQ_WORKER_CLASS={Config.RQ_WORKER_CLASS}, platform={sys.platform})")

    worker = worker_class(
        queues,
        connection=redis_conn,
        exception_handlers=[rq_failure_exception_handler],
        work_horse_killed_handler=rq_work_horse_killed_handler,
    )
    worker.work(with_scheduler=True)
