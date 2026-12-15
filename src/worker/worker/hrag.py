"""RQ execution only; durable index records and authorization remain in core."""

import asyncio
from dataclasses import replace
from itertools import batched

from llm_bot.schemas import EntityRelationshipExtractionRequest
from llm_bot.tasks.entity_relationship_extraction import prepare_entity_relationship_extraction
from llm_bot.tasks.llm_utils import InvalidLLMOutputError
from models.hrag import (
    EMBEDDING_BATCH_SIZE,
    INDEX_INFERENCE_TIMEOUT,
    ChunkEmbedding,
    CompactExtractionResult,
    ExtractionResult,
    IndexFailure,
    IndexJob,
    IndexSubmission,
    extraction_vocabulary,
    relationship_instructions,
)
from models.llm import EmbeddingDimensionMismatch
from pydantic import ValidationError
from rq import get_current_job
from rq.timeouts import JobTimeoutException

from worker.core_api import CoreApi, build_success_task_result
from worker.embedding import create_embeddings
from worker.hrag_verification import verify_extraction
from worker.http_client import http_session_scope
from worker.llm import get_decisions_client, get_llm_client
from worker.log import logger
from worker.task_events import task_started
from worker.telemetry import instrument_job


class ExtractionBudgetExceeded(RuntimeError):
    """Extraction and verification exhausted the item's entire inference budget."""


def _core_api() -> CoreApi:
    core = CoreApi()
    if user_id := core._get_current_job_user_id():
        core.headers["X-Task-User-Id"] = user_id
    return core


@instrument_job
@http_session_scope()
@task_started
def reconcile_index(generation_id: str | None = None, reset: bool = False, cursor: str | None = None):
    job = get_current_job()
    scheduled = job is not None and job.id.startswith("cron_hrag_reconcile_")
    payload = {"action": "scheduled" if scheduled else "reconcile"}
    if generation_id:
        payload.update(generation_id=generation_id, reset=reset, cursor=cursor)
    core = _core_api()
    if core.api_post("/worker/hrag/reconcile", payload) is None:
        raise RuntimeError("HRAG reconciliation unavailable")
    if job and not cursor:
        result = build_success_task_result(default_message="HRAG indexing request processed. Check Chat settings for progress.")
        if not core.save_task_result(job.id, "hrag_reconcile", "SUCCESS", result=result):
            raise RuntimeError("HRAG indexing request processed but the run status could not be saved")


def infer(job: IndexJob) -> IndexSubmission:
    submission = IndexSubmission(token=job.token, fingerprint=job.fingerprint)
    if job.cached_result is not None:
        submission.extraction = ExtractionResult.model_validate(job.cached_result)
    elif job.pipeline == "embedding":
        submission.chunks = []
        prefix = f"{job.title}\n\n" if job.title else ""
        for batch in batched(job.chunks, EMBEDDING_BATCH_SIZE):
            passages = [prefix + job.content[span.start : span.end] for span in batch]
            vectors = create_embeddings(passages, job.endpoint.model_dump(), job.dimensions)
            submission.chunks.extend(
                ChunkEmbedding(start=span.start, end=span.end, embedding=vector) for span, vector in zip(batch, vectors, strict=True)
            )
    else:
        submission.extraction = asyncio.run(extract(job))
    return submission


async def extract(job: IndexJob) -> ExtractionResult:
    def validate(result: CompactExtractionResult) -> CompactExtractionResult:
        try:
            result.resolve(job.content, quarantine_invalid_relations=True, profile=job.extraction_profile)
            return result
        except ValueError as exc:
            raise InvalidLLMOutputError("Evidence does not match source content") from exc

    request = EntityRelationshipExtractionRequest.model_validate(
        {"text": job.content, "schema": extraction_vocabulary(job.extraction_profile), "reasoning_effort": job.reasoning_effort}
    )
    task = prepare_entity_relationship_extraction(request, result_model=CompactExtractionResult, validate=validate)
    task = replace(task, system_input=task.system_input + "\n\n" + relationship_instructions(job.extraction_profile))
    client = get_llm_client({"llm_endpoint": job.endpoint.model_dump()}, reasoning_effort=job.reasoning_effort)
    budget = asyncio.timeout(INDEX_INFERENCE_TIMEOUT)
    try:
        async with budget:
            proposals = await task.run(client)
            resolved = proposals.resolve(job.content, quarantine_invalid_relations=True, profile=job.extraction_profile)
            result = resolved
            if job.verification_endpoint is not None:
                verifier = get_decisions_client({"llm_endpoint": job.verification_endpoint.model_dump()})
                result = await verify_extraction(job.content, resolved, verifier)
    except TimeoutError:
        if budget.expired():
            raise ExtractionBudgetExceeded("HRAG extraction exceeded its time budget") from None
        raise
    logger.info(
        f"HRAG extraction: verification={job.verification_endpoint is not None} quarantined={len(proposals.relations) - len(resolved.relations)} "
        f"rejected={len(resolved.relations) - len(result.relations)} accepted={len(result.relations)}"
    )
    return result


@instrument_job
@http_session_scope()
@task_started
def index_item(index_id: str):
    core = _core_api()
    route = f"/worker/hrag/index/{index_id}"
    payload = core.api_post(route)
    if payload is None:
        raise RuntimeError("HRAG index unavailable")
    if payload.get("skip"):
        return
    try:
        job = IndexJob.model_validate(payload)
    except ValidationError:
        logger.error("HRAG claim payload is invalid; check that Core and Workers run the same version")
        if isinstance(payload.get("token"), str) and isinstance(payload.get("fingerprint"), str):
            _report_failure(core, route, payload["token"], payload["fingerprint"])
        raise RuntimeError("HRAG claim payload is invalid") from None
    try:
        submission = infer(job)
        status = core.api_put_status(route, submission.model_dump(mode="json"))
    except ExtractionBudgetExceeded:
        _report_failure(core, route, job.token, job.fingerprint, "budget_exceeded")
        raise
    except JobTimeoutException:
        _report_failure(core, route, job.token, job.fingerprint)
        raise
    except Exception as exc:
        logger.exception("HRAG indexing failed")
        # A lost callback is recovered by the PostgreSQL lease and periodic reconciliation.
        _report_failure(core, route, job.token, job.fingerprint)
        message = "HRAG indexing failed"
        if isinstance(exc, EmbeddingDimensionMismatch):
            message = EmbeddingDimensionMismatch.public_message
        raise RuntimeError(message) from None
    if status == 409:
        # Content or ownership changed while indexing; the next claim handles the current input.
        logger.info("HRAG result was stale and ignored")
        return
    if status is None or not 200 <= status < 300:
        _report_failure(core, route, job.token, job.fingerprint)
        raise RuntimeError("HRAG submission unavailable")


def _report_failure(core: CoreApi, route: str, token: str, fingerprint: str, failure: IndexFailure = "retryable") -> None:
    try:
        core.api_put(route, IndexSubmission(token=token, fingerprint=fingerprint, failure=failure).model_dump())
    except Exception:
        logger.exception("HRAG failure callback could not reach Core")
