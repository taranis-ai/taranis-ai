from __future__ import annotations

from datetime import UTC, datetime
from time import sleep
from typing import Any

from models.file_transfer import TOKEN_HEADER, FileTransfer, TransferError
from models.task_identity import get_meta_string, get_task_name_from_job
from redis.exceptions import RedisError
from rq.job import Job
from rq.timeouts import JobTimeoutException

from worker.core_api import CoreApi, build_failure_task_result
from worker.http_client import http_session_scope
from worker.log import logger


TERMINAL_TASK_STATUSES = {"SUCCESS", "WARNING", "FAILURE", "NOT_MODIFIED", "PREVIEW"}


@http_session_scope()
def rq_failure_exception_handler(job: Job, exc_type: type[BaseException], exc_value: BaseException, _traceback: Any) -> bool:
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
    _persist_failure(
        job,
        message="Worker process ended before the job completed",
        reason="work_horse_killed",
        retryable=True,
        data={"retpid": retpid, "ret_val": ret_val},
    )


def _has_terminal_task_result(job: Job) -> bool:
    try:
        payload = CoreApi().api_get(f"/tasks/{job.id}")
        if not isinstance(payload, dict) or payload.get("status") not in TERMINAL_TASK_STATUSES:
            return False
        # A retrigger can reuse a job ID while Core retains the previous result.
        started_at = job.started_at or job.enqueued_at
        if started_at is None or not payload.get("last_run"):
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

    # Only Core can tell whether an SBOM upload reached READY or FAILED.
    if task_name != "sbom_import_task" and _has_terminal_task_result(job):
        return

    api = CoreApi()
    result = build_failure_task_result(message, reason=reason, retryable=retryable, data=data)
    sbom_file_id = job.args[0] if task_name == "sbom_import_task" and job.args else None
    attempts = 3 if sbom_file_id else 1
    for attempt in range(attempts):
        if attempt:
            sleep(0.25 * attempt)
        if sbom_file_id and TOKEN_HEADER not in api.headers:
            try:
                file = FileTransfer.get(job.connection, sbom_file_id, "sbom", user_id)
                api.headers[TOKEN_HEADER] = file.worker_token
            except TransferError:
                pass  # Core can reconcile a transfer that has already been released.
            except RedisError:
                # On the last attempt let Core reconcile a ready preview or expired transfer.
                if attempt + 1 < attempts:
                    continue
        if api.save_task_result(
            job.id,
            task_name,
            "FAILURE",
            user_id=user_id,
            name=get_meta_string(meta, "name"),
            worker_id=worker_id,
            worker_type=worker_type,
            result=result,
        ):
            return
    logger.error(f"Could not persist failure for job {job.id}")
