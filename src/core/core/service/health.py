from typing import Literal

from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from core.config import Config
from core.managers import queue_manager
from core.managers.db_manager import db
from core.service.endpoint_health import aggregate_status


HealthStatus = Literal["up", "down", "n/a"]


def get_health_response() -> tuple[dict[str, bool | dict[str, HealthStatus] | dict[str, bool]], int]:
    database_status = check_database()
    services: dict[str, HealthStatus] = {
        "database": database_status,
        "seed_data": check_seed_data() if database_status == "up" else "n/a",
    }
    if broker_health_applicable():
        broker_status = check_broker()
        services["broker"] = broker_status
        services["workers"] = check_workers() if broker_status == "up" else "down"
    else:
        services["broker"] = "n/a"
        services["workers"] = "n/a"

    services["worker_endpoints"] = check_endpoints() if database_status == "up" and Config.QUEUE_ENABLED else "n/a"

    healthy = all(status != "down" for status in services.values())
    return {"healthy": healthy, "services": services, "core": {"debug": Config.DEBUG}}, 200 if healthy else 503


def broker_health_applicable() -> bool:
    qm = getattr(queue_manager, "queue_manager", None)
    return Config.QUEUE_ENABLED and bool(qm and getattr(qm, "redis_url", None))


def check_database() -> HealthStatus:
    try:
        db.session.execute(text("SELECT 1"))
        return "up"
    except SQLAlchemyError:
        return "down"


def check_seed_data() -> HealthStatus:
    if check_manual_source() == "down":
        return "down"
    try:
        from core.model.product_type import ProductType

        return "up" if ProductType.get_first(db.select(ProductType)) is not None else "down"
    except SQLAlchemyError:
        return "down"


def check_manual_source() -> HealthStatus:
    try:
        from core.model.osint_source import OSINTSource

        return "up" if OSINTSource.get_by_key("manual") is not None else "down"
    except SQLAlchemyError:
        return "down"


def check_broker() -> HealthStatus:
    qm = getattr(queue_manager, "queue_manager", None)
    if not qm or not getattr(qm, "_redis", None):
        return "down"

    try:
        qm._redis.ping()
        return "up"
    except RedisError:
        return "down"


def check_workers() -> HealthStatus:
    qm = getattr(queue_manager, "queue_manager", None)
    if not qm or not getattr(qm, "_redis", None):
        return "down"

    try:
        from rq.worker import Worker

        workers = Worker.all(connection=qm._redis)
        return "up" if workers else "down"
    except (RedisError, ValueError):
        return "down"


def check_endpoints() -> HealthStatus:
    try:
        return aggregate_status()
    except (RedisError, SQLAlchemyError):
        return "down"
