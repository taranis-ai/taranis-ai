from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from models.file_transfer import FileTransfer, TransferError, transfer_result
from models.task_identity import get_meta_string, get_task_name_from_job
from rq.job import Job
from rq.timeouts import JobTimeoutException

from worker.core_api import CoreApi, build_failure_task_result
from worker.http_client import http_session_scope
from worker.log import logger
from worker.misc.story_transfer import save_result as save_transfer_result


TERMINAL_TASK_STATUSES = {"SUCCESS", "WARNING", "FAILURE", "NOT_MODIFIED", "PREVIEW"}


@http_session_scope()
def rq_failure_exception_handler(job: Job, exc_type: type[BaseException], exc_value: BaseException, _traceback: Any) -> bool:
    if _has_terminal_task_result(job):
        return True

    reason = "job_timeout" if issubclass(exc_type, JobTimeoutException) else "job_failed"
    retryable = issubclass(exc_type, JobTimeoutException)
    message = "Background job exceeded its execution timeout" if retryable else "Background job failed"

    _persist_failure(
        job,
        message=message,
        reason=reason,
        retryable=retryable,
        data={"exception_type": exc_type.__name__},
    )
    return True


@http_session_scope()
def rq_work_horse_killed_handler(job: Job, retpid: int, ret_val: int, _rusage: Any) -> None:
    if _has_terminal_task_result(job):
        return

    _persist_failure(
        job,
        message="Worker process ended before the job completed",
        reason="work_horse_killed",
        retryable=True,
        data={"retpid": retpid, "ret_val": ret_val},
    )


def _has_terminal_task_result(job: Job) -> bool:
    try:
        # A retrigger can reuse a job ID while Core retains the previous result.
        started_at = job.started_at or job.enqueued_at
        if started_at is None:
            return False
        if "transfer_ttl" in job.meta:
            owner = job.meta["user_id"]
            if result := transfer_result(job.connection, owner, job.id):
                return result.status in TERMINAL_TASK_STATUSES and result.last_run.replace(tzinfo=UTC) >= started_at
            if job.meta["task"] == "story_export":
                try:
                    file = FileTransfer.get(job.connection, job.id, "story_export", owner)
                except TransferError:
                    return False
                return file.state == "ready" and file.updated_at >= started_at.timestamp()
            return False
        payload = CoreApi().api_get(f"/tasks/{job.id}")
        if not isinstance(payload, dict) or payload.get("status") not in TERMINAL_TASK_STATUSES or not payload.get("last_run"):
            return False
        completed_at = datetime.fromisoformat(payload["last_run"])
        if completed_at.tzinfo is None:
            completed_at = completed_at.replace(tzinfo=UTC)
        return completed_at >= started_at
    except Exception as exc:
        logger.error(f"Failed to read task result before synthetic failure persistence for {job.id}: exception_type={type(exc).__name__}")
        return False


def _persist_failure(job: Job, message: str, reason: str, retryable: bool, data: dict[str, Any]) -> None:
    meta = job.meta if isinstance(job.meta, dict) else {}
    task_name = get_task_name_from_job(job, meta)
    worker_id = get_meta_string(meta, "worker_id")
    worker_type = get_meta_string(meta, "worker_type")
    user_id = get_meta_string(meta, "user_id")

    if not task_name:
        logger.warning(f"Skipping synthetic failure persistence for {job.id} because task identity is missing")
        return

    result = build_failure_task_result(message, reason=reason, retryable=retryable, data=data)
    if "transfer_ttl" in meta:
        if task_name == "story_import":
            # The parent has a pre-fork copy. If Redis lost the job, its outcome is uncertain.
            job.meta = job.get_meta() or {**meta, "import_may_have_started": True}
        save_transfer_result(job, "FAILURE", result)
        return
    CoreApi().save_task_result(
        job.id,
        task_name,
        "FAILURE",
        user_id=user_id,
        name=get_meta_string(meta, "name"),
        worker_id=worker_id,
        worker_type=worker_type,
        result=result,
    )
