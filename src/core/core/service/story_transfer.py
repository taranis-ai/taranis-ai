"""Coordinate temporary story files. SQL access, including import commits, stays in Core."""

import json
from codecs import BOM_UTF8, iterdecode
from collections.abc import Iterator
from datetime import UTC, datetime
from itertools import chain, takewhile
from time import time

import ijson
from models.admin import ExportStoriesQuery
from models.file_transfer import FileTransfer, TransferError, save_transfer_result, transfer_results
from models.task import TaskResult, TaskSubmission, UserTask, UserTaskResult
from redis.exceptions import RedisError
from sqlalchemy import text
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
    redis = connection()
    recover_transfers(redis)
    return FileTransfer.begin(
        redis,
        owner,
        purpose,
        Config.TRANSFER_MAX_BYTES,
        Config.TRANSFER_MAX_FILES,
        Config.TRANSFER_TTL_SECONDS,
        expected,
        options,
        enqueue=enqueue if purpose == EXPORT else None,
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
        meta={"task": file.purpose, "name": task_name(file), "user_id": file.owner, "transfer_ttl": Config.TRANSFER_TTL_SECONDS},
        ttl=ttl,
        job_timeout=ttl,
        result_ttl=ttl,
        failure_ttl=ttl,
    )
    if not job:
        raise TransferError("Could not queue file transfer.", 503)


def start_export(owner: str, filters: ExportStoriesQuery) -> FileTransfer:
    file = begin(owner, EXPORT, options=filters.model_dump(mode="json"))
    notify_task_change([owner])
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


def utf8_parts(parts: Iterator[bytes]) -> Iterator[bytes]:
    """Accept the same byte encodings as json.loads without decoding a whole file."""
    first = next(parts, b"")
    encoding = json.detect_encoding(first)
    if encoding in {"utf-8", "utf-8-sig"}:
        yield first.removeprefix(BOM_UTF8)
        yield from parts
    else:
        for text in iterdecode(chain([first], parts), encoding):
            yield text.encode()


def import_items(parts: Iterator[bytes]) -> Iterator[dict]:
    """Accept an array, an Assess envelope, or a single object, regardless of key order."""
    events = ijson.parse(ijson.from_iter(utf8_parts(parts)), use_float=True)
    single = ijson.ObjectBuilder()
    for prefix, event, value in events:
        if prefix == "" and event == "start_array":
            yield from ijson.items(events, "item")
            return
        if prefix == "" and event == "map_key" and value == "items":
            if next(events)[1] != "start_array":
                raise ValueError("Invalid items")
            # A later key named "items.item" has the same ijson prefix as an array element.
            array = takewhile(lambda event: event[:2] != ("items", "end_array"), events)
            yield from ijson.items(array, "items.item")
            for _ in events:  # Validate the remaining JSON before committing.
                pass
            return
        single.event(event, value)
    if not isinstance(single.value, dict):
        raise TypeError("Expected a JSON object or array")
    yield single.value


def process_import(file_id: str) -> dict:
    redis = connection()
    file = FileTransfer.get(redis, file_id, IMPORT)
    # Redis alone holds the transaction ID. PostgreSQL can tell us the outcome after a lost connection.
    xid = db.session.scalar(text("SELECT pg_current_xact_id()::text")) if db.engine.dialect.name == "postgresql" else None
    file = file.claim(redis, {"xid": xid})
    try:
        message = commit_import(redis, file)
    except TransferError as error:
        if error.status < 500 or not xid:
            finish_result(redis, file, "FAILURE", error.public_message)
        raise

    saved = finish_result(redis, file, "SUCCESS", message)
    try:
        invalidate_frontend_cache_on_success(200, full=True)
    except RedisError:
        logger.exception("Could not invalidate cache after story import")
    realtime_publisher.assess_changed()
    return {"message": message, "result_saved": saved}


def commit_import(redis, file: FileTransfer) -> str:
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
        authorized_owner(FileTransfer.get(redis, file.id, IMPORT, file.owner), "ASSESS_CREATE")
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
    kind = ("story" if count == 1 else "stories") if isinstance(record, Story) else ("news item" if count == 1 else "news items")
    return f"Imported {count} {kind} successfully"


def finish_result(redis, file: FileTransfer, status: str, message: str) -> bool:
    """Keep the upload and its transaction ID until the outcome has been saved."""
    submission = TaskSubmission(
        id=file.id, user_id=file.owner, task=file.purpose, name=task_name(file), status=status, result=TaskResult(message=message)
    )
    try:
        save_transfer_result(redis, submission, Config.TRANSFER_TTL_SECONDS, release=file)
    except TransferError:
        # Another request already claimed or released this revision.
        return False
    except RedisError:
        logger.exception("Could not finish temporary transfer %s", file.id)
        return False
    notify_task_change([file.owner])
    return True


def recover_transfers(redis, owner: str | None = None) -> None:
    """Check only the bounded set of active files. Never replay a job to recover its result."""
    for file in FileTransfer.active(redis, owner):
        if file.purpose not in {IMPORT, EXPORT} or not (file.pending_work or file.state == "processing"):
            continue
        if queue_manager.active_job_status(redis, file.id):
            continue
        if file.state == "processing":
            if not (xid := file.options.get("xid")):
                continue
            outcome = db.session.scalar(text("SELECT pg_xact_status(CAST(:xid AS xid8))"), {"xid": xid})
            if outcome == "committed":
                finish_result(redis, file, "SUCCESS", "Story import committed successfully.")
                continue
            if outcome != "aborted":
                continue
        finish_result(redis, file, "FAILURE", "Story transfer stopped before completion.")


def recent_results(redis, user: User) -> list[dict]:
    recover_transfers(redis, user.id)
    tasks = {task.id: task for task in transfer_results(redis, user.id)}
    if "ADMIN_OPERATIONS" in user.get_permissions():
        for file in FileTransfer.active(redis, user.id):
            if file.purpose != EXPORT or file.state != "ready":
                continue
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
