# pyright: reportMissingParameterType=false

from datetime import UTC, datetime, timedelta
from typing import cast

import pytest
from fakeredis import FakeRedis
from models.file_transfer import FileTransfer, transfer_result
from models.task import TaskResult
from rq.job import Job
from rq.timeouts import JobTimeoutException

from worker import rq_failure_bridge


class DummyJob:
    def __init__(self, job_id="job-1", meta=None, func_name="worker.collectors.collector_tasks.collector_task"):
        self.id = job_id
        self.meta = {} if meta is None else meta
        self.func_name = func_name
        self.started_at = datetime(2026, 1, 1, tzinfo=UTC)


def test_timeout_exception_persists_synthetic_failure(monkeypatch):
    captured = {}

    class FakeCoreApi:
        def api_get(self, url):
            captured["read_url"] = url

        def save_task_result(self, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return True

    monkeypatch.setattr(rq_failure_bridge, "CoreApi", FakeCoreApi)

    job = cast(
        Job,
        DummyJob(
            meta={
                "task": "collector_task",
                "user_id": "user-1",
                "name": "Collect source",
                "worker_id": "source-1",
                "worker_type": "rss_collector",
            }
        ),
    )

    result = rq_failure_bridge.rq_failure_exception_handler(
        job,
        JobTimeoutException,
        JobTimeoutException("API_KEY=secret-host.example"),
        None,
    )

    assert result is True
    assert captured["read_url"] == "/tasks/job-1"
    assert captured["args"] == ("job-1", "collector_task", "FAILURE")
    assert captured["kwargs"]["user_id"] == "user-1"
    assert captured["kwargs"]["name"] == "Collect source"
    assert captured["kwargs"]["worker_id"] == "source-1"
    assert captured["kwargs"]["worker_type"] == "rss_collector"
    assert isinstance(captured["kwargs"]["result"], TaskResult)
    assert captured["kwargs"]["result"].model_dump(mode="json", exclude_none=False) == {
        "message": "Background job exceeded its execution timeout",
        "reason": "job_timeout",
        "retryable": True,
        "data": {"exception_type": "JobTimeoutException"},
    }


def test_generic_exception_persists_synthetic_failure(monkeypatch):
    captured = {}

    class FakeCoreApi:
        def api_get(self, url):
            return None

        def save_task_result(self, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return True

    monkeypatch.setattr(rq_failure_bridge, "CoreApi", FakeCoreApi)

    job = cast(Job, DummyJob(meta={"task": "presenter_task", "worker_id": "product-1", "worker_type": "pdf_presenter"}))

    rq_failure_bridge.rq_failure_exception_handler(
        job,
        RuntimeError,
        RuntimeError("API_KEY=secret-host.example"),
        None,
    )

    assert captured["args"] == ("job-1", "presenter_task", "FAILURE")
    assert captured["kwargs"]["result"].reason == "job_failed"
    assert captured["kwargs"]["result"].retryable is False
    assert captured["kwargs"]["result"].message == "Background job failed"
    assert "secret-host" not in str(captured["kwargs"]["result"].model_dump())


def test_killed_work_horse_persists_synthetic_failure(monkeypatch):
    captured = {}

    class FakeCoreApi:
        def api_get(self, url):
            return {"status": "PREVIEW", "last_run": "2025-12-31T23:59:59"}

        def save_task_result(self, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return True

    monkeypatch.setattr(rq_failure_bridge, "CoreApi", FakeCoreApi)

    job = cast(Job, DummyJob(meta={"task": "collector_preview", "worker_id": "source-1", "worker_type": "rss_collector"}))

    rq_failure_bridge.rq_work_horse_killed_handler(job, 111, 9, None)

    assert captured["args"] == ("job-1", "collector_preview", "FAILURE")
    assert isinstance(captured["kwargs"]["result"], TaskResult)
    assert captured["kwargs"]["result"].model_dump(mode="json", exclude_none=False) == {
        "message": "Worker process ended before the job completed",
        "reason": "work_horse_killed",
        "retryable": True,
        "data": {"retpid": 111, "ret_val": 9},
    }

    redis = FakeRedis()
    upload = FileTransfer.begin(redis, "user-1", "story_import", 1024, 2, 60, expected=2)
    upload.append(redis, 0, b"[]").finish(redis)
    transfer = Job(id=upload.id, connection=redis)
    transfer.meta = {"task": "story_import", "name": "Import stories", "user_id": "user-1", "transfer_ttl": 60}
    transfer.started_at = datetime.now(UTC)
    rq_failure_bridge.rq_work_horse_killed_handler(transfer, 111, 9, None)
    result = transfer_result(transfer.connection, "user-1", transfer.id)
    assert result and result.result.reason == "work_horse_killed" and result.result.retryable
    assert not list(FileTransfer.active(redis))
    assert rq_failure_bridge._has_terminal_task_result(transfer)
    transfer.started_at = result.last_run.replace(tzinfo=UTC) + timedelta(seconds=1)
    assert not rq_failure_bridge._has_terminal_task_result(transfer)


@pytest.mark.parametrize("status", ["FAILURE", "WARNING"])
def test_bridge_skips_when_terminal_task_result_exists(monkeypatch, status):
    job = DummyJob(meta={"task": "collector_task"})

    class FakeCoreApi:
        def api_get(self, url):
            return {"status": status, "last_run": (job.started_at + timedelta(seconds=1)).replace(tzinfo=None).isoformat()}

        def save_task_result(self, *args, **kwargs):
            raise AssertionError("save_task_result should not be called")

    monkeypatch.setattr(rq_failure_bridge, "CoreApi", FakeCoreApi)

    assert rq_failure_bridge.rq_failure_exception_handler(cast(Job, job), RuntimeError, RuntimeError("boom"), None) is True


def test_bridge_persists_failure_when_terminal_probe_raises(monkeypatch):
    captured = {}

    class FakeCoreApi:
        def api_get(self, url):
            raise RuntimeError("probe failed")

        def save_task_result(self, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return True

    monkeypatch.setattr(rq_failure_bridge, "CoreApi", FakeCoreApi)

    job = cast(Job, DummyJob(meta={"task": "collector_task"}))

    assert rq_failure_bridge.rq_failure_exception_handler(job, RuntimeError, RuntimeError("boom"), None) is True
    assert captured["args"] == ("job-1", "collector_task", "FAILURE")
    assert captured["kwargs"]["result"].reason == "job_failed"


def test_bridge_uses_func_name_fallback_when_meta_task_missing(monkeypatch):
    captured = {}

    class FakeCoreApi:
        def api_get(self, url):
            return None

        def save_task_result(self, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return True

    monkeypatch.setattr(rq_failure_bridge, "CoreApi", FakeCoreApi)

    job = cast(Job, DummyJob(meta={"worker_id": "source-1", "worker_type": "rss_collector"}))

    rq_failure_bridge.rq_failure_exception_handler(job, RuntimeError, RuntimeError("boom"), None)

    assert captured["args"] == ("job-1", "collector_task", "FAILURE")


def test_bridge_normalizes_meta_strings_and_fetch_single_news_item_fallback(monkeypatch):
    captured = {}

    class FakeCoreApi:
        def api_get(self, url):
            return None

        def save_task_result(self, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return True

    monkeypatch.setattr(rq_failure_bridge, "CoreApi", FakeCoreApi)

    job = cast(
        Job,
        DummyJob(
            meta={"task": "   ", "user_id": " user-1 ", "worker_id": " source-1 ", "worker_type": "   "},
            func_name="worker.collectors.collector_tasks.fetch_single_news_item",
        ),
    )

    rq_failure_bridge.rq_failure_exception_handler(job, RuntimeError, RuntimeError("boom"), None)

    assert captured["args"] == ("job-1", "collector_task", "FAILURE")
    assert captured["kwargs"]["user_id"] == "user-1"
    assert captured["kwargs"]["worker_id"] == "source-1"
    assert captured["kwargs"]["worker_type"] is None
