import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import DEFAULT, Mock, call

import pytest
from models.queue_suspension import read_queue_state, write_queue_state
from models.scheduler import ScheduledJob
from redis.exceptions import AuthenticationError, AuthorizationError, BusyLoadingError, ConnectionError, TimeoutError
from rq.executions import Execution
from rq.job import JobStatus
from rq.registry import ScheduledJobRegistry

from core.managers.queue_manager import COLLECTOR_REGISTRY_WITNESS, QueueManager
from core.managers.realtime_publisher import realtime_publisher
from core.model.bot import Bot
from core.model.osint_source import OSINTSource
from core.model.settings import Settings
from tests.application.support.builders import create_osint_source


def test_collector_stop_persists_across_queue_recovery_and_requires_explicit_resume(
    app, client, session, redis_client, auth_header, auth_header_user_permissions, fake_source, monkeypatch
):
    control = "/api/settings/collectors"
    sources = "/api/config/osint-sources"
    manager = app.extensions["rq"]
    queue = manager.get_queue("collectors")
    collect = f"{sources}/{fake_source}/collect"
    assert client.post(collect, headers=auth_header).status_code == 200
    pending = queue.jobs[0]
    redis_client.set(COLLECTOR_REGISTRY_WITNESS, "1")
    publication = Mock(return_value=True)
    monkeypatch.setattr(realtime_publisher, "publish", publication)
    for action in ("stop", "resume", "confirm-interruption"):
        assert client.post(f"{control}/{action}", headers=auth_header_user_permissions).status_code == 403
    with monkeypatch.context() as offline:
        offline.setattr(redis_client.connection_pool.connection_kwargs["server"], "connected", False)
        assert client.post(f"{control}/stop", headers=auth_header).status_code == 202
        assert client.get(f"{control}?progress=true", headers=auth_header_user_permissions).json["job_count"] is None
        assert client.post(f"{control}/resume", headers=auth_header).status_code == 409
    assert manager.restore_runtime_state()
    assert read_queue_state(redis_client, "collectors").stopped
    assert client.post(f"{control}/stop", headers=auth_header).status_code == 200
    assert client.get(f"{control}?progress=true", headers=auth_header).json["job_count"] == 0
    assert client.patch("/api/settings/settings", headers=auth_header, json={"settings": {"collector_state": {}}}).status_code == 400
    preview = f"{sources}/{fake_source}/preview"
    for url in (f"{sources}/collect", collect, preview):
        assert client.post(url, headers=auth_header).status_code == 409
    assert client.get(preview, headers=auth_header).status_code == 409
    registry = queue.started_job_registry.key
    redis_client.zadd(registry, {"job:execution": "+inf"})
    assert client.post(f"{control}/resume", headers=auth_header).status_code == 409
    redis_client.zrem(registry, "job:execution")
    write_gate = manager.set_queue_state
    with monkeypatch.context() as interrupted:
        interrupted.setattr(manager, "set_queue_state", lambda queue, state: write_gate(queue, state) if state is None else False)
        response = client.post(f"{control}/resume", headers=auth_header)
        assert response.status_code == 202 and "Resume saved" in response.json["message"]
    assert read_queue_state(redis_client, "collectors") is None
    committed = client.get(control, headers=auth_header).json
    assert committed["stopped"] is False and committed["resumed_at"] > 0
    assert client.post(f"{control}/resume", headers=auth_header).status_code == 200
    assert read_queue_state(redis_client, "collectors").resumed_at == committed["resumed_at"]
    assert publication.call_args_list.count(call("global:events", "collectors.changed", "updated")) == 2

    assert client.post(collect, headers=auth_header).status_code == 200
    fresh, old = queue.jobs
    assert old.id == pending.id and fresh.id != old.id
    assert fresh.meta["collector_resumed_at"] > old.meta["collector_resumed_at"]


def test_collector_status_requires_settings_row(client, session, auth_header):
    entry = Settings.get_settings_entry()
    entry.settings = {key: value for key, value in entry.settings.items() if key != "collector_state"}
    session.flush()
    control = "/api/settings/collectors"
    assert client.get(control, headers=auth_header).json == {"stopped": False, "resumed_at": 0}
    session.delete(entry)
    session.flush()
    response = client.get(control, headers=auth_header)
    assert response.status_code == 503
    assert response.json == {"error": "Collector status unavailable."}


def test_redis_loss_while_collector_is_running(client, session, redis_client, auth_header, monkeypatch):
    manager = client.application.extensions["rq"]
    queue = manager.get_queue("collectors")
    control = "/api/settings/collectors"
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb") as source, os.fdopen(writer, "wb", buffering=0) as release, ThreadPoolExecutor(1) as pool:
        job = queue.enqueue(os.read, source.fileno(), 1)
        with redis_client.pipeline() as pipe:
            execution = Execution.create(job, 60, pipe)
            pipe.execute()
        running = pool.submit(job.perform)
        try:
            assert redis_client.zcard(queue.started_job_registry.key) == 1
            with monkeypatch.context() as offline:
                offline.setattr(redis_client.connection_pool.connection_kwargs["server"], "connected", False)
                assert client.post(f"{control}/stop", headers=auth_header).status_code == 202
            redis_client.flushall()
            assert manager.restore_runtime_state()
            with redis_client.pipeline() as pipe:
                execution.heartbeat(queue.started_job_registry, 60, pipe)
                pipe.execute()
            assert redis_client.zcard(queue.started_job_registry.key) == 0
            assert not running.done()
            assert client.get(control + "?progress=true", headers=auth_header).json["job_count"] is None
            assert client.post(f"{control}/stop", headers=auth_header).status_code == 202
            assert client.post(f"{control}/resume", headers=auth_header).status_code == 409
        finally:
            release.write(b"x")
        assert running.result(timeout=5) == b"x"
    assert client.post(f"{control}/confirm-interruption", headers=auth_header).status_code == 200
    assert client.get(control + "?progress=true", headers=auth_header).json["stopped"] is True
    assert client.post(f"{control}/resume", headers=auth_header).status_code == 200


def test_stop_blocks_collect_all_already_entering_the_queue(app, client, session, redis_client, auth_header, fake_source, monkeypatch):
    queue = app.extensions["rq"].get_queue("collectors")
    enqueue = queue.enqueue

    second = create_osint_source(rank=0)
    monkeypatch.setattr(OSINTSource, "get_all_for_collector", lambda: [OSINTSource.get(fake_source), second])
    redis_client.set(COLLECTOR_REGISTRY_WITNESS, "1")

    def stop_before_commit(*args, **kwargs):
        job = enqueue(*args, **kwargs)
        if args[1] == second.id:
            assert client.post("/api/settings/collectors/stop", headers=auth_header).status_code == 200
        return job

    monkeypatch.setattr(queue, "enqueue", stop_before_commit)
    response = client.post("/api/config/osint-sources/collect", headers=auth_header)
    assert response.status_code == 409 and "Queued 1 of 2 sources" in response.json["error"]
    assert [job.args[0] for job in queue.jobs] == [fake_source]


def test_source_preview_reuses_pending_job_and_preserves_last_result(
    app, client, redis_client, auth_header, api_header, fake_source, monkeypatch
):
    preview = f"/api/config/osint-sources/{fake_source}/preview"
    queue = app.extensions["rq"].get_queue("collectors")
    enqueue = queue.enqueue
    admissions = Barrier(2, timeout=10)
    write_queue_state(redis_client, queue.name, Settings.get_collector_state())

    def enqueue_together(*args, **kwargs):
        admissions.wait()
        return enqueue(*args, **kwargs)

    def request_preview():
        with app.test_client() as requester:
            return requester.post(preview, headers=auth_header)

    with monkeypatch.context() as race, ThreadPoolExecutor(2) as pool:
        race.setattr(queue, "enqueue", enqueue_together)
        requests = [pool.submit(request_preview) for _ in range(2)]
        responses = [request.result() for request in requests]
    assert sorted(response.status_code for response in responses) == [201, 202]
    job_id = responses[0].json["id"]
    assert responses[1].json["id"] == job_id and queue.job_ids.count(job_id) == 1
    pending = client.get(preview, headers=auth_header)
    assert pending.status_code == 202
    assert pending.json == {"id": job_id, "status": "QUEUED", "worker_id": fake_source}

    job = client.application.extensions["rq"].get_queue("collectors").fetch_job(job_id)
    job.set_status(JobStatus.STARTED)
    failure = {"message": "private signed feed URL", "reason": "work_horse_killed"}
    result = {"id": job_id, "task": "collector_preview", "status": "FAILURE", "result": failure}
    assert client.post("/api/tasks", headers=api_header, json=result).status_code == 200
    assert client.get(preview, headers=auth_header).status_code == 200
    job.set_status(JobStatus.FAILED)
    with monkeypatch.context() as offline:
        offline.setattr(redis_client.connection_pool.connection_kwargs["server"], "connected", False)
        assert client.post(preview, headers=auth_header).status_code == 503
        saved = client.get(preview, headers=auth_header)
        assert saved.status_code == 200
        assert saved.json["status"] == "FAILURE"
        assert "private signed feed URL" not in saved.text
        assert saved.json["result"]["reason"] == failure["reason"]

    assert client.post(preview, headers=auth_header).status_code == 201
    assert client.get(preview, headers=auth_header).status_code == 202

    # A retrigger keeps the last result readable if its replacement is interrupted.
    redis_client.set(COLLECTOR_REGISTRY_WITNESS, "1")
    assert client.post("/api/settings/collectors/stop", headers=auth_header).status_code == 200
    try:
        completed = client.get(preview, headers=auth_header)
        assert completed.status_code == 200
        assert completed.json["result"]["reason"] == failure["reason"]
    finally:
        assert client.post("/api/settings/collectors/resume", headers=auth_header).status_code == 200


def test_editing_source_excludes_inflight_preview(client, session, redis_client, auth_header, api_header, fake_source):
    source = f"/api/config/osint-sources/{fake_source}"
    preview = f"{source}/preview"
    control = "/api/settings/collectors"
    old_id = client.post(preview, headers=auth_header).json["id"]
    queue = client.application.extensions["rq"].get_queue("collectors")
    # RQ claims the job before the worker records STARTED.
    claimed = queue.dequeue_any([queue], timeout=None, connection=redis_client)
    assert claimed and claimed[0].id == old_id
    assert client.patch(source, headers=auth_header, json={"parameters": {"FEED_URL": "https://example.org/new.xml"}}).status_code == 200
    assert queue.fetch_job(old_id) is not None
    current = client.post(preview, headers=auth_header)
    assert current.status_code == 201 and current.json["id"] != old_id
    result = {"task": "collector_preview", "worker_id": fake_source, "status": "PREVIEW"}
    redis_client.set(COLLECTOR_REGISTRY_WITNESS, "1")
    assert client.post(f"{control}/stop", headers=auth_header).status_code == 200
    try:
        assert (
            client.post("/api/tasks", headers=api_header, json={**result, "id": old_id, "result": {"message": "Old feed"}}).status_code == 200
        )
        assert client.get(preview, headers=auth_header).status_code == 409
        result.update(id=current.json["id"], result={"message": "New feed"})
        assert client.post("/api/tasks", headers=api_header, json=result).status_code == 200
        saved = client.get(preview, headers=auth_header)
        assert saved.status_code == 200 and saved.json["result"]["message"] == "New feed"
    finally:
        client.post(f"{control}/resume", headers=auth_header)


def test_preview_isolated_by_source_key(client, session, redis_client, auth_header):
    from core.model.task import Task

    source = create_osint_source(rank=0, source_id="feed")
    other = create_osint_source(rank=1, source_id="feed--east")
    saved_id = f"source_preview_{other.key}--00000000000000000001"
    Task.add_or_update(
        {"id": saved_id, "task": "collector_preview", "status": "PREVIEW", "result": {"message": "Preview for source feed--east collected"}}
    )
    preview = "/api/config/osint-sources/feed/preview"
    control = "/api/settings/collectors"
    redis_client.set(COLLECTOR_REGISTRY_WITNESS, "1")
    assert client.post(control + "/stop", headers=auth_header).status_code == 200
    assert client.get(preview, headers=auth_header).status_code == 409
    assert client.get(preview.replace("feed/", "feed--east/"), headers=auth_header).json["job_id"] == saved_id
    assert client.post(control + "/resume", headers=auth_header).status_code == 200
    started = client.post(preview, headers=auth_header)
    assert started.status_code == 201 and source.id in started.json["id"]
    assert Task.get_by_job_id(saved_id) is not None


def test_get_scheduled_jobs_includes_cleanup_cron(app, redis_client, monkeypatch):
    monkeypatch.setattr(OSINTSource, "get_enabled_schedule_entries", classmethod(lambda cls: []))
    monkeypatch.setattr(Bot, "get_enabled_schedule_entries", classmethod(lambda cls: []))

    queue_manager = app.extensions["rq"]
    queue = queue_manager.get_queue("bots")
    queued = queue.enqueue("worker.bots.bot_tasks.bot_task")
    scheduled = queue.enqueue_at(datetime.now(UTC) + timedelta(minutes=1), "worker.bots.bot_tasks.bot_task")
    presenters = queue_manager.get_queue("presenters")
    presenter = presenters.enqueue("worker.presenters.presenter_tasks.presenter_task")
    publishers = queue_manager.get_queue("publishers")
    publisher = publishers.enqueue("worker.publishers.publisher_tasks.publisher_task", depends_on=presenter, meta={"user_id": "test-owner"})

    # Commit dependency release without draining the ready registry, as after an interrupted worker.
    presenters.remove(presenter)
    presenter.set_status(JobStatus.FINISHED)

    with app.app_context():
        pending_count = queue_manager.get_scheduled_job_count()
        assert presenters.move_dependents_to_ready(presenter) == {"publishers": [publisher.id]}
        schedules, status = QueueManager.get_scheduled_jobs(queue_manager, {})
        assert queue_manager.get_scheduled_job_count() == pending_count
        assert [(job["id"], job["status"]) for job in queue_manager.get_user_live_tasks("test-owner")] == [(publisher.id, "QUEUED")]

    assert publisher.get_status() == JobStatus.READY_TO_ENQUEUE

    assert status == 200
    items = schedules.get("items", [])
    cleanup_jobs = {job.get("id"): job for job in items if job.get("id") in {"cleanup_token_blacklist", "cleanup_task_history"}}
    assert cleanup_jobs.keys() == {"cleanup_token_blacklist", "cleanup_task_history"}

    token_cleanup_job = cleanup_jobs["cleanup_token_blacklist"]
    assert token_cleanup_job.get("queue") == "misc"
    assert token_cleanup_job.get("schedule") == "0 2 * * *"
    assert token_cleanup_job.get("type") == "cron"
    assert isinstance(token_cleanup_job.get("next_run_time"), str)

    history_cleanup_job = cleanup_jobs["cleanup_task_history"]
    assert history_cleanup_job.get("queue") == "misc"
    assert history_cleanup_job.get("schedule") == "0 3 * * *"
    assert history_cleanup_job.get("type") == "cron"
    assert isinstance(history_cleanup_job.get("next_run_time"), str)

    assert {queued.id, scheduled.id, publisher.id} <= {job["id"] for job in items}
    get_scheduled_time = ScheduledJobRegistry.get_scheduled_time

    def promote_before_read(registry, job_id):
        redis_client.zrem(registry.key, job_id)
        return get_scheduled_time(registry, job_id)

    monkeypatch.setattr(ScheduledJobRegistry, "get_scheduled_time", promote_before_read)
    with app.app_context():
        schedules, status = queue_manager.get_scheduled_jobs({})
    assert status == 200
    remaining_ids = {job["id"] for job in schedules["items"]}
    assert {queued.id, *cleanup_jobs} <= remaining_ids
    assert scheduled.id not in remaining_ids


def test_annotate_jobs_does_not_mark_late_cron_runs_as_missed():
    fixed_now = datetime(2025, 12, 12, 12, 40, tzinfo=UTC)

    job = {
        "type": "cron",
        "last_run": datetime(2025, 12, 11, 15, 51, 7),
        "previous_run_time": datetime(2025, 12, 12, 8, 0, 0),
        "next_run_time": datetime(2025, 12, 12, 16, 0, 0),
    }

    annotated_job = ScheduledJob.model_validate(job).model_dump(context={"now": fixed_now.replace(tzinfo=None)})

    assert annotated_job["status_badge"]["variant"] == "ghost"
    assert annotated_job["status_badge"]["label"] == "Pending"
    assert annotated_job["last_run_display"] == "2025-12-11 15:51:07 UTC"
    assert annotated_job["next_run_display"] == "2025-12-12 16:00:00 UTC"


def test_annotate_jobs_does_not_mark_future_slot():
    fixed_now = datetime(2025, 12, 12, 7, 59, tzinfo=UTC)

    job = {
        "type": "cron",
        "last_run": datetime(2025, 12, 11, 15, 51, 7),
        "previous_run_time": datetime(2025, 12, 12, 8, 0, 0),
        "next_run_time": datetime(2025, 12, 12, 16, 0, 0),
    }

    annotated_job = ScheduledJob.model_validate(job).model_dump(context={"now": fixed_now.replace(tzinfo=None)})

    assert annotated_job["status_badge"]["variant"] == "ghost"
    assert annotated_job["status_badge"]["label"] == "Pending"


def test_annotate_jobs_pending_first_run():
    fixed_now = datetime(2025, 12, 12, 7, 59, tzinfo=UTC)

    job = {
        "type": "cron",
        "last_run": None,
        "previous_run_time": datetime(2025, 12, 12, 8, 0, 0),
        "next_run_time": datetime(2025, 12, 12, 16, 0, 0),
    }

    annotated_job = ScheduledJob.model_validate(job).model_dump(context={"now": fixed_now.replace(tzinfo=None)})

    assert annotated_job["status_badge"]["variant"] == "ghost"
    assert annotated_job["status_badge"]["label"] == "Pending first run"
    assert not annotated_job["is_overdue"]
    assert annotated_job["last_run_display"] is None
    assert annotated_job["next_run_display"] == "2025-12-12 16:00:00 UTC"


def test_annotate_jobs_ignores_many_missed_cron_slots():
    fixed_now = datetime(2026, 4, 29, 10, 34, 4, tzinfo=UTC)

    job = {
        "type": "cron",
        "schedule": "* * * * *",
        "last_run": datetime(2026, 4, 29, 10, 23, 19),
        "previous_run_time": datetime(2026, 4, 29, 10, 34, 0),
        "next_run_time": datetime(2026, 4, 29, 10, 35, 0),
    }

    annotated_job = ScheduledJob.model_validate(job).model_dump(context={"now": fixed_now.replace(tzinfo=None)})

    assert annotated_job["status_badge"]["variant"] == "ghost"
    assert annotated_job["status_badge"]["label"] == "Pending"
    assert annotated_job["is_overdue"] is False


def test_annotate_jobs_normalizes_aware_timestamps_to_utc():
    fixed_now = datetime(2025, 12, 12, 12, 40, tzinfo=UTC)

    plus_two = timezone(timedelta(hours=2))
    job = {
        "type": "scheduled",
        "last_run": datetime(2025, 12, 12, 14, 30, 0, tzinfo=plus_two),
        "next_run_time": datetime(2025, 12, 12, 14, 45, 0, tzinfo=plus_two),
    }

    annotated_job = ScheduledJob.model_validate(job).model_dump(context={"now": fixed_now.replace(tzinfo=None)})

    assert annotated_job["last_run"] == datetime(2025, 12, 12, 12, 30, 0)
    assert annotated_job["next_run_time"] == datetime(2025, 12, 12, 12, 45, 0)
    assert annotated_job["last_run_display"] == "2025-12-12 12:30:00 UTC"
    assert annotated_job["next_run_display"] == "2025-12-12 12:45:00 UTC"
    assert annotated_job["next_run_relative"] == "in 5m"


@pytest.mark.parametrize("startup_errors", [[], [ConnectionError, TimeoutError, BusyLoadingError, ConnectionError]])
def test_core_startup_waits_for_redis_readiness(redis_client, monkeypatch, caplog, startup_errors):
    from core import create_app
    from core.config import Config
    from core.managers import queue_manager

    monkeypatch.setattr(Config, "QUEUE_ENABLED", True)
    monkeypatch.setattr(queue_manager, "queue_manager", queue_manager.queue_manager)
    connect = Mock(return_value=redis_client)
    monkeypatch.setattr("redis.Redis.from_url", connect)
    ping = Mock(wraps=redis_client.ping, side_effect=[error("Redis not ready") for error in startup_errors] + [DEFAULT])
    monkeypatch.setattr(redis_client, "ping", ping)
    sleep = Mock()
    monkeypatch.setattr(queue_manager.time, "sleep", sleep)

    with caplog.at_level(logging.WARNING):
        ready_app = create_app(initial_setup=False)

    manager = ready_app.extensions["rq"]
    connect.assert_called_once()
    assert ping.call_count == len(startup_errors) + 1
    assert sleep.call_args_list == [call(delay) for delay in range(1, len(startup_errors) + 1)]
    for attempt in range(1, len(startup_errors) + 1):
        assert f"Redis connection attempt {attempt}/5 failed; retrying in {attempt} seconds." in caplog.text
    with ready_app.app_context():
        for queue_name in manager.queue_names:
            job = manager.enqueue_task(queue_name, "gather_word_list", "test")
            assert job
            assert job.id in manager.get_queue(queue_name).job_ids


@pytest.mark.parametrize("error_type", [AuthenticationError, AuthorizationError])
def test_core_startup_rejects_permanent_redis_errors(redis_client, monkeypatch, error_type):
    from core import create_app
    from core.config import Config
    from core.managers import queue_manager

    monkeypatch.setattr(Config, "QUEUE_ENABLED", True)
    monkeypatch.setattr("redis.Redis.from_url", Mock(return_value=redis_client))
    ping = Mock(side_effect=error_type("Invalid Redis configuration"))
    monkeypatch.setattr(redis_client, "ping", ping)
    sleep = Mock()
    monkeypatch.setattr(queue_manager.time, "sleep", sleep)

    with pytest.raises(error_type):
        create_app(initial_setup=False)

    ping.assert_called_once()
    sleep.assert_not_called()


@pytest.mark.parametrize("queue_enabled", [False, True])
def test_core_startup_without_redis_requires_explicit_queue_disable(
    app, auth_header, redis_client, monkeypatch, queue_enabled, cleanup_connector
):
    from core import create_app
    from core.config import Config
    from core.managers import queue_manager
    from core.service.cache_invalidation import FrontendCacheInvalidationService

    monkeypatch.setattr(Config, "QUEUE_ENABLED", queue_enabled)
    monkeypatch.setattr(Config, "CACHE_ENABLED", True)
    monkeypatch.setattr(Config, "CACHE_REDIS_URL", None)
    monkeypatch.setattr(queue_manager, "queue_manager", queue_manager.queue_manager)
    connect = Mock(return_value=redis_client)
    monkeypatch.setattr("redis.Redis.from_url", connect)
    connection_error = ConnectionError("Redis unavailable")
    ping = Mock(side_effect=connection_error)
    monkeypatch.setattr(redis_client, "ping", ping)
    sleep = Mock()
    monkeypatch.setattr(queue_manager.time, "sleep", sleep)

    if queue_enabled:
        with pytest.raises(RuntimeError, match="Could not connect to Redis after 5 attempts.") as exc_info:
            create_app(initial_setup=False)
        assert exc_info.value.__cause__ is connection_error
        connect.assert_called_once()
        assert ping.call_count == 5
        assert sleep.call_args_list == [call(1), call(2), call(3), call(4)]
        return

    disabled_app = create_app(initial_setup=False)
    manager = disabled_app.extensions["rq"]
    manager.post_init()
    assert manager.redis is None
    assert manager.enqueue_task("misc", "gather_word_list", "test") is False
    assert manager.get_scheduled_job("missing")[1] == 503
    assert FrontendCacheInvalidationService()._get_client() is None

    client = disabled_app.test_client()
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json["services"]["broker"] == "n/a"
    assert response.json["services"]["workers"] == "n/a"
    response = client.post("/api/config/word-lists/gather/test", headers=auth_header)
    assert response.status_code == 503
    assert response.json == {"error": "Queue is disabled"}
    for path in (
        "/api/config/osint-sources/missing/collect",
        "/api/config/osint-sources/missing/preview",
        "/api/config/bots/missing/execute",
        f"/api/config/connectors/{cleanup_connector['id']}/pull",
    ):
        response = client.post(path, headers=auth_header)
        assert response.status_code == 503
        assert response.json == {"error": "Queue is disabled"}
    response = client.post(
        "/api/assess/news-items/fetch",
        json={"parameters": {"WEB_URL": "https://example.com/story"}},
        headers=auth_header,
    )
    assert response.status_code == 503
    assert response.json == {"error": "Queue is disabled"}
    assert manager.execute_bot_task("invalid.id") == ({"error": "Queue is disabled"}, 503)
    assert manager.collect_osint_sources("missing") == ({"error": "Queue is disabled"}, 503)
    assert manager.post_collection_bots("missing", story_ids=[]) == ({"error": "Queue is disabled"}, 503)
    assert manager.schedule_bot_dependents("missing") == ({"error": "Queue is disabled"}, 503)

    with disabled_app.app_context():
        from core.managers.db_manager import db
        from core.model.osint_source import OSINTSource, OSINTSourceGroup

        curated_list = OSINTSource.get_curated_catalog().lists[0]
        source_ids = set(db.session.scalars(db.select(OSINTSource.id)))
        group_ids = set(db.session.scalars(db.select(OSINTSourceGroup.id)))
        try:
            response = client.post(
                "/api/config/curated-osint-source-lists",
                json={"list_names": [curated_list.name]},
                headers=auth_header,
            )
            assert response.status_code == 200
            group = db.session.execute(db.select(OSINTSourceGroup).filter_by(name=curated_list.name)).scalar_one()
            assert {source.name for source in group.osint_sources} == set(curated_list.sources)
        finally:
            for source in db.session.scalars(db.select(OSINTSource).where(OSINTSource.id.not_in(source_ids))):
                db.session.delete(source)
            for group in db.session.scalars(db.select(OSINTSourceGroup).where(OSINTSourceGroup.id.not_in(group_ids))):
                db.session.delete(group)
            db.session.commit()
    connect.assert_not_called()
    ping.assert_not_called()
    sleep.assert_not_called()


def test_hrag_indexing_schedule_settings(app, client, auth_header, admin_user, redis_client, monkeypatch, session):
    from core.config import Config
    from core.model.settings import Settings

    monkeypatch.setattr(Config, "HRAG_ENABLED", True)
    manager = app.extensions["rq"]
    settings_url = "/api/settings/settings"
    with app.app_context():
        assert Settings.with_defaults({})["hrag_index_interval_minutes"] == 60
        assert manager.restore_runtime_state()
    spec = json.loads(redis_client.hget("rq:cron:def", "hrag_reconcile"))
    assert spec["interval"] == 3600 and spec.get("cron") is None
    assert all(job.func_name != "worker.hrag.reconcile_index" for job in manager.get_queue("misc").jobs)

    with monkeypatch.context() as unavailable:
        unavailable.setattr(manager, "register_cron_job", lambda spec: False)
        response = client.patch(settings_url, json={"settings": {"hrag_index_interval_minutes": "90"}}, headers=auth_header)
        assert response.status_code == 503 and response.json["saved"]
        assert client.get(settings_url, headers=auth_header).json["items"][0]["settings"]["hrag_index_interval_minutes"] == 90
    response = client.patch(settings_url, json={"settings": {"hrag_index_interval_minutes": "90"}}, headers=auth_header)
    assert response.status_code == 200
    assert response.json["settings"]["hrag_index_interval_minutes"] == 90
    assert json.loads(redis_client.hget("rq:cron:def", "hrag_reconcile"))["interval"] == 5400
    with app.app_context():
        recovery, status = manager.get_cron_job_configs()
        assert status == 200
        assert next(job for job in recovery["cron_jobs"] if job["task_id"] == "hrag_reconcile")["interval"] == 5400
        schedules, status = manager.get_scheduled_jobs({"limit": 100})
        assert status == 200
        hrag_schedule = next(job for job in schedules["items"] if job["id"] == "hrag_reconcile")
        assert hrag_schedule["schedule"] == "Every 90 minutes"
        assert hrag_schedule["next_run_time"] is not None

    next_run = redis_client.zscore("rq:cron:next", "hrag_reconcile")
    response = client.patch(
        settings_url, json={"settings": {"hrag_index_interval_minutes": "90", "hrag_chunk_size": 2500}}, headers=auth_header
    )
    assert response.status_code == 200
    assert redis_client.zscore("rq:cron:next", "hrag_reconcile") == next_run
    assert all(job.func_name != "worker.hrag.reconcile_index" for job in manager.get_queue("misc").jobs)

    response = client.patch(settings_url, json={"settings": {"hrag_index_interval_minutes": -1}}, headers=auth_header)
    assert response.status_code == 400
    assert json.loads(redis_client.hget("rq:cron:def", "hrag_reconcile"))["interval"] == 5400
    response = client.patch(settings_url, json={"settings": {"hrag_index_interval_minutes": "0"}}, headers=auth_header)
    assert response.status_code == 200
    assert not redis_client.hexists("rq:cron:def", "hrag_reconcile")
    assert redis_client.zscore("rq:cron:next", "hrag_reconcile") is None
    with app.app_context():
        assert manager.restore_runtime_state()
        assert "hrag_reconcile" not in manager._get_managed_cron_specs()
    assert not redis_client.hexists("rq:cron:def", "hrag_reconcile")
    assert all(job.func_name != "worker.hrag.reconcile_index" for job in manager.get_queue("misc").jobs)
    response = client.post("/api/settings/hrag", json={"action": "backfill"}, headers=auth_header)
    assert response.status_code == 202
    (manual,) = [job for job in manager.get_queue("misc").jobs if job.func_name == "worker.hrag.reconcile_index"]
    assert manual.meta["user_id"] == admin_user.id

    monkeypatch.setattr(Config, "HRAG_ENABLED", False)
    response = client.patch(settings_url, json={"settings": {"hrag_index_interval_minutes": "60"}}, headers=auth_header)
    assert response.status_code == 200
    with app.app_context():
        assert manager.restore_runtime_state()
        recovery, _ = manager.get_cron_job_configs()
    assert not redis_client.hexists("rq:cron:def", "hrag_reconcile")
    assert all(job["task_id"] != "hrag_reconcile" for job in recovery["cron_jobs"])
    assert client.post("/api/settings/hrag", json={"action": "backfill"}, headers=auth_header).status_code == 503
