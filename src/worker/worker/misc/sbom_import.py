"""Prepare SBOMs outside Core request processes; publish only bounded normalized batches."""

from hashlib import sha256

from models.file_transfer import TOKEN_HEADER, FileTransfer, TransferError
from models.sbom import SBOM_BATCH_SIZE, SbomComponentBatch, SbomPreparation
from models.sbom_parser import SbomValidationError, parse_sbom
from redis.exceptions import RedisError
from rq import get_current_job
from rq.timeouts import JobTimeoutException

from worker.core_api import CoreApi, build_failure_task_result, build_success_task_result
from worker.http_client import http_request, http_session_scope
from worker.log import logger
from worker.telemetry import instrument_job


MAX_CALLBACK_BYTES = 50 * 1024 * 1024


def submit_prepared(api: CoreApi, endpoint: str, body: bytes = b"{}") -> dict:
    url = f"{api.api_url}{endpoint}"
    headers = api.get_request_headers()
    result = {}
    for start in range(0, len(body), MAX_CALLBACK_BYTES):
        chunk = body[start : start + MAX_CALLBACK_BYTES]
        if len(body) > MAX_CALLBACK_BYTES:
            headers["Content-type"] = "application/octet-stream"
            headers["Content-Range"] = f"bytes {start}-{start + len(chunk) - 1}/{len(body)}"
        with http_request("POST", url=url, headers=headers, data=chunk, verify=api.verify, timeout=api.timeout) as response:
            result = api.check_response(response, url)
        if not result or result.get("status") == "FAILED":
            raise RuntimeError("SBOM preparation was not accepted")
    return result


@instrument_job
@http_session_scope()
def sbom_import_task(file_id: str):
    job = get_current_job()
    if not job:
        raise RuntimeError("Missing SBOM job")
    api = CoreApi()
    endpoint = f"/worker/sbom-uploads/{job.id}"
    file = FileTransfer.get(job.connection, file_id, "sbom", job.meta["user_id"]).claim(job.connection)
    api.headers[TOKEN_HEADER] = file.worker_token
    try:
        submit_prepared(api, f"{endpoint}/start")
        raw = b"".join(file.parts(job.connection))
        parsed = parse_sbom(raw)
        prepared = SbomPreparation(sha256=sha256(raw).hexdigest(), summary=parsed.summary)
        del raw
        submit_prepared(api, f"{endpoint}/begin", prepared.model_dump_json().encode())
        for offset in range(0, len(parsed.components), SBOM_BATCH_SIZE):
            batch = SbomComponentBatch(offset=offset, items=parsed.components[offset : offset + SBOM_BATCH_SIZE])
            submit_prepared(api, f"{endpoint}/components", batch.model_dump_json().encode())
        result = submit_prepared(api, f"{endpoint}/complete")
    except JobTimeoutException:
        raise
    except Exception as exc:
        logger.exception("SBOM preparation interrupted")
        message = (
            exc.public_message if isinstance(exc, SbomValidationError) else "Unable to prepare the SBOM. Upload the file again to retry."
        )
        result = api.api_post(f"{endpoint}/failure", {"public_message": message})
        if not result or result.get("status") != "READY":
            api.save_task_result(
                job.id,
                "sbom_import_task",
                "FAILURE",
                worker_id=job.id,
                worker_type="sbom_import_task",
                result=build_failure_task_result(message, reason="sbom_preparation_failed", retryable=True),
            )
            raise RuntimeError("SBOM preparation failed") from None
    finally:
        try:
            file.delete(job.connection)
        except TransferError:
            pass  # Core releases failed uploads too.
        except RedisError:
            logger.exception("Unable to release temporary SBOM file")
    api.save_task_result(
        job.id,
        "sbom_import_task",
        "SUCCESS",
        worker_id=job.id,
        worker_type="sbom_import_task",
        result=build_success_task_result(default_message="SBOM preview ready"),
    )
    return result
