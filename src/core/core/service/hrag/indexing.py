"""PostgreSQL owns index records, leases, generation activation and stale-result checks."""

import hashlib
import json
from datetime import UTC, timedelta
from math import ceil

from flask import current_app
from models.hrag import (
    EMBEDDING_BATCH_SIZE,
    HRAG_EXTRACTION_SCHEMA_VERSION,
    HRAG_SCHEMA_VERSION,
    INDEX_INFERENCE_TIMEOUT,
    IndexStatus,
    IndexSubmission,
    bounded_content,
    extraction_profile,
    input_fingerprint,
    split_content,
)
from sqlalchemy import select, true
from sqlalchemy.orm import defer, selectinload

from core.config import Config
from core.log import logger
from core.managers.db_manager import db
from core.model.hrag import HragGeneration, HragIndex, chunk_embeddings
from core.model.news_item import NewsItem
from core.model.settings import Settings
from core.service.hrag.falkor import available as graph_available
from core.service.hrag.falkor import graph_snapshot, project_graph, prune_graph
from core.service.hrag.stores import save_chunks, vectors_supported
from core.service.task_events import batch_task_changes


PIPELINES = ("embedding", "extraction")
SCAN_BATCH_SIZE = 500
# Items that keep failing inference or graph projection stop retrying until their content changes or an admin reprocesses.
MAX_ATTEMPTS = 8
INDEX_JOB_TIMEOUT = INDEX_INFERENCE_TIMEOUT + 120  # Reserve time for the claim and result submission.
LEASE = timedelta(minutes=15)


class DispatchError(RuntimeError):
    """The scan committed but a queue write failed."""


def current_configuration(pipeline: str, settings: dict, known_dimensions: int | None = None) -> dict | None:
    """known_dimensions stands in for an automatic embedding size while its endpoint check is not current."""
    endpoint = Settings.get_llm_endpoint(pipeline, settings)
    if not endpoint or endpoint["processing_mode"] != "realtime":
        return None
    # Chunk vectors are stored only in PostgreSQL/pgvector; never pay for embeddings that cannot be searched.
    if pipeline == "embedding" and not vectors_supported():
        return None
    endpoint_id = settings.get(f"llm_{pipeline}_endpoint") or settings.get("llm_default_endpoint") or ""
    limit = Config.HRAG_EXTRACTION_LIMIT if pipeline == "extraction" else settings["hrag_embedding_limit"]
    if not 1 <= limit <= 200_000:
        return None
    dimensions = 0
    if pipeline == "embedding":
        from core.service.endpoint_health import get_status

        dimensions = endpoint.get("dimensions") or get_status("llm", endpoint_id, settings).get("embedding_dimensions") or known_dimensions
        if dimensions is None:
            return None
    configuration = {
        "endpoint_id": endpoint_id,
        "base_url": endpoint["base_url"],
        "model": endpoint["model"],
        "api_format": endpoint["api_format"],
        "limit": limit,
        "schema": HRAG_EXTRACTION_SCHEMA_VERSION if pipeline == "extraction" else HRAG_SCHEMA_VERSION,
        "dimensions": dimensions,
    }
    if pipeline == "embedding":
        configuration["title_limit"] = 256
        configuration["automatic_dimensions"] = endpoint.get("dimensions") is None
        configuration["chunking"] = {
            "enabled": settings["hrag_chunking_enabled"],
            "size": settings["hrag_chunk_size"],
            "overlap": settings["hrag_chunk_overlap"],
        }
    if pipeline == "extraction":
        configuration["topic_profiles"] = True
        configuration["reasoning_effort"] = (
            None if settings["hrag_extraction_reasoning_effort"] == "default" else settings["hrag_extraction_reasoning_effort"]
        )
        configuration["verification"] = None
        if settings["hrag_relationship_verification_enabled"]:
            verifier = Settings.get_llm_endpoint("extraction_verification", settings)
            if not verifier or verifier["processing_mode"] != "realtime":
                return None
            configuration["verification"] = {
                "endpoint_id": settings.get("llm_extraction_verification_endpoint") or settings.get("llm_default_endpoint"),
                **{key: verifier[key] for key in ("base_url", "model", "api_format")},
            }
    return configuration


def generation_endpoint(generation: HragGeneration) -> dict | None:
    return _frozen_endpoint(generation.config, generation.pipeline)


def _generation_key(pipeline: str, configuration: dict) -> str:
    return hashlib.sha256(json.dumps({"pipeline": pipeline, **configuration}, sort_keys=True).encode()).hexdigest()


def _maintained(generation: HragGeneration, settings: dict) -> bool:
    """Index the active generation and the current settings' replacement; superseded replacements wait for a revert."""
    if generation.active:
        return True
    # Endpoint rechecks hide the measured size until they finish; a size change still supersedes this build.
    known = generation.config["dimensions"] if generation.config.get("automatic_dimensions") else None
    configuration = current_configuration(generation.pipeline, settings, known)
    return configuration is not None and generation.id == _generation_key(generation.pipeline, configuration)


def _effort_rejected(generation: HragGeneration, settings: dict) -> bool:
    """The endpoint check found that the extraction model rejects this generation's reasoning effort."""
    from core.service.endpoint_health import get_status

    if generation.pipeline != "extraction" or generation.config["reasoning_effort"] is None:
        return False
    current = current_configuration("extraction", settings)
    probed = ("endpoint_id", "base_url", "model", "api_format", "reasoning_effort")
    if current is None or any(current[key] != generation.config[key] for key in probed):
        return False
    return get_status("llm", current["endpoint_id"], settings)["extraction_rejected"]


def generation_verification_endpoint(generation: HragGeneration) -> dict | None:
    configuration = generation.config["verification"]
    return _frozen_endpoint(configuration, "extraction_verification") if configuration else None


def _frozen_endpoint(configuration: dict, feature: str) -> dict | None:
    from models.llm import LLMProvider

    provider = Settings.get_settings().get("llm_endpoints", {}).get(configuration["endpoint_id"])
    if not provider or not provider.get("enabled", True):
        return None
    normalized = LLMProvider.model_validate(provider)
    api_format = configuration["api_format"]
    if api_format not in normalized.feature_formats(feature) or api_format not in normalized.api_formats:
        return None
    endpoint = normalized.for_format(api_format)
    if endpoint["processing_mode"] != "realtime":
        return None
    # Credentials belong to the provider's current destination. A moved endpoint must not
    # send its key to the frozen URL; build a replacement generation instead.
    if endpoint["base_url"].rstrip("/") != configuration["base_url"].rstrip("/"):
        return None
    if feature == "embedding":
        endpoint["dimensions"] = None if configuration.get("automatic_dimensions") else configuration["dimensions"]
    # Freeze the model for this generation; rotate credentials independently.
    return {**endpoint, **{key: configuration[key] for key in ("base_url", "model", "api_format")}}


def fingerprint(item: NewsItem, generation: HragGeneration) -> str:
    identity = generation.id
    if generation.pipeline == "extraction" and generation.config.get("topic_profiles"):
        identity += "\0" + extraction_profile(item.get_classification())
    if title_limit := generation.config.get("title_limit"):
        title = bounded_content(item.title, title_limit)
        identity += f"\0{len(title)}:{title}"
    return input_fingerprint(bounded_content(item.content, generation.config["limit"]), identity)


def result_revision(fingerprint: str, result: dict) -> str:
    return hashlib.sha256(f"{fingerprint}\0{json.dumps(result, sort_keys=True)}".encode()).hexdigest()


def queue_reconciliation(user_id: str | None, **kwargs):
    from core.managers.queue_manager import queue_manager

    meta = {"task": "hrag_reconcile", "user_id": user_id, "name": "Queue HRAG indexing"}
    return queue_manager.enqueue_task("misc", "hrag_reconcile", meta=meta, job_timeout=INDEX_JOB_TIMEOUT, **kwargs)


def reconcile(
    generation_id: str | None = None, reset: bool = False, cursor: str | None = None, scheduled: bool = False, user_id: str | None = None
) -> dict:
    if not Config.HRAG_ENABLED:
        return {"queued": 0}
    snapshot = None
    snapshot_started = HragIndex.utcnow()
    # Graph repair and pruning are corpus-wide; targeted scan continuations skip them.
    if generation_id is None:
        try:
            snapshot = graph_snapshot()
        except Exception:
            logger.exception("HRAG graph reconciliation unavailable")
    # Serialize generation creation and bounded scans across indexing passes.
    db.session.execute(db.select(Settings).with_for_update()).scalar_one()
    settings = Settings.get_settings()
    if scheduled and not settings["hrag_index_interval_minutes"]:
        db.session.rollback()
        return {"queued": 0}
    selected = []
    for pipeline in PIPELINES if generation_id is None else ():
        config = current_configuration(pipeline, settings)
        if not config:
            continue
        new_generation_id = _generation_key(pipeline, config)
        generation = db.session.get(HragGeneration, new_generation_id)
        if generation is None:
            active = db.session.scalar(db.select(HragGeneration.id).where(HragGeneration.pipeline == pipeline, HragGeneration.active))
            generation = HragGeneration.from_dict(
                {"id": new_generation_id, "pipeline": pipeline, "config": config, "active": not active, "cursor": "", "scanned": False}
            )
            db.session.add(generation)
            db.session.flush()
        selected.append(generation.id)
    scope = HragGeneration.id == generation_id if generation_id else db.or_(HragGeneration.id.in_(selected), HragGeneration.active)
    work = []
    for generation in db.session.scalars(select(HragGeneration).where(scope)):
        if not _index_endpoints(generation) or (generation_id and not _maintained(generation, settings)):
            continue
        if generation_id and cursor is not None and generation.cursor != cursor:
            continue
        if reset and generation_id:
            generation.cursor, generation.scanned = "", False
            db.session.execute(
                db.update(HragIndex)
                .where(HragIndex.generation_id == generation_id)
                .values(status="pending", user_id=user_id, token=None, result=None, revision=None, lease_until=None, attempts=0)
            )
        scan_user_id = generation.scan_user_id if generation.cursor else user_id
        page = (
            select(NewsItem, HragIndex)
            .outerjoin(HragIndex, db.and_(HragIndex.news_item_id == NewsItem.id, HragIndex.generation_id == generation.id))
            .options(defer(HragIndex.result))
            .where(NewsItem.id > generation.cursor)
            .order_by(NewsItem.id)
            .limit(SCAN_BATCH_SIZE)
        )
        if generation.config.get("topic_profiles"):
            page = page.options(selectinload(NewsItem.attributes))
        items = db.session.execute(page).all()
        for item, index_record in items:
            expected = fingerprint(item, generation)
            if index_record is None:
                index_record = HragIndex.from_dict(
                    {"news_item_id": item.id, "generation_id": generation.id, "fingerprint": expected, "user_id": scan_user_id}
                )
                db.session.add(index_record)
            elif index_record.fingerprint != expected:
                # The scan read this row unlocked; a worker claim may since have adopted the new input and issued a token.
                db.session.execute(
                    db.update(HragIndex)
                    .where(HragIndex.id == index_record.id, HragIndex.fingerprint == index_record.fingerprint)
                    .values(
                        fingerprint=expected,
                        status="pending",
                        result=None,
                        token=None,
                        user_id=scan_user_id,
                        revision=None,
                        attempts=0,
                        lease_until=None,
                        truncated=len(item.content or "") > generation.config["limit"],
                    )
                    .execution_options(synchronize_session=False)
                )
                db.session.expire(index_record)
                continue
            index_record.truncated = len(item.content or "") > generation.config["limit"]
        generation.cursor = items[-1][0].id if len(items) == SCAN_BATCH_SIZE else ""
        generation.scan_user_id = scan_user_id if generation.cursor else None
        generation.scanned = generation.scanned or not generation.cursor
        work.append((generation.id, generation.pipeline, generation.cursor, generation.scan_user_id))
    if snapshot is not None:
        # Rows accepted after the snapshot may have projections the snapshot cannot contain.
        ready = db.session.execute(
            select(HragIndex.id, HragIndex.revision)
            .join(HragGeneration)
            .where(
                HragGeneration.pipeline == "extraction",
                HragIndex.status == "ready",
                HragIndex.revision.is_not(None),
                HragIndex.updated < snapshot_started,
            )
        )
        for index_id, revision in ready:
            if f"{index_id}:{revision}" not in snapshot:
                db.session.execute(
                    db.update(HragIndex)
                    .where(
                        HragIndex.id == index_id,
                        HragIndex.status == "ready",
                        HragIndex.revision == revision,
                        HragIndex.updated < snapshot_started,
                    )
                    .values(status="pending", user_id=user_id, token=None, lease_until=None, attempts=0)
                )
    db.session.commit()
    queued = _dispatch(work)
    # Pruning is best effort. Authorization never depends on projection cleanup.
    if snapshot is not None:
        try:
            # Results are committed before projection, so keys read after the snapshot cover every current projection in it.
            current = {
                f"{index_id}:{revision}"
                for index_id, revision in db.session.execute(select(HragIndex.id, HragIndex.revision).where(HragIndex.revision.is_not(None)))
            }
            db.session.rollback()
            prune_graph([(key, write_id) for key, write_id in snapshot.items() if key not in current])
        except Exception:
            db.session.rollback()
            logger.exception("HRAG graph cleanup failed")
    return {"queued": queued}


def _index_endpoints(generation: HragGeneration) -> tuple[dict, dict | None] | None:
    if not (endpoint := generation_endpoint(generation)):
        return None
    if generation.pipeline == "embedding":
        return (endpoint, None) if vectors_supported() else None
    if generation.config["schema"] != HRAG_EXTRACTION_SCHEMA_VERSION:
        return None
    verifier = generation_verification_endpoint(generation)
    if generation.config["verification"] is not None and verifier is None:
        return None
    return endpoint, verifier


def resume_pending() -> dict:
    """Worker maintenance resumes interrupted passes, never a new scan."""
    if not Config.HRAG_ENABLED:
        return {"queued": 0}
    settings = Settings.get_settings()
    work = [
        (g.id, g.pipeline, g.cursor, g.scan_user_id)
        for g in db.session.scalars(select(HragGeneration))
        if _maintained(g, settings) and _index_endpoints(g)
    ]
    db.session.rollback()
    return {"queued": _dispatch(work)}


@batch_task_changes()
def _dispatch(work: list[tuple[str, str, str, str | None]]) -> int:
    queued = 0
    for generation_id, _, cursor, user_id in work:
        if cursor:
            if not queue_reconciliation(user_id, generation_id=generation_id, cursor=cursor):
                raise DispatchError("HRAG scan continuation could not be queued")
            queued += 1
    for pipeline in PIPELINES:
        ids = [generation_id for generation_id, kind, _, _ in work if kind == pipeline]
        if ids:
            queued += _dispatch_pending(ids, pipeline)
    return queued


def _dispatch_pending(generation_ids: list[str], pipeline: str, limit: int = 50) -> int:
    from core.managers.queue_manager import queue_manager

    dispatchable = true()
    if pipeline == "extraction":
        if not graph_available():
            return 0
        settings = Settings.get_settings()
        generations = db.session.scalars(select(HragGeneration).where(HragGeneration.id.in_(generation_ids)))
        if rejected := [generation.id for generation in generations if _effort_rejected(generation, settings)]:
            # Stored results replay into the graph without calling the model.
            dispatchable = db.or_(HragIndex.generation_id.not_in(rejected), HragIndex.revision.is_not(None))
    now = HragIndex.utcnow()
    eligible = db.session.scalars(
        select(HragIndex)
        .where(
            HragIndex.generation_id.in_(generation_ids),
            HragIndex.status.in_(("pending", "queued", "running")),
            db.or_(HragIndex.lease_until.is_(None), HragIndex.lease_until <= now),
            dispatchable,
        )
        .order_by(HragIndex.updated, HragIndex.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    jobs = []
    for record in eligible:
        record.status, record.token, record.lease_until = "queued", None, now + LEASE
        jobs.append((record.id, record.user_id))
    db.session.commit()
    queue = "embeddings" if pipeline == "embedding" else "hrag"
    failed = []
    for index_id, user_id in jobs:
        meta = {"task": "hrag_index", "user_id": user_id}
        if not queue_manager.enqueue_task(queue, "hrag_index", meta=meta, index_id=index_id, job_timeout=INDEX_JOB_TIMEOUT, result_ttl=0):
            failed.append(index_id)
    if failed:
        db.session.execute(
            db.update(HragIndex)
            .where(HragIndex.id.in_(failed), HragIndex.status == "queued", HragIndex.lease_until == now + LEASE)
            .values(status="pending", lease_until=None)
        )
        db.session.commit()
        raise DispatchError("HRAG item dispatch failed")
    return len(jobs)


def _continue_indexing(generation: HragGeneration):
    try:
        if _maintained(generation, Settings.get_settings()) and _index_endpoints(generation):
            _dispatch_pending([generation.id], generation.pipeline, limit=1)
    except Exception:
        db.session.rollback()
        logger.exception("HRAG batch dispatch failed; reconciliation will recover pending items")


def _finish(record: HragIndex, generation: HragGeneration, status: str):
    record.status, record.lease_until, record.updated = status, None, HragIndex.utcnow()
    record.user_id = None
    if status == "failed":
        record.token = None
        logger.warning("HRAG item %s failed. Change the input or reprocess the generation to retry.", record.id)
    db.session.commit()
    _continue_indexing(generation)


def claim(index_id: str) -> dict | None:
    if not Config.HRAG_ENABLED:
        return None
    index_record = db.session.scalar(db.select(HragIndex).where(HragIndex.id == index_id).with_for_update())
    if index_record is None or index_record.status in {"ready", "failed"}:
        return None
    if index_record.status != "queued" and index_record.lease_until and index_record.lease_until > HragIndex.utcnow():
        return None
    generation = db.session.get(HragGeneration, index_record.generation_id)
    item = db.session.get(NewsItem, index_record.news_item_id)
    if not generation or not item:
        return None
    endpoints = _index_endpoints(generation)
    settings = Settings.get_settings()
    expected = fingerprint(item, generation)
    # Stored results for unchanged input replay into the graph without calling the model.
    needs_model = index_record.result is None or expected != index_record.fingerprint
    if (
        not endpoints
        or not _maintained(generation, settings)
        or (generation.pipeline == "extraction" and (not graph_available() or (needs_model and _effort_rejected(generation, settings))))
    ):
        index_record.status, index_record.token, index_record.lease_until = "pending", None, None
        db.session.commit()
        return None
    endpoint, verifier = endpoints
    if expected != index_record.fingerprint:
        index_record.fingerprint, index_record.result, index_record.revision, index_record.attempts = expected, None, None, 0
    content = bounded_content(item.content, generation.config["limit"])
    index_record.truncated = len(item.content or "") > generation.config["limit"]
    if not content.strip():
        if generation.pipeline == "embedding":
            save_chunks(index_record.id, [])
        _finish(index_record, generation, "ready")
        return None
    if index_record.attempts >= MAX_ATTEMPTS:
        _finish(index_record, generation, "failed")
        return None
    chunks = []
    if generation.pipeline == "embedding":
        chunks = split_content(content, **generation.config["chunking"])
        # JSON needs up to 24 bytes per finite float plus comma and space, offsets and the submission envelope.
        size = 512 + len(chunks) * (64 + 26 * generation.config["dimensions"])
        seconds = ceil(len(chunks) / EMBEDDING_BATCH_SIZE) * endpoint["timeout"]
        if size > current_app.config["MAX_CONTENT_LENGTH"] or seconds > INDEX_INFERENCE_TIMEOUT:
            logger.warning("HRAG embeddings exceed the request size or time budget. Increase chunk size or lower the indexed content limit.")
            _finish(index_record, generation, "failed")
            return None
    index_record.status, index_record.token = "running", HragIndex.uuid7_str()
    index_record.lease_until = HragIndex.utcnow() + LEASE
    index_record.attempts += 1
    payload = {
        "id": index_record.id,
        "token": index_record.token,
        "fingerprint": index_record.fingerprint,
        "pipeline": generation.pipeline,
        "content": content,
        "extraction_profile": extraction_profile(item.get_classification()),
        "endpoint": endpoint,
        "verification_endpoint": verifier,
        "reasoning_effort": generation.config.get("reasoning_effort"),
        "dimensions": generation.config["dimensions"],
        "cached_result": index_record.result,
        "chunks": [chunk.model_dump() for chunk in chunks],
    }
    if title_limit := generation.config.get("title_limit"):
        payload["title"] = bounded_content(item.title, title_limit)
    db.session.commit()
    return payload


def _retry_item(index_record: HragIndex, generation: HragGeneration, input_changed: bool) -> tuple[dict, int]:
    from core.managers.queue_manager import queue_manager

    delay = 0 if input_changed else min(3600, 30 * 2 ** min(index_record.attempts, 7))
    index_record.status, index_record.token = "pending", None
    index_record.updated = HragIndex.utcnow()
    retry_at = (index_record.updated + timedelta(seconds=delay)).replace(microsecond=0)
    index_record.lease_until = retry_at
    queue = "embeddings" if generation.pipeline == "embedding" else "hrag"
    index_id = index_record.id
    meta = {"task": "hrag_index", "user_id": index_record.user_id}
    db.session.commit()
    if not queue_manager.enqueue_at(
        queue, "hrag_index", retry_at.replace(tzinfo=UTC), meta=meta, index_id=index_id, job_timeout=INDEX_JOB_TIMEOUT, result_ttl=0
    ):
        return {"error": "Retry saved but could not be queued. Worker maintenance will resume it."}, 503
    if input_changed:
        return {"error": "Stale HRAG result"}, 409
    _continue_indexing(generation)
    return {"message": "HRAG retry scheduled"}, 200


def submit(index_id: str, submission: IndexSubmission) -> tuple[dict, int]:
    news_item_id = db.session.scalar(db.select(HragIndex.news_item_id).where(HragIndex.id == index_id))
    if not Config.HRAG_ENABLED or news_item_id is None:
        return {"error": "HRAG index unavailable"}, 404
    # Lock in the same order as NewsItem deletion (item, then cascaded index rows) to avoid deadlocks.
    item = db.session.scalar(db.select(NewsItem).where(NewsItem.id == news_item_id).with_for_update())
    index_record = db.session.scalar(db.select(HragIndex).where(HragIndex.id == index_id).with_for_update())
    if index_record is None:
        return {"error": "HRAG index unavailable"}, 404
    if index_record.token != submission.token or index_record.fingerprint != submission.fingerprint:
        return {"error": "Stale HRAG result"}, 409
    generation = db.session.get(HragGeneration, index_record.generation_id)
    if item is None or generation is None:
        return {"error": "Stale HRAG result"}, 409
    if fingerprint(item, generation) != index_record.fingerprint:
        return _retry_item(index_record, generation, input_changed=True)
    if generation.pipeline == "extraction" and generation.config["schema"] != HRAG_EXTRACTION_SCHEMA_VERSION:
        return {"error": "Stale HRAG extraction schema"}, 409
    if index_record.status == "ready":
        return {"message": "HRAG result already accepted"}, 200
    if submission.failure:
        if submission.failure == "budget_exceeded" or index_record.attempts >= MAX_ATTEMPTS:
            _finish(index_record, generation, "failed")
            return {"message": "HRAG item marked failed"}, 200
        return _retry_item(index_record, generation, input_changed=False)
    content = bounded_content(item.content, generation.config["limit"])
    if generation.pipeline == "extraction":
        if submission.extraction is None or submission.chunks is not None:
            return {"error": "Expected extraction result"}, 400
        try:
            result = submission.extraction.validate_content(content).validate_profile(extraction_profile(item.get_classification()))
        except ValueError:
            return {"error": "Invalid extraction evidence or topic profile"}, 400
        if index_record.result is None:
            # Claims replay stored results, so this one is new and starts its own graph projection attempts.
            index_record.attempts = 0
        index_record.result = result.model_dump()
        index_record.revision = result_revision(index_record.fingerprint, index_record.result)
        # Freeze identifiers before commit expires ORM state. The revision key keeps a stale
        # attempt from replacing the projection of a different accepted result.
        accepted_revision = index_record.revision
        projection = (index_record.id, accepted_revision, item.id, generation.id)
        db.session.commit()
        project_graph(*projection, result)
        # Content can change during graph projection. Never reactivate a stale submission.
        item = db.session.scalar(db.select(NewsItem).where(NewsItem.id == news_item_id).with_for_update())
        index_record = db.session.scalar(db.select(HragIndex).where(HragIndex.id == index_id).with_for_update())
        if (
            item is None
            or index_record is None
            or index_record.token != submission.token
            or index_record.fingerprint != submission.fingerprint
            or index_record.revision != accepted_revision
        ):
            db.session.rollback()
            return {"error": "Stale HRAG result"}, 409
        if fingerprint(item, generation) != index_record.fingerprint:
            return _retry_item(index_record, generation, input_changed=True)
    else:
        if submission.extraction is not None:
            return {"error": "Expected embedding result"}, 400
        expected = split_content(content, **generation.config["chunking"])
        chunks = submission.chunks
        if chunks is None or len(chunks) != len(expected):
            return {"error": "Expected chunk embeddings"}, 400
        if any((chunk.start, chunk.end) != (span.start, span.end) for chunk, span in zip(chunks, expected, strict=True)):
            return {"error": "Invalid chunk offsets"}, 400
        if any(len(chunk.embedding) != generation.config["dimensions"] for chunk in chunks):
            return {"error": "Unexpected embedding dimensions"}, 400
        if not vectors_supported():
            index_record.status, index_record.token, index_record.lease_until = "pending", None, None
            db.session.commit()
            return {"error": "Vector storage unavailable. Worker maintenance will resume indexing."}, 503
        save_chunks(index_record.id, chunks)
        index_record.result, index_record.revision = None, None
    _finish(index_record, generation, "ready")
    return {"message": "HRAG result accepted"}, 200


def index_status(news_item_ids: list[str] | None = None) -> dict:
    generations = []
    settings = Settings.get_settings()
    for generation in db.session.scalars(db.select(HragGeneration).order_by(HragGeneration.created)):
        chunking = generation.config["chunking"] if generation.pipeline == "embedding" else None
        query = select(HragIndex.status, db.func.count()).where(HragIndex.generation_id == generation.id)
        if news_item_ids:
            query = query.where(HragIndex.news_item_id.in_(news_item_ids))
        counts = dict(db.session.execute(query.group_by(HragIndex.status)).all())
        generations.append(
            {
                "id": generation.id,
                "pipeline": generation.pipeline,
                "active": generation.active,
                "model": generation.config["model"],
                "scanned": generation.scanned,
                "counts": counts,
                "maintained": bool(_index_endpoints(generation)) and _maintained(generation, settings),
                "chunk_size": chunking["size"] if chunking else None,
                "chunk_overlap": chunking["overlap"] if chunking else None,
                "chunking_enabled": chunking["enabled"] if chunking else None,
                "content_limit": generation.config["limit"],
            }
        )
    errors = []
    if Config.HRAG_ENABLED and current_configuration("extraction", settings) is None:
        errors.append(
            "Assign compatible realtime extraction and Decisions verification endpoints, or disable relationship verification."
            if settings["hrag_relationship_verification_enabled"]
            else "Assign a compatible realtime HRAG extraction endpoint in LLM Endpoints."
        )
    elif Config.HRAG_ENABLED:
        from core.service.endpoint_health import get_status

        endpoint_id = Settings.get_llm_endpoint_id("extraction", settings)
        if endpoint_id and endpoint_id in settings["llm_endpoints"] and get_status("llm", endpoint_id, settings)["extraction_rejected"]:
            errors.append(
                "The extraction model rejected the HRAG extraction reasoning effort, so extraction is paused. Set it to Default in Chat settings, or assign a model that supports it."
            )
    if Config.HRAG_ENABLED and not graph_available():
        errors.append("FalkorDB is unreachable. Graph indexing is paused and Chat answers use passage evidence only.")
    if Config.HRAG_ENABLED and not vectors_supported():
        errors.append("Semantic search requires PostgreSQL with pgvector. Install it and restart Core.")
    elif Config.HRAG_ENABLED and current_configuration("embedding", settings) is None:
        errors.append("Assign an embedding endpoint and wait for its dimension check to complete. Save the endpoint to run the check again.")
    return IndexStatus(enabled=Config.HRAG_ENABLED, generations=generations, configuration_errors=errors).model_dump()


def activate(generation_id: str) -> tuple[dict, int]:
    """Activate a scanned generation whose recorded items are all settled; later items index on the next pass."""
    db.session.execute(db.select(Settings).with_for_update()).scalar_one()
    generation = db.session.get(HragGeneration, generation_id)
    if not generation or not generation.scanned:
        return {"error": "Generation backfill is incomplete"}, 409
    if not _index_endpoints(generation):
        return {"error": "Generation is unavailable; configure its endpoint or build a current extraction generation"}, 409
    states = set(db.session.scalars(select(HragIndex.status).where(HragIndex.generation_id == generation.id).distinct()))
    if states - {"ready", "failed"}:
        return {"error": "Generation backfill is incomplete"}, 409
    if states == {"failed"}:
        return {"error": "Cannot activate this generation because every item failed"}, 409
    if generation.pipeline == "embedding":
        passages = select(HragIndex.id).join(chunk_embeddings).where(HragIndex.status == "ready").limit(1)
        if not db.session.scalar(passages.where(HragIndex.generation_id == generation.id)) and db.session.scalar(
            passages.join(HragGeneration).where(HragGeneration.active, HragGeneration.pipeline == "embedding")
        ):
            return {"error": "Cannot replace a searchable generation with one that has no indexed passages"}, 409
    db.session.execute(db.update(HragGeneration).where(HragGeneration.pipeline == generation.pipeline).values(active=False))
    generation.active = True
    db.session.commit()
    return {"message": "HRAG generation activated"}, 200


def reprocess(generation_id: str, user_id: str) -> tuple[dict, int]:
    generation = db.session.get(HragGeneration, generation_id)
    if not generation:
        return {"error": "Generation not found"}, 404
    if not _index_endpoints(generation):
        return {"error": "Generation is unavailable; configure its endpoint or build a current extraction generation"}, 409
    if not _maintained(generation, Settings.get_settings()):
        return {"error": "Only the active generation or the one matching current settings can be reprocessed"}, 409
    db.session.rollback()
    # The worker-owned pass resets results, so a failed enqueue leaves ready evidence intact.
    if not queue_reconciliation(user_id, generation_id=generation_id, reset=True):
        return {"error": "HRAG reprocessing could not be queued; retry the action"}, 503
    return {"message": "HRAG reprocessing scheduled"}, 200


def retry_failed(generation_id: str, user_id: str) -> tuple[dict, int]:
    """Give failed items fresh attempts after an administrator fixes the cause; ready results stay searchable."""
    generation = db.session.get(HragGeneration, generation_id)
    if not generation:
        return {"error": "Generation not found"}, 404
    if not _index_endpoints(generation):
        return {"error": "Generation is unavailable; configure its endpoint or build a current extraction generation"}, 409
    if not _maintained(generation, Settings.get_settings()):
        return {"error": "Only the active generation or the one matching current settings can retry failed items"}, 409
    db.session.execute(
        db.update(HragIndex)
        .where(HragIndex.generation_id == generation.id, HragIndex.status == "failed")
        .values(status="pending", attempts=0, token=None, lease_until=None, user_id=user_id)
    )
    db.session.commit()
    try:
        _dispatch_pending([generation.id], generation.pipeline)
    except DispatchError:
        logger.exception("HRAG retry dispatch failed; worker maintenance will resume pending items")
        return {"error": "Failed items were reset but could not be queued. Worker maintenance will resume them."}, 503
    return {"message": "Failed HRAG items queued for retry"}, 200
