import inspect
import json
import os
import time
from datetime import UTC, datetime
from functools import cache
from typing import Any

from croniter import croniter
from models.task import CronTaskSpec
from pydantic import ValidationError
from redis import Redis
from redis.exceptions import RedisError, WatchError
from rq import Queue

from worker import get_redis_connection
from worker.config import Config
from worker.core_api import CoreApi
from worker.log import logger


DEFS_KEY = "rq:cron:def"  # HASH: job_id -> JSON spec (written by core QueueManager)
NEXT_KEY = "rq:cron:next"  # ZSET: job_id -> next_run_unix_ts
LOCK_KEY = "rq:cron:leader"  # STRING: leader node id
ENQUEUE_KEY_PREFIX = "rq:cron:enqueue:"
ENQUEUE_KEY_TTL_SECONDS = 300

TASK_FUNCTION_MAP = {
    "collector_task": "worker.collectors.collector_tasks.collector_task",
    "bot_task": "worker.bots.bot_tasks.bot_task",
    "cleanup_token_blacklist": "worker.misc.misc_tasks.cleanup_token_blacklist",
    "cleanup_task_history": "worker.misc.misc_tasks.cleanup_task_history",
}


def _sync_response(value: Any, operation: str) -> Any:
    if inspect.isawaitable(value):
        raise TypeError(f"{operation} returned an awaitable; cron scheduler requires a synchronous Redis client")
    return value


def _decode(value: Any, operation: str = "Redis response") -> str:
    decoded_value = _sync_response(value, operation)
    if isinstance(decoded_value, bytes):
        return decoded_value.decode()
    if isinstance(decoded_value, (bytearray, memoryview)):
        return bytes(decoded_value).decode()
    return decoded_value


def _normalize_spec(spec: dict[str, Any]) -> dict[str, Any] | None:
    try:
        return CronTaskSpec.model_validate(spec).model_dump()
    except ValidationError as exc:
        logger.warning(f"Ignoring invalid cron scheduler spec: {exc}")
        return None


def _load_spec(redis: Redis, job_id: str) -> dict[str, Any] | None:
    raw_spec = _sync_response(redis.hget(DEFS_KEY, job_id), "redis.hget")
    if not raw_spec:
        return None
    parsed = json.loads(_decode(raw_spec, "redis.hget"))
    return _normalize_spec(parsed)


def _sync_next_index(redis: Redis, base_ts: float) -> dict[str, dict[str, Any]]:
    raw_specs: dict[Any, Any] = _sync_response(redis.hgetall(DEFS_KEY), "redis.hgetall")
    specs: dict[str, dict[str, Any]] = {}

    for raw_job_id, raw_spec in raw_specs.items():
        job_id = _decode(raw_job_id, "redis.hgetall key")
        if parsed := _normalize_spec(json.loads(_decode(raw_spec, "redis.hgetall value"))):
            specs[job_id] = parsed

    next_ids = {_decode(raw_id, "redis.zrange item") for raw_id in _sync_response(redis.zrange(NEXT_KEY, 0, -1), "redis.zrange")}
    spec_ids = set(specs.keys())

    if stale_ids := next_ids - spec_ids:
        redis.zrem(NEXT_KEY, *stale_ids)

    missing_ids = spec_ids - next_ids
    for job_id in missing_ids:
        try:
            next_ts = compute_next(specs[job_id], base_ts)
        except ValueError as exc:
            logger.warning(f"Skipping next-run registration for invalid cron scheduler spec {job_id}: {exc}")
            continue
        redis.zadd(NEXT_KEY, {job_id: next_ts})

    return specs


def compute_next(spec: dict[str, Any], base_ts: float) -> float:
    if spec.get("cron"):
        dt = datetime.fromtimestamp(base_ts, tz=UTC)
        next_run = croniter(spec["cron"], dt).get_next(datetime)
        if not isinstance(next_run, datetime):
            raise ValueError("croniter did not return a datetime")
        return next_run.timestamp()
    interval = spec.get("interval")
    if interval is not None:
        return base_ts + int(interval)
    raise ValueError("CronTaskSpec must provide exactly one of cron or interval")


def _advance_skipped_slot(redis: Redis, job_id: str, due_ts: float, next_ts: float) -> None:
    # A source edit may have already replaced this slot while cron was reading Core.
    with redis.pipeline() as pipe:
        try:
            pipe.watch(NEXT_KEY)
            if pipe.zscore(NEXT_KEY, job_id) == due_ts:
                pipe.multi()
                pipe.zadd(NEXT_KEY, {job_id: next_ts})
                pipe.execute()
        except WatchError:
            return  # The next poll reads the updated schedule.


def _resolve_task(job_id: str, func_path: str) -> str | None:
    if not func_path:
        logger.warning(f"Skipping cron job {job_id} because func_path is missing")
        return None
    task = TASK_FUNCTION_MAP.get(func_path, func_path)
    if "." not in task:
        logger.error(f"Skipping cron job {job_id}: unknown task {func_path!r}. Add it to TASK_FUNCTION_MAP or use a dotted import path.")
        return None
    return task


def _enqueue_key(job_id: str) -> str:
    return f"{ENQUEUE_KEY_PREFIX}{job_id}"


def _enqueue_due_job(
    redis: Redis,
    queues: dict[str, Queue],
    job_id: str,
    spec: dict[str, Any],
    due_ts: float,
    collector_resumed_at: float | None = None,
) -> str | None:
    queue_name = spec["queue_name"]
    queue = queues.setdefault(queue_name, Queue(queue_name, connection=redis))
    task = _resolve_task(job_id, str(spec.get("func_path") or ""))
    if not task:
        next_ts = compute_next(spec, due_ts)
        redis.zadd(NEXT_KEY, {job_id: next_ts})
        return None
    job_options = dict(spec.get("job_options") or {})
    kwargs = dict(spec.get("kwargs") or {})

    # Preserve scheduler dashboard labels where available.
    if spec.get("meta") and "meta" not in job_options:
        job_options["meta"] = spec["meta"]
    if collector_resumed_at is not None:
        job_options["meta"] = {**job_options.get("meta", {}), "collector_resumed_at": collector_resumed_at}

    # Deterministic enough for queue dedupe while still carrying the logical cron job id.
    due_slot = int(due_ts)
    rq_job_id = f"cron_{job_id}_{due_slot}"

    queue.enqueue(
        task,
        *spec.get("args", []),
        job_id=rq_job_id,
        **kwargs,
        **job_options,
    )

    next_ts = compute_next(spec, due_ts)
    with redis.pipeline() as pipeline:
        pipeline.zadd(NEXT_KEY, {job_id: next_ts})
        pipeline.rpush(_enqueue_key(job_id), rq_job_id)
        pipeline.expire(_enqueue_key(job_id), ENQUEUE_KEY_TTL_SECONDS)
        pipeline.execute()
    return rq_job_id


def acquire_leader(redis: Redis, node_id: str, ttl_seconds: int = 10) -> bool:
    return bool(redis.set(LOCK_KEY, node_id, nx=True, ex=ttl_seconds))


def renew_leader(redis: Redis, node_id: str, ttl_seconds: int = 10) -> bool:
    owner = _sync_response(redis.get(LOCK_KEY), "redis.get")
    if owner and _decode(owner, "redis.get") == node_id:
        redis.expire(LOCK_KEY, ttl_seconds)
        return True
    return False


def run_scheduler(
    redis_url: str = "redis://localhost:6379/0",
    node_id: str = "cron-b-1",
    poll_interval_seconds: float = 15.0,
    redis_password: str | None = None,
) -> None:
    redis = get_redis_connection(redis_url, redis_password)
    queues: dict[str, Queue] = {}
    ttl_seconds = int(max(2 * poll_interval_seconds, 30, Config.CRON_POLL_INTERVAL_SECONDS))
    restore_pending = False

    while True:
        # Keep a single active cron scheduler even if multiple cron instances overlap.
        try:
            if not acquire_leader(redis, node_id, ttl_seconds=ttl_seconds) and not renew_leader(redis, node_id, ttl_seconds=ttl_seconds):
                time.sleep(poll_interval_seconds)
                continue

            restore_pending = restore_pending or not redis.exists(DEFS_KEY)
            if restore_pending:
                if not CoreApi().restore_queue_state():
                    time.sleep(poll_interval_seconds)
                    continue
                restore_pending = False

            now_ts = time.time()
            specs = _sync_next_index(redis, now_ts)
            due_ids = _sync_response(redis.zrangebyscore(NEXT_KEY, min=0, max=now_ts), "redis.zrangebyscore")
            enqueued = 0
            user_ids: set[str] = set()
            # All due collectors in this poll share one Core read. Workers recheck at execution.
            collector_state = cache(CoreApi().get_collector_state)
            for raw_job_id in due_ids:
                if not renew_leader(redis, node_id, ttl_seconds=ttl_seconds):
                    break
                job_id = _decode(raw_job_id, "redis.zrangebyscore item")

                spec = specs.get(job_id) or _load_spec(redis, job_id)
                if not spec:
                    # Spec was removed; drop stale timing entry.
                    redis.zrem(NEXT_KEY, job_id)
                    continue

                try:
                    due_ts = redis.zscore(NEXT_KEY, job_id)
                    if due_ts is None or due_ts > now_ts:
                        continue
                    resumed_at = None
                    if spec["queue_name"] == "collectors":
                        state = collector_state()
                        if state is None:
                            continue
                        if state.stopped or due_ts < state.resumed_at:
                            base_ts = now_ts if state.stopped else state.resumed_at
                            _advance_skipped_slot(redis, job_id, due_ts, compute_next(spec, base_ts))
                            continue
                        resumed_at = state.resumed_at
                    if _enqueue_due_job(redis, queues, job_id, spec, due_ts, resumed_at):
                        enqueued += 1
                        meta = (spec.get("job_options") or {}).get("meta", spec.get("meta")) or {}
                        if user_id := meta.get("user_id"):
                            user_ids.add(user_id)
                        # Blocked collectors stay due without consuming another queue's place in the batch.
                        if enqueued == 100:
                            break
                except Exception:
                    # Keep the job alive and retry on next poll cycle.
                    redis.zadd(NEXT_KEY, {job_id: now_ts + poll_interval_seconds})
                    logger.exception(f"Failed processing scheduled job {job_id}")
            if enqueued:
                CoreApi().notify_task_change(list(user_ids))
        except RedisError:
            logger.exception("Cron scheduler could not reach Redis; retrying")

        time.sleep(poll_interval_seconds)


def main() -> None:
    run_scheduler(
        redis_url=Config.REDIS_URL,
        node_id=os.getenv("CRON_NODE_ID", "cron-b-1"),
        poll_interval_seconds=Config.CRON_POLL_INTERVAL_SECONDS,
        redis_password=Config.REDIS_PASSWORD,
    )


if __name__ == "__main__":
    main()
