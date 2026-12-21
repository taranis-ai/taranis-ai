"""RQ receives just the file ID. Only Core reads or writes story records."""

import json
from collections.abc import Iterator

import niquests
from models.file_transfer import FileTransfer, TransferError
from redis.exceptions import RedisError
from rq import get_current_job
from rq.timeouts import JobTimeoutException

from worker.core_api import CoreApi, build_task_result
from worker.http_client import http_session_scope
from worker.log import logger
from worker.task_events import task_started
from worker.telemetry import instrument_job


def export_json(api: CoreApi, file_id: str) -> Iterator[bytes]:
    yield b"["
    after = None
    while True:
        page = api.api_get(f"/worker/story-exports/{file_id}", {"after": after} if after else None)
        if page is None:
            raise TransferError("Could not load stories for export.")
        if after and page["items"]:
            yield b","
        yield json.dumps(page["items"], ensure_ascii=False, separators=(",", ":"))[1:-1].encode()
        after = page["after"]
        if not after:
            break
    yield b"]"


@instrument_job
@http_session_scope()
@task_started
def export_stories(file_id: str):
    job = get_current_job()
    if not job:
        raise RuntimeError("Missing export job")
    api = CoreApi()
    try:
        file = FileTransfer.get(job.connection, file_id, "story_export", job.meta["user_id"])
        # My Tasks reads the finished file directly.
        file.write(job.connection, export_json(api, file_id)).finish(job.connection)
    except JobTimeoutException:
        raise
    except Exception as error:
        logger.exception("Story export failed")
        try:
            file = FileTransfer.get(job.connection, file_id, "story_export", job.meta["user_id"])
            if file.state == "writing":
                file.delete(job.connection)
        except (TransferError, RedisError):
            logger.warning(f"Could not release story export {file_id}")
        message = error.public_message if isinstance(error, TransferError) else "Story export failed."
        api.save_task_result(job.id, "story_export", "FAILURE", result=build_task_result(message))


@instrument_job
@http_session_scope()
@task_started
def import_stories(file_id: str):
    job = get_current_job()
    if not job:
        raise RuntimeError("Missing import job")
    api = CoreApi()
    status = "FAILURE"
    message = "Import outcome unknown. Check Assess before retrying."
    try:
        # A dropped response can follow a successful commit. Never replay the POST.
        response = api.api_post_response(f"/worker/story-imports/{file_id}", timeout=max(1, (job.timeout or api.timeout) - 30))
        if response.status_code == 200:
            status = "SUCCESS"
            message = response.json()["message"]
        elif response.status_code in {400, 403, 404, 409, 410}:
            message = response.json()["error"]
    except (niquests.RequestException, ValueError, KeyError):
        logger.exception("Unable to confirm story import")
    api.save_task_result(job.id, "story_import", status, result=build_task_result(message))
