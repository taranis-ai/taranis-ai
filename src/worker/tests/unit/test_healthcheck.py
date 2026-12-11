import fakeredis
import pytest
from rq import Worker

from worker import healthcheck


def test_check_worker_health_passes_when_expected_queue_exists(monkeypatch):
    monkeypatch.setattr(healthcheck.Config, "WORKER_TYPES", ["Collectors"])
    redis_connection = fakeredis.FakeRedis(decode_responses=True)
    worker = Worker(["collectors"], connection=redis_connection)
    worker.register_birth()

    healthcheck.check_worker_health(redis_connection)
    healthcheck.check_worker_health(redis_connection, worker.hostname)
    with pytest.raises(RuntimeError, match="no active worker found"):
        healthcheck.check_worker_health(redis_connection, "another-pod")

    worker.register_death()
    with pytest.raises(RuntimeError, match="no active worker found"):
        healthcheck.check_worker_health(redis_connection, worker.hostname)


def test_check_worker_health_fails_when_expected_queue_missing(monkeypatch):
    monkeypatch.setattr(healthcheck.Config, "WORKER_TYPES", ["Collectors", "Bots"])
    redis_connection = fakeredis.FakeRedis(decode_responses=True)
    worker = Worker(["bots"], connection=redis_connection)
    worker.register_birth()

    with pytest.raises(RuntimeError, match="no active worker found"):
        healthcheck.check_worker_health(redis_connection, worker.hostname)


def test_check_cron_health_passes_with_leader():
    redis_connection = fakeredis.FakeRedis(decode_responses=True)
    redis_connection.set(healthcheck.CRON_LEADER_KEY, "cron-b-1")

    healthcheck.check_cron_health(redis_connection)


def test_check_cron_health_fails_without_leader():
    with pytest.raises(RuntimeError, match="leader lock is missing"):
        healthcheck.check_cron_health(fakeredis.FakeRedis())
