"""An upload and its processing thread share one private file in the receiving Core process."""

import json
from codecs import BOM_UTF8, iterdecode
from collections.abc import Iterator
from contextlib import ExitStack
from contextvars import Context
from itertools import chain, takewhile
from tempfile import TemporaryFile
from threading import BoundedSemaphore, Thread
from typing import IO, BinaryIO

import ijson
from flask import Flask
from flask.globals import app_ctx
from flask.typing import ResponseReturnValue
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from werkzeug.exceptions import BadRequest, Forbidden, RequestEntityTooLarge

from core.config import Config
from core.log import logger
from core.managers.db_manager import db
from core.managers.realtime_publisher import realtime_publisher
from core.model.permission import Permission
from core.model.role import Role
from core.model.story import Story
from core.model.task import Task
from core.model.user import User
from core.service.cache_invalidation import invalidate_frontend_cache_on_success
from core.service.story import StoryService, check_temp_space, write_temp
from core.service.task_events import notify_task_change


BLOCK_SIZE = 64 * 1024
_import_slot = BoundedSemaphore(1)


def _utf8_parts(file: BinaryIO) -> Iterator[bytes]:
    """Accept the same BOMs and encodings as json.loads without decoding the entire file."""
    parts = iter(lambda: file.read(BLOCK_SIZE), b"")
    first = next(parts, b"")
    encoding = json.detect_encoding(first)
    if encoding in {"utf-8", "utf-8-sig"}:
        yield first.removeprefix(BOM_UTF8)
        yield from parts
    else:
        for part in iterdecode(chain([first], parts), encoding):
            yield part.encode()


def import_items(file: BinaryIO) -> Iterator[dict]:
    # ijson builds a complete object before yielding. Bound both long strings and
    # compact, deeply nested inputs before constructing objects or dotted prefixes.
    buffered = last_size = tokens = 0

    def chunks() -> Iterator[bytes]:
        nonlocal buffered, last_size
        for block in _utf8_parts(file):
            last_size = len(block)
            buffered += last_size
            if buffered > Config.MAX_CONTENT_LENGTH:
                raise RequestEntityTooLarge
            yield block

    def events():
        nonlocal tokens
        depth = 0
        for event, value in ijson.basic_parse(ijson.from_iter(chunks()), use_float=True):
            if event in {"start_array", "start_map"}:
                depth += 1
            elif event in {"end_array", "end_map"}:
                depth -= 1
            tokens += 1
            if depth > 64 or tokens > 1_000_000:
                raise RequestEntityTooLarge
            yield event, value

    for item in _parse_items(ijson.parse(events())):
        # The last block may already contain the start of the next record.
        buffered = last_size
        tokens = 0
        yield item


def _parse_items(events: Iterator[tuple[str, str, object]]) -> Iterator[dict]:
    """Accept an array, an Assess envelope, or a single object, regardless of key order."""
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


def _commit_import(file: BinaryIO, job_id: str, owner: str) -> None:
    user = User.get(owner)
    if user is None or "ASSESS_CREATE" not in user.get_permissions():
        raise Forbidden
    count = 0
    record = None
    for count, record in enumerate(StoryService.import_records(import_items(file), user), 1):
        if count % 100 == 0:
            db.session.flush()
    db.session.flush()

    # Lock only the current grant for the final commit, so revocation during parsing wins.
    grant = (
        select(User.id)
        .join(User.roles)
        .join(Role.permissions)
        .where(User.id == owner, Permission.code == "ASSESS_CREATE")
        .limit(1)
        .with_for_update(read=True)
    )
    if db.session.scalar(grant) is None:
        raise Forbidden

    kind = ("story" if count == 1 else "stories") if isinstance(record, Story) else ("news item" if count == 1 else "news items")
    Task.add_or_update({"id": job_id, "status": "SUCCESS", "result": {"message": f"Imported {count} {kind} successfully"}}, commit=False)
    db.session.commit()


def _record_failure(owner: str, job_id: str, message: str) -> None:
    # A connection lost during COMMIT may already have published SUCCESS.
    try:
        if owners := Task.fail_story_imports(owner, job_id, message):
            notify_task_change(owners)
    except Exception:
        logger.error("Could not confirm story import %s. My Tasks will reconcile it.", job_id)


def _run_import(app: Flask, owner: str, job_id: str, file: BinaryIO) -> None:
    try:
        with file, app.app_context():
            try:
                if not Task.claim_story_import(job_id, owner):
                    return
                notify_task_change([owner])
                _commit_import(file, job_id, owner)
            except Forbidden:
                message = "Permission to import stories was revoked."
            except RequestEntityTooLarge:
                message = "A JSON record exceeds the import limits."
            except IntegrityError:
                message = "Import rejected. Check for duplicate IDs or news items."
            except (BadRequest, ijson.JSONError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
                message = "Invalid JSON file or unsupported story data."
            except Exception:
                logger.error("Database or processing error during story import %s", job_id)
                message = "Import failed. No records were imported."
            else:
                notify_task_change([owner])
                invalidate_frontend_cache_on_success(200, full=True)
                realtime_publisher.assess_changed()
                return

            # Discard the failed transaction before opening a fresh one for FAILURE.
            db.session.remove()
            _record_failure(owner, job_id, message)
    except Exception:
        logger.error("Could not finish cleanup or notifications for story import %s", job_id)
    finally:
        _import_slot.release()


def _read_upload(stream: IO[bytes], remaining: int) -> Iterator[bytes]:
    while remaining:
        block = stream.read(min(BLOCK_SIZE, remaining))
        if not block:
            raise BadRequest
        remaining -= len(block)
        yield block


def _discard_upload(blocks: Iterator[bytes]) -> None:
    # Closing an unread upload can turn a 429 or 507 into a reset/502 at Nginx.
    for _ in blocks:
        pass


def start_import(stream: IO[bytes], size: int, owner: str, job_id: str) -> ResponseReturnValue:
    # Release the connection used for authentication during the potentially slow body read.
    db.session.rollback()
    blocks = _read_upload(stream, size)
    if not _import_slot.acquire(blocking=False):
        _discard_upload(blocks)
        return {"error": "Another import is in progress. Try again shortly."}, 429, {"Retry-After": "30"}

    with ExitStack() as cleanup:
        cleanup.callback(_import_slot.release)
        try:
            file = cleanup.enter_context(TemporaryFile(buffering=0))
            check_temp_space(file, size)
            for block in blocks:
                write_temp(file, block)
            file.seek(0)
        except OSError:
            cleanup.close()
            _discard_upload(blocks)
            return {"error": "Temporary storage unavailable. Try again later."}, 507

        try:
            user = User.get(owner)
            if user is None or "ASSESS_CREATE" not in user.get_permissions():
                return {"error": "Access denied"}, 403
            Task.register_story_import(job_id, owner)
        except IntegrityError:
            db.session.rollback()
            return {"error": "Import already submitted. Check My Tasks."}, 409
        except Exception:
            db.session.rollback()
            logger.error("Could not register story import %s", job_id)
            return {"error": "Could not confirm import. Check My Tasks."}, 503

        try:
            app = app_ctx.app
            thread = Thread(target=_run_import, args=(app, owner, job_id, file), daemon=False, context=Context(), name=job_id)
            thread.start()
        except Exception:
            _record_failure(owner, job_id, "Could not start the import. Upload the file again.")
            return {"error": "Could not start the import. Check My Tasks."}, 503

        # The thread now owns both the file and slot, even if sending the reply fails.
        cleanup.pop_all()
        return {"id": job_id}, 202
