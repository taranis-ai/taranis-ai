import json
from typing import Any
from unittest.mock import Mock

import fakeredis
import pytest
from models.queue_suspension import QueueState, write_queue_state
from models.task import CronTaskSpec
from pydantic import ValidationError
from redis.exceptions import WatchError
from rq import Queue
from rq.utils import import_attribute

from worker import cron_scheduler
from worker.config import Config
from worker.cron_scheduler import (
    DEFS_KEY,
    NEXT_KEY,
    TASK_FUNCTION_MAP,
    _decode,
    _enqueue_due_job,
    _enqueue_key,
    _normalize_spec,
    _sync_next_index,
)


def test_cron_task_spec_rejects_missing_required_fields():
    with pytest.raises(ValidationError):
        CronTaskSpec.model_validate({"interval": 30})

    assert _normalize_spec({"interval": 30}) is None


def test_cron_task_spec_rejects_missing_schedule_definition():
    with pytest.raises(ValidationError, match="exactly one of cron or interval"):
        CronTaskSpec.model_validate({"queue_name": "misc", "func_path": "cleanup_token_blacklist"})

    assert _normalize_spec({"queue_name": "misc", "func_path": "cleanup_token_blacklist"}) is None


def test_cron_task_spec_rejects_multiple_schedule_definitions():
    payload = {
        "queue_name": "misc",
        "func_path": "cleanup_token_blacklist",
        "cron": "0 2 * * *",
        "interval": 300,
    }

    with pytest.raises(ValidationError, match="exactly one of cron or interval"):
        CronTaskSpec.model_validate(payload)

    assert _normalize_spec(payload) is None


def test_sync_next_index_adds_missing_and_removes_stale_ids():
    redis_conn = fakeredis.FakeRedis(decode_responses=False)
    base_ts = 1000.0

    redis_conn.hset(
        DEFS_KEY,
        "job_interval_30",
        json.dumps({"queue_name": "misc", "func_path": "cleanup_token_blacklist", "interval": 30}),
    )
    redis_conn.hset(
        DEFS_KEY,
        "job_interval_45",
        json.dumps({"queue_name": "misc", "func_path": "cleanup_token_blacklist", "interval": 45}),
    )
    redis_conn.zadd(NEXT_KEY, {"stale_job": 1111.0})

    specs = _sync_next_index(redis_conn, base_ts)

    assert set(specs.keys()) == {"job_interval_30", "job_interval_45"}
    assert redis_conn.zscore(NEXT_KEY, "stale_job") is None
    assert redis_conn.zscore(NEXT_KEY, "job_interval_30") == 1030.0
    assert redis_conn.zscore(NEXT_KEY, "job_interval_45") == 1045.0


@pytest.mark.parametrize("redis_available", [True, False])
def test_scheduler_restores_empty_redis_and_retries_core_failure(requests_mock, monkeypatch, redis_available):
    server = fakeredis.FakeServer()
    server.connected = redis_available
    redis_conn = fakeredis.FakeRedis(server=server, decode_responses=False)
    monkeypatch.setattr(cron_scheduler, "get_redis_connection", lambda *_args: redis_conn)
    monkeypatch.setattr(cron_scheduler.time, "time", lambda: 1000.0)
    polls = iter(range(2 if redis_available else 3))

    def sleep(_seconds):
        if next(polls) == (1 if redis_available else 2):
            raise RuntimeError("stop scheduler")
        server.connected = True

    monkeypatch.setattr(cron_scheduler.time, "sleep", sleep)
    spec = {"queue_name": "misc", "func_path": "cleanup_token_blacklist", "interval": 30}

    def restored_response(_request, _context):
        write_queue_state(redis_conn, "collectors", QueueState(stopped=False, resumed_at=0))
        redis_conn.hset(DEFS_KEY, "cleanup_token_blacklist", json.dumps(spec))
        return {"message": "Queue runtime state restored"}

    requests_mock.post(
        f"{Config.TARANIS_CORE_URL}/worker/cron-jobs",
        [
            {"status_code": 503, "json": {"error": "Core unavailable"}},
            {"json": restored_response},
        ],
    )
    with pytest.raises(RuntimeError, match="stop scheduler"):
        cron_scheduler.run_scheduler()

    assert requests_mock.call_count == 2
    assert redis_conn.zscore(NEXT_KEY, "cleanup_token_blacklist") == 1030.0

    # Existing next-run timestamps must survive normal polling without another rebuild.
    requests_mock.reset_mock()
    monkeypatch.setattr(cron_scheduler.time, "sleep", Mock(side_effect=RuntimeError("stop scheduler")))
    with pytest.raises(RuntimeError, match="stop scheduler"):
        cron_scheduler.run_scheduler()
    assert requests_mock.call_count == 0
    assert redis_conn.zscore(NEXT_KEY, "cleanup_token_blacklist") == 1030.0


def test_cron_skips_stopped_collector_slots_and_stamps_first_run_after_resume(requests_mock, monkeypatch):
    connection = fakeredis.FakeRedis()
    monkeypatch.setattr(cron_scheduler, "get_redis_connection", lambda *_args: connection)
    monkeypatch.setattr(cron_scheduler.time, "time", lambda: 1000.0)
    monkeypatch.setattr(cron_scheduler.time, "sleep", Mock(side_effect=RuntimeError("end poll")))
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/tasks/changed", json={})
    # Redis may come back before Core. Keep the collector slot due while other queues run.
    sources = [f"source-{index}" for index in range(100)]
    source_spec = json.dumps({"queue_name": "collectors", "func_path": "collector_task", "interval": 30})
    connection.hset(DEFS_KEY, mapping=dict.fromkeys(sources, source_spec))
    connection.hset(DEFS_KEY, "cleanup", json.dumps({"queue_name": "misc", "func_path": "cleanup_task_history", "interval": 100}))
    connection.zadd(NEXT_KEY, dict.fromkeys(sources, 998) | {"cleanup": 1000})
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/cron-jobs", status_code=503)
    with pytest.raises(RuntimeError, match="end poll"):
        cron_scheduler.run_scheduler()
    assert connection.zcount(NEXT_KEY, 998, 998) == len(sources)
    assert Queue("misc", connection=connection).count == 1

    monkeypatch.setattr(cron_scheduler.time, "time", lambda: 1100.0)
    write_queue_state(connection, "collectors", QueueState(stopped=True, resumed_at=0))
    with pytest.raises(RuntimeError, match="end poll"):
        cron_scheduler.run_scheduler()
    collectors = Queue("collectors", connection=connection)
    assert collectors.count == 0
    assert connection.zscore(NEXT_KEY, "source-0") == 1130
    assert Queue("misc", connection=connection).count == 2

    # Cron was offline for both the resume and the next occurrence.
    monkeypatch.setattr(cron_scheduler.time, "time", lambda: 1180.0)
    write_queue_state(connection, "collectors", QueueState(stopped=False, resumed_at=1140))
    with pytest.raises(RuntimeError, match="end poll"):
        cron_scheduler.run_scheduler()
    assert collectors.count == 0
    assert connection.zscore(NEXT_KEY, "source-0") == 1170
    with pytest.raises(RuntimeError, match="end poll"):
        cron_scheduler.run_scheduler()
    assert set(collectors.job_ids) == {f"cron_{source}_1170" for source in sources}
    assert collectors.fetch_job("cron_source-0_1170").meta["collector_resumed_at"] == 1140


def test_sync_next_index_skips_invalid_specs_without_crashing():
    redis_conn = fakeredis.FakeRedis(decode_responses=False)
    base_ts = 1000.0

    redis_conn.hset(
        DEFS_KEY,
        "job_interval_30",
        json.dumps({"queue_name": "misc", "func_path": "cleanup_token_blacklist", "interval": 30}),
    )
    redis_conn.hset(
        DEFS_KEY,
        "job_invalid",
        json.dumps({"queue_name": "misc", "func_path": "cleanup_token_blacklist"}),
    )

    specs = _sync_next_index(redis_conn, base_ts)

    assert set(specs.keys()) == {"job_interval_30"}
    assert redis_conn.zscore(NEXT_KEY, "job_interval_30") == 1030.0
    assert redis_conn.zscore(NEXT_KEY, "job_invalid") is None


def test_compute_next_rejects_non_datetime_croniter_result(monkeypatch):
    class FakeCroniter:
        def get_next(self, _return_type):
            return object()

    monkeypatch.setattr(cron_scheduler, "croniter", lambda *_args: FakeCroniter())

    with pytest.raises(ValueError, match="croniter did not return a datetime"):
        cron_scheduler.compute_next({"cron": "* * * * *"}, 1000.0)


def test_decode_rejects_awaitable_values():
    async def awaitable_value():
        return b"job-1"

    coroutine = awaitable_value()
    try:
        with pytest.raises(TypeError, match="requires a synchronous Redis client"):
            _decode(coroutine, "redis.get")
    finally:
        coroutine.close()


def test_enqueue_due_job_updates_next_run_and_notifies_wait_key(monkeypatch):
    redis_conn = fakeredis.FakeRedis(decode_responses=False)

    write_queue_state(redis_conn, "collectors", QueueState(stopped=False, resumed_at=0))
    job_id = "osint_source_source-1"
    spec = {
        "queue_name": "collectors",
        "func_path": "collector_task",
        "cron": "*/5 * * * *",
        "args": ["source-1", False],
        "meta": {"name": "Collector: Source 1"},
        "job_options": {"job_timeout": 300},
    }
    redis_conn.hset(DEFS_KEY, job_id, json.dumps(spec))
    redis_conn.zadd(NEXT_KEY, {job_id: 1000})
    scheduled = _sync_next_index(redis_conn, 1000)[job_id]

    def enqueue_due():
        return _enqueue_due_job(redis_conn, {}, job_id, scheduled, due_ts=1000.0)

    enqueue = Queue.enqueue

    def stop_before_commit(queue, *args, **kwargs):
        write_queue_state(redis_conn, "collectors", QueueState(stopped=True, resumed_at=0))
        return enqueue(queue, *args, **kwargs)

    with monkeypatch.context() as race:
        race.setattr(Queue, "enqueue", stop_before_commit)
        with pytest.raises(WatchError):
            enqueue_due()
    assert Queue("collectors", connection=redis_conn).count == 0
    assert redis_conn.zscore(NEXT_KEY, "osint_source_source-1") == 1000
    assert not redis_conn.exists(_enqueue_key("osint_source_source-1"))
    write_queue_state(redis_conn, "collectors", QueueState(stopped=False, resumed_at=0))
    rq_job_id = enqueue_due()
    assert rq_job_id == "cron_osint_source_source-1_1000"
    job = Queue("collectors", connection=redis_conn).fetch_job(rq_job_id)
    assert job.func_name == "worker.collectors.collector_tasks.collector_task"
    assert job.args == ("source-1", False)
    assert job.kwargs == {}
    assert job.meta == {"name": "Collector: Source 1", "collector_resumed_at": 0.0}
    assert job.timeout == 300
    assert redis_conn.zscore(NEXT_KEY, "osint_source_source-1") == 1200

    wait_key_result = redis_conn.blpop(_enqueue_key("osint_source_source-1"), timeout=1)
    assert wait_key_result is not None
    assert wait_key_result[1] == b"cron_osint_source_source-1_1000"  # type: ignore[comparison-with-callable]


@pytest.mark.parametrize(
    ("func_path", "queue_name", "cron", "expected_func_name", "expected_next_ts"),
    [
        ("bot_task", "bots", "*/5 * * * *", "worker.bots.bot_tasks.bot_task", 1200.0),
        ("cleanup_token_blacklist", "misc", "0 2 * * *", "worker.misc.misc_tasks.cleanup_token_blacklist", 7200.0),
        ("cleanup_task_history", "misc", "0 3 * * *", "worker.misc.misc_tasks.cleanup_task_history", 10800.0),
    ],
)
def test_enqueue_due_job_maps_core_scheduled_short_names(func_path, queue_name, cron, expected_func_name, expected_next_ts):
    redis_conn = fakeredis.FakeRedis(decode_responses=False)

    redis_conn.hset(DEFS_KEY, func_path, json.dumps({"queue_name": queue_name, "func_path": func_path, "cron": cron}))
    redis_conn.zadd(NEXT_KEY, {func_path: 1000})
    spec = _sync_next_index(redis_conn, 1000)[func_path]
    rq_job_id = _enqueue_due_job(redis_conn, {}, func_path, spec, due_ts=1000.0)

    assert rq_job_id == f"cron_{func_path}_1000"
    job = Queue(queue_name, connection=redis_conn).fetch_job(rq_job_id)
    assert job is not None
    assert job.origin == queue_name
    assert job.func_name == expected_func_name
    assert redis_conn.zscore(NEXT_KEY, func_path) == expected_next_ts


@pytest.mark.parametrize("task_path", sorted(TASK_FUNCTION_MAP.values()))
def test_task_function_map_values_are_importable(task_path):
    assert callable(import_attribute(task_path))


def test_enqueue_due_job_skips_unknown_short_name_and_reschedules(monkeypatch: pytest.MonkeyPatch, fake_queue: Any):
    redis_conn = fakeredis.FakeRedis(decode_responses=False)
    logger = Mock()
    monkeypatch.setattr(cron_scheduler, "Queue", fake_queue)
    monkeypatch.setattr(cron_scheduler, "logger", logger)

    rq_job_id = _enqueue_due_job(
        redis_conn,
        {},
        "job-unknown",
        {"queue_name": "misc", "func_path": "not_a_task", "interval": 60},
        due_ts=1000.0,
    )

    assert rq_job_id is None
    assert fake_queue.enqueued_calls == []
    assert redis_conn.zscore(NEXT_KEY, "job-unknown") == 1060.0
    logger.error.assert_called_once()
    assert "'not_a_task'" in logger.error.call_args.args[0]


def test_enqueue_due_job_passes_dotted_func_path_through():
    redis_conn = fakeredis.FakeRedis(decode_responses=False)

    spec = {"queue_name": "misc", "func_path": "worker.misc.misc_tasks.cleanup_token_blacklist", "interval": 60}
    redis_conn.hset(DEFS_KEY, "job-dotted", json.dumps(spec))
    redis_conn.zadd(NEXT_KEY, {"job-dotted": 1000})
    scheduled = _sync_next_index(redis_conn, 1000)["job-dotted"]
    redis_conn.hset(DEFS_KEY, "job-dotted", json.dumps({**spec, "interval": 300}))
    assert _enqueue_due_job(redis_conn, {}, "job-dotted", scheduled, 1000) is None
    redis_conn.hset(DEFS_KEY, "job-dotted", json.dumps(spec))
    assert _enqueue_due_job(redis_conn, {}, "job-dotted", scheduled, 999) is None
    assert redis_conn.zscore(NEXT_KEY, "job-dotted") == 1000
    assert Queue("misc", connection=redis_conn).count == 0
    rq_job_id = _enqueue_due_job(redis_conn, {}, "job-dotted", scheduled, 1000)

    job = Queue("misc", connection=redis_conn).fetch_job(rq_job_id)
    assert job is not None
    assert job.func_name == "worker.misc.misc_tasks.cleanup_token_blacklist"
    assert redis_conn.zscore(NEXT_KEY, "job-dotted") == 1060.0


def test_enqueue_due_job_skips_missing_func_path_without_crashing(monkeypatch: pytest.MonkeyPatch, fake_queue: Any):
    redis_conn = fakeredis.FakeRedis(decode_responses=False)
    monkeypatch.setattr(cron_scheduler, "Queue", fake_queue)

    rq_job_id = _enqueue_due_job(
        redis_conn,
        {},
        "job-invalid",
        {
            "queue_name": "collectors",
            "func_path": "",
            "cron": "*/5 * * * *",
            "args": ["source-1", False],
        },
        due_ts=1000.0,
    )

    assert rq_job_id is None
    assert fake_queue.enqueued_calls == []
    assert redis_conn.zscore(NEXT_KEY, "job-invalid") is not None


def test_scheduler_batches_notices_after_enqueuing_and_stops_when_leadership_is_lost(requests_mock, monkeypatch):
    connection = fakeredis.FakeRedis()
    monkeypatch.setattr(cron_scheduler, "get_redis_connection", lambda *_args: connection)
    monkeypatch.setattr(cron_scheduler.time, "time", lambda: 1000.0)
    monkeypatch.setattr(cron_scheduler.time, "sleep", Mock(side_effect=RuntimeError("stop scheduler")))
    write_queue_state(connection, "collectors", QueueState(stopped=False, resumed_at=0))
    for number in range(100):
        job_id = f"source-{number:03}"
        spec = {"queue_name": "misc", "func_path": "cleanup_token_blacklist", "interval": 3600, "meta": {"user_id": "owner"}}
        connection.hset(DEFS_KEY, job_id, json.dumps(spec))
        connection.zadd(NEXT_KEY, {job_id: 999.0})

    def observe_change(request, _context):
        assert Queue("misc", connection=connection).count == 100
        assert connection.zcount(NEXT_KEY, 0, 1000) == 0
        assert request.json() == {"user_ids": ["owner"]}
        return {"message": "Task views invalidated"}

    notices = requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/tasks/changed", json=observe_change)
    with pytest.raises(RuntimeError, match="stop scheduler"):
        cron_scheduler.run_scheduler()
    assert notices.call_count == 1

    # A stale due-job snapshot must not enqueue work after another cron takes leadership.
    connection.zadd(NEXT_KEY, {"source-000": 999.0, "source-001": 999.0})
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/tasks/changed", json={"message": "Task views invalidated"})
    monkeypatch.setattr(cron_scheduler, "renew_leader", Mock(side_effect=[True, True, False]))
    with pytest.raises(RuntimeError, match="stop scheduler"):
        cron_scheduler.run_scheduler()
    assert Queue("misc", connection=connection).count == 101
    assert connection.zscore(NEXT_KEY, "source-001") == 999.0
