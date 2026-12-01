import logging
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import DEFAULT, Mock, call

import pytest
from models.scheduler import ScheduledJob
from redis.exceptions import AuthenticationError, AuthorizationError, BusyLoadingError, ConnectionError, TimeoutError
from rq.job import JobStatus
from rq.registry import ScheduledJobRegistry

from core.managers.queue_manager import QueueManager
from core.model.bot import Bot
from core.model.osint_source import OSINTSource


def test_collector_stop_persists_across_queue_recovery_and_requires_explicit_resume(
    app, client, session, redis_client, auth_header, auth_header_user_permissions, fake_source, monkeypatch
):
    control = "/api/settings/collectors"
    sources = "/api/config/osint-sources"
    manager = app.extensions["rq"]
    queue = manager.get_queue("collectors")
    pending = queue.enqueue("worker.collectors.collector_tasks.collector_task", fake_source)
    queue.enqueue("worker.collectors.collector_tasks.collector_task", fake_source, job_id=pending.id)
    bot = manager.get_queue("bots").enqueue("worker.bots.bot_tasks.bot_task")
    assert manager.queue_job_count("collectors") == 2
    assert client.post(f"{control}/stop", headers=auth_header_user_permissions).status_code == 403
    with monkeypatch.context() as offline:
        offline.setattr(redis_client.connection_pool.connection_kwargs["server"], "connected", False)
        assert client.post(f"{control}/stop", headers=auth_header).status_code == 202
        assert client.get(control, headers=auth_header_user_permissions, query_string={"progress": "true"}).json["job_count"] is None
        assert client.post(f"{control}/resume", headers=auth_header).status_code == 409
    assert client.post(f"{control}/stop", headers=auth_header).status_code == 200
    assert queue.count == 0
    assert pending.is_canceled
    assert bot.is_queued
    redis_client.flushall()
    assert manager.restore_runtime_state()
    assert client.get(control, headers=auth_header).json["stopped"] is True
    assert client.patch("/api/settings/settings", headers=auth_header, json={"settings": {"collector_state": {}}}).status_code == 400
    preview = f"{sources}/{fake_source}/preview"
    for url in (f"{sources}/collect", f"{sources}/{fake_source}/collect", preview):
        assert client.post(url, headers=auth_header).status_code == 409
    assert client.get(preview, headers=auth_header).status_code == 409
    assert (
        client.post("/api/assess/news-items/fetch", headers=auth_header, json={"parameters": {"WEB_URL": "https://example.com"}}).status_code
        == 409
    )
    assert queue.count == 0
    assert client.post(f"{control}/resume", headers=auth_header_user_permissions).status_code == 403
    assert client.post(f"{control}/resume", headers=auth_header).status_code == 200
    resumed = client.get(control, headers=auth_header_user_permissions).json
    assert resumed["stopped"] is False
    assert resumed["resumed_at"] > 0
    assert client.post(f"{sources}/{fake_source}/collect", headers=auth_header).status_code == 200
    assert queue.jobs[0].meta["collector_resumed_at"] == resumed["resumed_at"]

    # Stop can win after Collect All has read the state but before its Redis transaction commits.
    enqueue = queue.enqueue

    def stop_before_commit(*args, **kwargs):
        job = enqueue(*args, **kwargs)
        assert client.post(f"{control}/stop", headers=auth_header).status_code == 200
        return job

    monkeypatch.setattr(queue, "enqueue", stop_before_commit)
    try:
        assert client.post(f"{sources}/collect", headers=auth_header).status_code == 409
        assert queue.count == 0
    finally:
        assert client.post(f"{control}/resume", headers=auth_header).status_code == 200


def test_source_preview_reuses_pending_job_and_keeps_saved_result_until_retrigger(
    client, redis_client, auth_header, api_header, fake_source, monkeypatch
):
    preview = f"/api/config/osint-sources/{fake_source}/preview"
    job_id = f"source_preview_{fake_source}"
    assert client.get(preview, headers=auth_header).status_code == 201
    pending = client.get(preview, headers=auth_header)
    assert pending.status_code == 202
    assert pending.json == {"id": job_id, "status": "QUEUED"}

    failure = {"message": "Worker stopped", "reason": "work_horse_killed"}
    result = {"id": job_id, "task": "collector_preview", "status": "FAILURE", "result": failure}
    assert client.post("/api/tasks", headers=api_header, json=result).status_code == 200
    with monkeypatch.context() as offline:
        offline.setattr(redis_client.connection_pool.connection_kwargs["server"], "connected", False)
        assert client.post(preview, headers=auth_header).status_code == 503
        saved = client.get(preview, headers=auth_header)
        assert saved.status_code == 200
        assert saved.json["status"] == "FAILURE"
        assert saved.json["result"]["reason"] == failure["reason"]

    assert client.post(preview, headers=auth_header).status_code == 201
    assert client.get(preview, headers=auth_header).status_code == 202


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
    assert manager.get_task("missing") == ({"error": "Queue is disabled"}, 503)
    assert manager.execute_bot_task("invalid.id") == ({"error": "Queue is disabled"}, 503)
    assert manager.collect_osint_sources("missing") == ({"error": "Queue is disabled"}, 503)
    assert manager.post_collection_bots("missing", story_ids=[]) == ({"error": "Queue is disabled"}, 503)
    assert manager.schedule_bot_dependents("missing") == ({"error": "Queue is disabled"}, 503)

    with disabled_app.app_context():
        from core.managers.db_manager import db
        from core.model.osint_source import OSINTSourceGroup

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
