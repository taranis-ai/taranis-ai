import socket
from typing import Any

import click
from redis import Redis
from rq import Worker

from worker import get_redis_connection
from worker.config import Config


CRON_LEADER_KEY = "rq:cron:leader"


def _redis_connection() -> Redis:
    return get_redis_connection(Config.REDIS_URL, Config.REDIS_PASSWORD, decode_responses=True)


def _expected_worker_queues() -> set[str]:
    return {worker_type.lower() for worker_type in Config.WORKER_TYPES}


def check_worker_health(redis_connection: Any, hostname: str | None = None) -> None:
    redis_connection.ping()

    expected_queues = _expected_worker_queues()
    for worker_key in Worker.all_keys(connection=redis_connection):
        worker_data = redis_connection.hgetall(worker_key)
        worker_queues = {queue.strip() for queue in worker_data.get("queues", "").split(",") if queue.strip()}
        if hostname is not None:
            if worker_data.get("hostname") == hostname and "death" not in worker_data and expected_queues.issubset(worker_queues):
                return
        elif worker_queues.intersection(expected_queues):
            return

    raise RuntimeError(f"no active worker found for queues: {', '.join(sorted(expected_queues))}")


def check_cron_health(redis_connection: Any) -> None:
    redis_connection.ping()

    if redis_connection.get(CRON_LEADER_KEY) is None:
        raise RuntimeError("cron leader lock is missing")


@click.command()
@click.option("--mode", type=click.Choice(("worker", "local-worker", "cron")), required=True, help="Healthcheck mode.")
def main(mode: str) -> None:
    try:
        redis_connection = _redis_connection()
        if mode == "cron":
            check_cron_health(redis_connection)
        else:
            check_worker_health(redis_connection, socket.gethostname() if mode == "local-worker" else None)
    except Exception as exc:
        click.echo(f"worker healthcheck failed: {exc}", err=True)
        raise click.exceptions.Exit(1) from exc
