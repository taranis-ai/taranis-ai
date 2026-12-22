"""Coordinate temporary story files. SQL access, including import commits, stays in Core."""

import json
from codecs import BOM_UTF8, iterdecode
from collections.abc import Iterator
from datetime import UTC, datetime
from itertools import chain, takewhile
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED
from time import time

import ijson
from models.admin import ExportStoriesQuery
from models.file_transfer import FileTransfer, TransferError, save_transfer_result, transfer_results
from models.task import TaskResult, TaskSubmission, UserTask, UserTaskResult
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError
from werkzeug.exceptions import BadRequest

from core.config import Config
from core.log import logger
from core.managers import queue_manager
from core.managers.db_manager import db
from core.managers.realtime_publisher import realtime_publisher
from core.model.revision import StoryRevision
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
    remaining = max(1, file.expires - int(time()))
    job = queue_manager.queue_manager.enqueue_task(
        "misc",
        file.purpose,
        file.id,
        job_id=file.id,
        pipeline=pipeline,
        meta={"task": file.purpose, "name": task_name(file), "user_id": file.owner, "transfer_ttl": Config.TRANSFER_TTL_SECONDS},
        # A late upload can expire before a worker runs. Keep its job ID long enough to report that.
        ttl=Config.TRANSFER_TTL_SECONDS,
        job_timeout=remaining,
        result_ttl=remaining,
        failure_ttl=remaining,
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


def export_page(file: FileTransfer, after: str | None) -> dict:
    authorized_owner(file, "ADMIN_OPERATIONS")
    if file.state != "writing":
        raise TransferError("This export is already finished.")
    filters = ExportStoriesQuery.model_validate(file.options)
    items = StoryService.export_page(filters, after, PAGE_SIZE)
    if len(items) == PAGE_SIZE:
        return {"items": items, "after": items[-1]["id"]}
    page = {"items": items, "after": None}
    if after:
        page["membership"] = StoryService.export_membership(filters, items[-1]["id"] if items else after)
    return page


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
    # ijson builds a complete record before yielding it. Bound the input it can
    # consume without completing a record, even inside a single JSON string.
    buffered = last_size = 0

    def chunks() -> Iterator[bytes]:
        nonlocal buffered, last_size
        block_size = 64 * 1024
        for part in utf8_parts(parts):
            for start in range(0, len(part), block_size):
                block = part[start : start + block_size]
                last_size = len(block)
                buffered += last_size
                if buffered > Config.MAX_CONTENT_LENGTH:
                    raise TransferError("A JSON record exceeds the import size limit.", 413)
                yield block

    for item in parse_items(chunks()):
        # The last block may already contain the start of the next record.
        buffered = last_size
        yield item


def parse_items(parts: Iterator[bytes]) -> Iterator[dict]:
    """Accept an array, an Assess envelope, or a single object, regardless of key order."""
    events = ijson.parse(ijson.from_iter(parts), use_float=True)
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
            for key, kind, name in events:  # Validate the tail before committing.
                if key == "" and kind == "map_key" and name == "items":
                    raise ValueError("Duplicate items field")
            return
        single.event(event, value)
    if not isinstance(single.value, dict):
        raise TypeError("Expected a JSON object or array")
    yield single.value


def process_import(file: FileTransfer) -> dict:
    redis = connection()
    # Redis alone holds the transaction ID. PostgreSQL can tell us the outcome after a lost connection.
    xid = db.session.scalar(text("SELECT pg_current_xact_id()::text")) if db.engine.dialect.name == "postgresql" else None
    file = file.claim(redis, {"xid": xid})
    try:
        file, message = commit_import(redis, file)
    except TransferError as error:
        if error.status < 500:
            finish_result(redis, file, "FAILURE", error.public_message)
        raise

    return import_committed(redis, file, message)


def import_committed(redis, file: FileTransfer, message: str) -> dict:
    try:
        invalidate_frontend_cache_on_success(200, full=True)
    except RedisError:
        logger.exception("Could not invalidate cache after story import")
        message = f"{message.rstrip('.')}. Assess may show older data until its cache refreshes."
    realtime_publisher.assess_changed()
    saved = finish_result(redis, file, "SUCCESS", message)
    return {"message": message, "result_saved": saved}


def commit_import(redis, file: FileTransfer) -> tuple[FileTransfer, str]:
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
        revision_id = None
        if db.engine.dialect.name == "sqlite" and record is not None:
            # Use an ordinary revision created by this import. Only Redis stores the link.
            story_id = record.id if isinstance(record, Story) else record.story_id
            revision_id = db.session.scalar(db.select(StoryRevision.id).where(StoryRevision.story_id == story_id))
        db.session.expire_all()
        authorized_owner(file, "ASSESS_CREATE")
        file = file.release_parts(redis, Config.TRANSFER_TTL_SECONDS, revision_id=revision_id)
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
    return file, f"Imported {count} {kind} successfully"


def finish_result(redis, file: FileTransfer, status: str, message: str) -> bool:
    """Keep recovery metadata until the outcome has been saved."""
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


def import_outcome(file: FileTransfer) -> str | None:
    if xid := file.options.get("xid"):
        return db.session.scalar(text("SELECT pg_xact_status(CAST(:xid AS xid8))"), {"xid": xid})
    if db.engine.dialect.name != "sqlite":
        return None
    # A missing revision alone cannot distinguish a rollback from a writer still committing.
    # Only check after the job disappeared, and never wait for the SQLite writer.
    with db.engine.connect() as conn:
        timeout = conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
        try:
            conn.exec_driver_sql("PRAGMA busy_timeout=0")
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        except OperationalError as error:
            if getattr(error.orig, "sqlite_errorcode", 0) & 0xFF in (SQLITE_BUSY, SQLITE_LOCKED):
                return None
            raise
        finally:
            conn.exec_driver_sql(f"PRAGMA busy_timeout={timeout}")
        if not (revision_id := file.options.get("revision_id")):
            return "aborted"  # Core records the revision before attempting to commit.
        if conn.scalar(db.select(StoryRevision.id).where(StoryRevision.id == revision_id)):
            return "committed"
        return "unknown"  # Deleting a committed Story also deletes its revisions.


def recover_transfers(redis, owner: str | None = None) -> None:
    """Check only the bounded set of active files. Never replay a job to recover its result."""
    for file in FileTransfer.active(redis, owner):
        if file.purpose not in {IMPORT, EXPORT} or not (file.pending_work or file.state == "processing"):
            continue
        if queue_manager.active_job_status(redis, file.id):
            continue
        if file.state == "processing":
            outcome = import_outcome(file)
            if outcome == "committed":
                import_committed(redis, file, "Story import committed successfully.")
                continue
            if outcome == "unknown":
                finish_result(redis, file, "WARNING", "Could not confirm story import. Check Assess before retrying.")
                continue
            if outcome != "aborted":
                continue
        finish_result(redis, file, "FAILURE", "Story transfer stopped before completion.")


def recent_results(redis, user: User) -> list[dict]:
    recover_transfers(redis, user.id)
    tasks = {task.id: task for task in transfer_results(redis, user.id)}
    can_download = "ADMIN_OPERATIONS" in user.get_permissions()
    for file in FileTransfer.active(redis, user.id):
        if file.purpose == IMPORT and file.state == "processing" and file.id not in tasks:
            # The Core transaction can outlive its RQ job.
            status, message, expires = "RUNNING", "Waiting for the import result.", None
        elif can_download and file.purpose == EXPORT and file.state == "ready":
            status = "SUCCESS"
            message = f"{file.size / 1_000_000:,.1f} MB" if file.size >= 1_000_000 else f"{file.size:,} bytes"
            expires = datetime.fromtimestamp(file.expires, UTC)
        else:
            continue
        tasks[file.id] = UserTask(
            id=file.id,
            job_id=file.id,
            task=file.purpose,
            name=task_name(file),
            status=status,
            last_run=datetime.fromtimestamp(file.updated_at, UTC).replace(tzinfo=None),
            result=UserTaskResult(message=message),
            download_expires=expires,
        )
    return [task.model_dump(mode="json") for task in tasks.values()]
