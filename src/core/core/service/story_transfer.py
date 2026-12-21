"""Coordinate temporary story files. SQL access, including import commits, stays in Core."""

from codecs import BOM_UTF8
from collections.abc import Iterator
from datetime import UTC, datetime
from itertools import chain
from time import time

import ijson
from models.admin import ExportStoriesQuery
from models.file_transfer import FileTransfer, TransferError
from models.task import TaskSubmission, UserTask, UserTaskResult
from redis.exceptions import RedisError
from sqlalchemy.exc import IntegrityError
from werkzeug.exceptions import BadRequest

from core.config import Config
from core.log import logger
from core.managers import queue_manager
from core.managers.db_manager import db
from core.managers.realtime_publisher import realtime_publisher
from core.model.story import Story
from core.model.user import User
from core.service.cache_invalidation import invalidate_frontend_cache_on_success
from core.service.story import StoryService
from core.service.task_events import notify_task_change


IMPORT = "story_import"
EXPORT = "story_export"
PAGE_SIZE = 100


def connection():
    manager = queue_manager.queue_manager
    if manager.queue_action_error() or manager.redis is None:
        raise TransferError("File transfers require an available queue.", 503)
    return manager.redis


def begin(owner: str, purpose: str, expected: int | None = None, options=None) -> FileTransfer:
    return FileTransfer.begin(
        connection(), owner, purpose, Config.TRANSFER_MAX_BYTES, Config.TRANSFER_MAX_FILES, Config.TRANSFER_TTL_SECONDS, expected, options
    )


def task_name(file: FileTransfer) -> str:
    if file.purpose == IMPORT:
        return "Import stories"
    return "Export stories with metadata" if file.options["metadata"] else "Export stories"


def enqueue(file: FileTransfer, pipeline=None) -> None:
    ttl = max(1, file.expires - int(time()))
    job = queue_manager.queue_manager.enqueue_task(
        "misc",
        file.purpose,
        file.id,
        job_id=file.id,
        pipeline=pipeline,
        meta={"task": file.purpose, "name": task_name(file), "user_id": file.owner},
        ttl=ttl,
        job_timeout=ttl,
        result_ttl=ttl,
        failure_ttl=ttl,
    )
    if not job:
        raise TransferError("Could not queue file transfer.", 503)


def start_export(owner: str, filters: ExportStoriesQuery) -> FileTransfer:
    file = begin(owner, EXPORT, options=filters.model_dump(mode="json"))
    try:
        enqueue(file)
    except TransferError:
        file.delete(connection())
        raise
    return file


def finish_upload(file: FileTransfer) -> None:
    file.finish(connection(), enqueue=lambda pipe: enqueue(file, pipe))
    notify_task_change([file.owner])


def authorized_owner(file: FileTransfer, permission: str) -> User:
    owner = User.get(file.owner)
    if owner is None or permission not in owner.get_permissions():
        raise TransferError("Permission to transfer stories was revoked.", 403)
    return owner


def export_page(file_id: str, after: str | None) -> dict:
    file = FileTransfer.get(connection(), file_id, EXPORT)
    authorized_owner(file, "ADMIN_OPERATIONS")
    if file.state != "writing":
        raise TransferError("This export is already finished.")
    items = StoryService.export_page(ExportStoriesQuery.model_validate(file.options), after, PAGE_SIZE)
    return {"items": items, "after": items[-1]["id"] if len(items) == PAGE_SIZE else None}


def import_items(parts: Iterator[bytes]) -> Iterator[dict]:
    """Accept an array, an Assess envelope, or a single object, regardless of key order."""
    first = next(parts, b"").removeprefix(BOM_UTF8)
    events = ijson.parse(ijson.from_iter(chain([first], parts)), use_float=True)
    single = ijson.ObjectBuilder()
    for prefix, event, value in events:
        if prefix == "" and event == "start_array":
            yield from ijson.items(events, "item")
            return
        if prefix == "" and event == "map_key" and value == "items":
            if next(events)[1] != "start_array":
                raise ValueError("Invalid items")
            yield from ijson.items(events, "items.item")
            return
        single.event(event, value)
    if not isinstance(single.value, dict):
        raise TypeError("Expected a JSON object or array")
    yield single.value


def process_import(file_id: str) -> dict:
    redis = connection()
    file = FileTransfer.get(redis, file_id, IMPORT).claim(redis)
    try:
        user = authorized_owner(file, "ASSESS_CREATE")
        count = 0
        record = None
        for record in StoryService.import_records(import_items(file.parts(redis)), user):
            count += 1
            if count % PAGE_SIZE == 0:
                db.session.flush()
        # Do not commit after the file expired or access changed during a long import.
        db.session.flush()
        db.session.expire_all()
        authorized_owner(FileTransfer.get(redis, file_id, IMPORT, file.owner), "ASSESS_CREATE")
        db.session.commit()
    except (TransferError, RedisError):
        db.session.rollback()
        raise
    except IntegrityError:
        db.session.rollback()
        raise TransferError("Import rejected. Check for duplicate IDs or news items.", 400) from None
    except (BadRequest, ijson.JSONError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        db.session.rollback()
        raise TransferError("Invalid JSON file or unsupported story data.", 400) from None
    except Exception:
        db.session.rollback()
        logger.exception("Story file import failed")
        raise TransferError("Could not confirm story import. Check Assess before retrying.", 500) from None
    finally:
        try:
            file.delete(redis)
        except (TransferError, RedisError):
            logger.warning("Could not release story upload %s", file_id)

    try:
        invalidate_frontend_cache_on_success(200, full=True)
    except RedisError:
        logger.exception("Could not invalidate cache after story import")
    realtime_publisher.assess_changed()
    kind = ("story" if count == 1 else "stories") if isinstance(record, Story) else ("news item" if count == 1 else "news items")
    return {"message": f"Imported {count} {kind} successfully"}


def save_result(submission: TaskSubmission) -> tuple[dict, int]:
    """Keep transfer outcomes out of the permanent task table, including RQ failure reports."""
    key = f"taranis:transfer-results:{submission.user_id}"
    row = UserTask(
        id=submission.id,
        job_id=submission.id,
        task=submission.task,
        name=submission.name,
        status=submission.status,
        last_run=datetime.now(UTC).replace(tzinfo=None),
        result=UserTaskResult(message=submission.result.message),
    )
    try:
        with connection().pipeline() as pipe:
            pipe.zadd(key, {row.model_dump_json(): time()})
            pipe.zremrangebyscore(key, "-inf", time() - Config.TRANSFER_TTL_SECONDS)
            pipe.expire(key, Config.TRANSFER_TTL_SECONDS)
            pipe.execute()
    except (TransferError, RedisError):
        logger.exception("Could not save temporary transfer result")
        return {"error": "Temporary file storage is unavailable."}, 503
    notify_task_change([submission.user_id] if submission.user_id else None)
    return {"message": "Transfer result saved."}, 200


def recent_results(redis, user: User) -> list[dict]:
    key = f"taranis:transfer-results:{user.id}"
    rows = redis.zrevrangebyscore(key, "+inf", time() - Config.TRANSFER_TTL_SECONDS)
    tasks = {}
    for raw in rows:
        task = UserTask.model_validate_json(raw)
        tasks.setdefault(task.id, task)
    if "ADMIN_OPERATIONS" in user.get_permissions():
        for file in FileTransfer.ready_for(redis, EXPORT, user.id):
            tasks[file.id] = UserTask(
                id=file.id,
                job_id=file.id,
                task=EXPORT,
                name=task_name(file),
                status="SUCCESS",
                last_run=datetime.fromtimestamp(file.updated_at, UTC).replace(tzinfo=None),
                result=UserTaskResult(message=f"{file.size / 1_000_000:,.1f} MB" if file.size >= 1_000_000 else f"{file.size:,} bytes"),
                download_expires=datetime.fromtimestamp(file.expires, UTC),
            )
    return [task.model_dump(mode="json") for task in tasks.values()]
