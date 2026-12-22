"""RQ receives just the file ID. Only Core reads or writes story records."""

import json
from collections.abc import Iterator
from hashlib import sha256

import niquests
from models.admin import story_membership
from models.file_transfer import TOKEN_HEADER, FileTransfer, TransferError, save_transfer_result
from models.task import TaskResult, TaskSubmission
from rq import get_current_job
from rq.job import Job
from rq.timeouts import JobTimeoutException

from worker.core_api import CoreApi, build_task_result
from worker.http_client import http_session_scope
from worker.log import logger
from worker.task_events import task_started
from worker.telemetry import instrument_job


UNKNOWN_IMPORT = "Import outcome unknown. Check Assess before retrying."


def job_file(job: Job, api: CoreApi) -> FileTransfer:
    file = FileTransfer.get(job.connection, job.id, job.meta["task"], job.meta["user_id"])
    api.headers[TOKEN_HEADER] = file.worker_token
    return file


def save_result(job: Job, status: str, result: TaskResult) -> None:
    submission = TaskSubmission(
        id=job.id, task=job.meta["task"], user_id=job.meta["user_id"], name=job.meta["name"], status=status, result=result
    )
    if status == "FAILURE":
        try:
            file = FileTransfer.get(job.connection, job.id, job.meta["task"], job.meta["user_id"])
            if file.pending_work:
                save_transfer_result(job.connection, submission, job.meta["transfer_ttl"], release=file)
            # Ready exports and claimed imports have their own outcome in Core.
            return
        except TransferError as error:
            if error.status == 409:
                # Another request advanced this file while we were handling the failure.
                return
            if error.status == 404 and job.meta.get("import_may_have_started"):
                # The file and its receipt may have expired after a successful commit.
                submission.status = "WARNING"
                submission.result = build_task_result(UNKNOWN_IMPORT)
    save_transfer_result(job.connection, submission, job.meta["transfer_ttl"])


def export_json(api: CoreApi, file_id: str) -> Iterator[bytes]:
    yield b"["
    after = None
    membership = sha256()
    while True:
        page = api.api_get(f"/worker/story-exports/{file_id}", {"after": after} if after else None)
        if page is None:
            raise TransferError("Could not load stories for export.")
        for story in page["items"]:
            membership.update(story_membership(story["id"], (item["id"] for item in story["news_items"])))
        if after and not page["after"] and membership.hexdigest() != page.get("membership"):
            raise TransferError("Story grouping changed during export. Please retry.")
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
        file = job_file(job, api)
        # My Tasks reads the finished file directly.
        file.write(job.connection, export_json(api, file_id)).finish(job.connection)
    except JobTimeoutException:
        raise
    except Exception as error:
        logger.exception("Story export failed")
        message = error.public_message if isinstance(error, TransferError) else "Story export failed."
        save_result(job, "FAILURE", build_task_result(message))


@instrument_job
@http_session_scope()
@task_started
def import_stories(file_id: str):
    job = get_current_job()
    if not job:
        raise RuntimeError("Missing import job")
    api = CoreApi()
    message = UNKNOWN_IMPORT
    try:
        job_file(job, api)
        # A dropped response can follow a successful commit. Never replay the POST.
        job.meta["import_may_have_started"] = True
        job.save_meta()
        response = api.api_post_response(f"/worker/story-imports/{file_id}", timeout=max(1, (job.timeout or api.timeout) - 30))
        body = response.json()
        if response.status_code == 200 and isinstance(body.get("message"), str) and body["message"]:
            if not body.get("result_saved"):
                save_result(job, "SUCCESS", build_task_result(body["message"]))
            return
        if response.status_code in {400, 403, 404, 409, 410, 413} and isinstance(body.get("error"), str) and body["error"]:
            message = body["error"]
            if response.status_code == 404:
                # Core rejected the missing file before it could claim the import.
                job.meta["import_may_have_started"] = False
                job.save_meta()
    except TransferError as error:
        message = error.public_message
    except (niquests.RequestException, ValueError, AttributeError):
        logger.exception("Unable to confirm story import")
    save_result(job, "FAILURE", build_task_result(message))
