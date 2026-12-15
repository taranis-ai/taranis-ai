"""PostgreSQL owns index records, leases, generation activation and stale-result checks."""

import hashlib
import json
from datetime import datetime, timedelta

from models.hrag import (
    HRAG_EXTRACTION_SCHEMA_VERSION,
    HRAG_SCHEMA_VERSION,
    EmbeddingSettings,
    IndexStatus,
    IndexSubmission,
    bounded_content,
    extraction_profile,
    input_fingerprint,
    split_content,
)
from sqlalchemy import select

from core.config import Config
from core.log import logger
from core.managers.db_manager import db
from core.model.hrag import HragGeneration, HragIndex
from core.model.news_item import NewsItem
from core.model.settings import Settings
from core.service.hrag.falkor import available as graph_available
from core.service.hrag.falkor import graph_snapshot, project_graph, prune_graph
from core.service.hrag.stores import save_chunks, vectors_supported


PIPELINES = ("embedding", "extraction")
SCAN_BATCH_SIZE = 500
# Items that keep failing stop consuming provider calls until their content changes or an admin reprocesses.
MAX_ATTEMPTS = 8
# FalkorDB availability is cached for 30 seconds; paused extraction checks again after this delay.
GRAPH_RETRY_DELAY = timedelta(minutes=1)
# A claim wakes its item shortly after the lease ends, so a crashed worker cannot strand it in manual mode.
LEASE_RECOVERY_DELAY = timedelta(seconds=30)


def current_configuration(pipeline: str, settings: dict) -> dict | None:
    endpoint = Settings.get_llm_endpoint(pipeline, settings)
    if not endpoint or endpoint["processing_mode"] != "realtime":
        return None
    # Chunk vectors are stored only in PostgreSQL/pgvector; never pay for embeddings that cannot be searched.
    if pipeline == "embedding" and not vectors_supported():
        return None
    endpoint_id = settings.get(f"llm_{pipeline}_endpoint") or settings.get("llm_default_endpoint") or ""
    embedding_settings = EmbeddingSettings.model_validate(settings)
    limit = Config.HRAG_EXTRACTION_LIMIT if pipeline == "extraction" else embedding_settings.hrag_embedding_limit
    if not 1 <= limit <= 200_000:
        return None
    dimensions = 0
    if pipeline == "embedding":
        from core.service.endpoint_health import get_status

        dimensions = endpoint.get("dimensions") or get_status("llm", endpoint_id, settings["llm_endpoints"][endpoint_id]).get(
            "embedding_dimensions"
        )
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
            "enabled": embedding_settings.hrag_chunking_enabled,
            "size": embedding_settings.hrag_chunk_size,
            "overlap": embedding_settings.hrag_chunk_overlap,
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


def reconcile(generation_id: str | None = None, reset: bool = False, cursor: str | None = None) -> dict:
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
    if reset and generation_id and (generation := db.session.get(HragGeneration, generation_id)) and _can_index(generation):
        generation.cursor, generation.scanned = "", False
        db.session.execute(
            db.update(HragIndex)
            .where(HragIndex.generation_id == generation_id)
            .values(status="pending", token=None, result=None, revision=None, lease_until=None, retry_after=None, attempts=0)
        )
    selected = []
    for pipeline in PIPELINES if generation_id is None else ():
        config = current_configuration(pipeline, settings)
        if not config:
            continue
        new_generation_id = hashlib.sha256(json.dumps({"pipeline": pipeline, **config}, sort_keys=True).encode()).hexdigest()
        generation = db.session.get(HragGeneration, new_generation_id)
        if generation is None:
            active = db.session.scalar(db.select(HragGeneration.id).where(HragGeneration.pipeline == pipeline, HragGeneration.active))
            generation = HragGeneration.from_dict(
                {"id": new_generation_id, "pipeline": pipeline, "config": config, "active": not active, "cursor": "", "scanned": False}
            )
            db.session.add(generation)
            db.session.flush()
        selected.append(generation.id)
    generations = list(
        db.session.scalars(
            db.select(HragGeneration).where(
                HragGeneration.id == generation_id if generation_id else db.or_(HragGeneration.id.in_(selected), HragGeneration.active)
            )
        )
    )
    generations = [generation for generation in generations if _can_index(generation)]
    continuations = []
    for generation in generations:
        # A continuation whose cursor another pass already advanced must not start a second scan chain.
        if generation_id and cursor is not None and generation.cursor != cursor:
            continue
        items = list(
            db.session.scalars(db.select(NewsItem).where(NewsItem.id > generation.cursor).order_by(NewsItem.id).limit(SCAN_BATCH_SIZE))
        )
        for item in items:
            expected = fingerprint(item, generation)
            index_record = db.session.scalar(
                db.select(HragIndex).where(HragIndex.news_item_id == item.id, HragIndex.generation_id == generation.id)
            )
            if index_record is None:
                index_record = HragIndex.from_dict(
                    {"news_item_id": item.id, "generation_id": generation.id, "fingerprint": expected, "status": "pending"}
                )
                db.session.add(index_record)
            elif index_record.fingerprint != expected:
                index_record.fingerprint, index_record.status, index_record.result, index_record.token = expected, "pending", None, None
                index_record.revision = None
                index_record.attempts, index_record.retry_after, index_record.lease_until = 0, None, None
            index_record.truncated = len(item.content or "") > generation.config["limit"]
        generation.cursor = items[-1].id if len(items) == SCAN_BATCH_SIZE else ""
        generation.scanned = generation.scanned or len(items) < SCAN_BATCH_SIZE
        if generation.cursor:
            continuations.append((generation.id, generation.cursor))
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
            if f"{index_id}:{revision}" not in snapshot[0]:
                db.session.execute(
                    db.update(HragIndex)
                    .where(
                        HragIndex.id == index_id,
                        HragIndex.status == "ready",
                        HragIndex.revision == revision,
                        HragIndex.updated < snapshot_started,
                    )
                    .values(status="pending", token=None, lease_until=None)
                )
    generation_ids = {pipeline: [generation.id for generation in generations if generation.pipeline == pipeline] for pipeline in PIPELINES}
    db.session.commit()
    queued = sum(_dispatch_pending(ids) for ids in generation_ids.values())
    from core.managers.queue_manager import queue_manager

    continuation_failed = False
    for continuation, next_cursor in continuations:
        if queue_manager.enqueue_task("misc", "hrag_reconcile", generation_id=continuation, cursor=next_cursor, job_timeout=720):
            queued += 1
        else:
            continuation_failed = True
    if continuation_failed:
        raise RuntimeError("HRAG scan continuation could not be queued")
    # Pruning is best effort. Authorization never depends on projection cleanup.
    if snapshot is not None:
        try:
            # Results are committed before projection, so keys read after the snapshot cover every current projection in it.
            current = {
                index_record.graph_key
                for index_record in db.session.scalars(
                    db.select(HragIndex).join(HragGeneration).where(HragGeneration.pipeline == "extraction", HragIndex.revision.is_not(None))
                )
            }
            db.session.rollback()
            prune_graph(sorted(snapshot[0] - current), snapshot[1])
        except Exception:
            db.session.rollback()
            logger.exception("HRAG graph cleanup failed")
    return {"queued": queued}


def _can_index(generation: HragGeneration) -> bool:
    return bool(
        generation_endpoint(generation)
        and (generation.pipeline != "extraction" or generation.config["schema"] == HRAG_EXTRACTION_SCHEMA_VERSION)
        and (generation.pipeline == "embedding" or generation.config["verification"] is None or generation_verification_endpoint(generation))
    )


def _defer_for_graph(index_record: HragIndex, now: datetime) -> tuple[str, datetime, str]:
    """Extraction results cannot be projected without FalkorDB: retry later instead of paying for them now."""
    index_record.status, index_record.token, index_record.lease_until = "pending", None, None
    index_record.retry_after = retry_after = now + GRAPH_RETRY_DELAY
    return index_record.id, retry_after, "hrag"


def _schedule_graph_retries(retries: list[tuple[str, datetime, str]]):
    # A lost wakeup is recovered by the next indexing pass or restore_pending_wakeups.
    scheduled = [_schedule_retry(*retry) for retry in retries]  # Schedule every retry, even after one fails.
    if not all(scheduled):
        logger.warning("HRAG extraction retry could not be queued while FalkorDB is unreachable")


def _dispatch_pending(generation_ids: list[str], limit: int = 50) -> int:
    if not Config.HRAG_ENABLED or not generation_ids:
        return 0
    generations = db.session.scalars(db.select(HragGeneration).where(HragGeneration.id.in_(generation_ids)))
    pipelines = {generation.id: generation.pipeline for generation in generations if _can_index(generation)}
    graph_paused = "extraction" in pipelines.values() and not graph_available()
    now = HragIndex.utcnow()
    eligible = db.session.scalars(
        db.select(HragIndex)
        .where(
            HragIndex.generation_id.in_(pipelines),
            HragIndex.status.not_in(("ready", "failed")),
            db.or_(HragIndex.lease_until.is_(None), HragIndex.lease_until < now),
            db.or_(HragIndex.retry_after.is_(None), HragIndex.retry_after <= now),
        )
        .order_by(HragIndex.updated, HragIndex.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    jobs = []
    deferred = []
    for index_record in eligible:
        if graph_paused and pipelines[index_record.generation_id] == "extraction":
            deferred.append(_defer_for_graph(index_record, now))
            continue
        index_record.status, index_record.token = "queued", None
        index_record.lease_until = now + timedelta(minutes=15)
        jobs.append(
            ("embeddings" if pipelines[index_record.generation_id] == "embedding" else "hrag", index_record.id, index_record.lease_until)
        )
    db.session.commit()
    _schedule_graph_retries(deferred)
    from core.managers.queue_manager import queue_manager

    queued = 0
    for queue, index_id, lease_until in jobs:
        if queue_manager.enqueue_task(queue, "hrag_index", index_id=index_id, job_timeout=720, result_ttl=0):
            queued += 1
        else:
            db.session.execute(
                db.update(HragIndex)
                .where(HragIndex.id == index_id, HragIndex.status == "queued", HragIndex.lease_until == lease_until)
                .values(lease_until=None)
            )
            db.session.commit()
    return queued


def _schedule_retry(index_id: str, retry_after, queue: str):
    """Wake a deferred item even when no recurring indexing pass is configured."""
    from datetime import UTC

    from core.managers.queue_manager import queue_manager

    return queue_manager.enqueue_at(queue, "hrag_index", retry_after.replace(tzinfo=UTC), index_id=index_id, job_timeout=720, result_ttl=0)


def restore_pending_wakeups() -> bool:
    """Resume only in-flight work after a broker outage, including in manual mode."""
    from core.managers.queue_manager import queue_manager

    for generation_id, cursor in db.session.execute(select(HragGeneration.id, HragGeneration.cursor).where(HragGeneration.cursor != "")):
        if not queue_manager.enqueue_task("misc", "hrag_reconcile", generation_id=generation_id, cursor=cursor, job_timeout=720):
            return False
    unfinished = (
        select(HragIndex.id, HragIndex.retry_after, HragIndex.lease_until, HragGeneration.pipeline)
        .join(HragGeneration)
        .where(HragIndex.status.in_(("pending", "queued", "running")))
    )
    now = HragIndex.utcnow()
    for index_id, retry_after, lease_until, pipeline in db.session.execute(unfinished.execution_options(yield_per=100)):
        wake_at = max(now, lease_until or now, retry_after or now)
        if not _schedule_retry(index_id, wake_at, "embeddings" if pipeline == "embedding" else "hrag"):
            return False
    return True


def _continue_indexing(generation_id: str):
    try:
        _dispatch_pending([generation_id], limit=1)
    except Exception:
        db.session.rollback()
        logger.exception("HRAG batch dispatch failed; reconciliation will recover pending items")


def claim(index_id: str) -> dict | None:
    if not Config.HRAG_ENABLED:
        return None
    index_record = db.session.scalar(db.select(HragIndex).where(HragIndex.id == index_id).with_for_update())
    if index_record is None or index_record.status in {"ready", "failed"}:
        return None
    if index_record.status == "running" and index_record.lease_until and index_record.lease_until > HragIndex.utcnow():
        return None
    if index_record.retry_after and index_record.retry_after > HragIndex.utcnow() + timedelta(seconds=5):
        return None
    generation = db.session.get(HragGeneration, index_record.generation_id)
    item = db.session.get(NewsItem, index_record.news_item_id)
    if not generation or not item or not (endpoint := generation_endpoint(generation)):
        return None
    if generation.pipeline == "extraction" and generation.config["schema"] != HRAG_EXTRACTION_SCHEMA_VERSION:
        return None
    if generation.pipeline == "extraction" and not graph_available():
        retry = _defer_for_graph(index_record, HragIndex.utcnow())
        db.session.commit()
        _schedule_graph_retries([retry])
        return None
    verification_endpoint = generation_verification_endpoint(generation) if generation.pipeline == "extraction" else None
    if generation.pipeline == "extraction" and generation.config["verification"] is not None and verification_endpoint is None:
        return None
    expected = fingerprint(item, generation)
    if expected != index_record.fingerprint:
        index_record.fingerprint, index_record.result, index_record.revision, index_record.attempts = expected, None, None, 0
    content = bounded_content(item.content, generation.config["limit"])
    index_record.truncated = len(item.content or "") > generation.config["limit"]
    if not content.strip():
        index_record.status, index_record.result, index_record.revision, index_record.lease_until = "ready", None, None, None
        db.session.commit()
        _continue_indexing(generation.id)
        return None
    index_record.status, index_record.token = "running", HragIndex.uuid7_str()
    index_record.lease_until = HragIndex.utcnow() + timedelta(minutes=15)
    index_record.attempts += 1
    payload = {
        "id": index_record.id,
        "token": index_record.token,
        "fingerprint": index_record.fingerprint,
        "pipeline": generation.pipeline,
        "content": content,
        "extraction_profile": extraction_profile(item.get_classification()),
        "endpoint": endpoint,
        "verification_endpoint": verification_endpoint,
        "reasoning_effort": generation.config.get("reasoning_effort"),
        "dimensions": generation.config["dimensions"],
        "cached_result": index_record.result,
        "chunks": [chunk.model_dump() for chunk in split_content(content, **generation.config["chunking"])]
        if generation.pipeline == "embedding"
        else [],
    }
    if title_limit := generation.config.get("title_limit"):
        payload["title"] = bounded_content(item.title, title_limit)
    recovery = (
        index_record.id,
        index_record.lease_until + LEASE_RECOVERY_DELAY,
        "embeddings" if generation.pipeline == "embedding" else "hrag",
    )
    db.session.commit()
    # A finished item ignores this wakeup; an expired lease is claimed again. Indexing passes also recover a lost wakeup.
    if not _schedule_retry(*recovery):
        logger.warning("HRAG lease recovery could not be queued")
    return payload


def _retry_item(index_record: HragIndex, generation: HragGeneration, input_changed: bool) -> tuple[dict, int]:
    # A new input gets a fresh claim immediately. Only failures against the same input back off.
    delay = 0 if input_changed else min(3600, 30 * 2 ** min(index_record.attempts, 7))
    index_record.status, index_record.token = "pending", None
    index_record.lease_until = None
    index_record.updated = HragIndex.utcnow()
    index_record.retry_after = index_record.updated + timedelta(seconds=delay)
    retry = (index_record.id, index_record.retry_after, "embeddings" if generation.pipeline == "embedding" else "hrag")
    db.session.commit()
    if not _schedule_retry(*retry):
        return {"error": "Retry saved but could not be queued. Restore the queue or start indexing after the retry time."}, 503
    if input_changed:
        return {"error": "Stale HRAG result"}, 409
    _continue_indexing(generation.id)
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
    if submission.failed and index_record.attempts >= MAX_ATTEMPTS:
        index_record.status, index_record.lease_until, index_record.retry_after = "failed", None, None
        index_record.updated = HragIndex.utcnow()
        db.session.commit()
        logger.warning("HRAG item failed repeatedly; reprocess the generation or change its content to retry")
        _continue_indexing(generation.id)
        return {"message": "HRAG item marked failed"}, 200
    if submission.failed:
        return _retry_item(index_record, generation, input_changed=False)
    content = bounded_content(item.content, generation.config["limit"])
    if generation.pipeline == "extraction":
        if submission.extraction is None or submission.chunks is not None:
            return {"error": "Expected extraction result"}, 400
        try:
            result = submission.extraction.validate_content(content).validate_profile(extraction_profile(item.get_classification()))
        except ValueError:
            return {"error": "Invalid extraction evidence or topic profile"}, 400
        index_record.result = result.model_dump()
        index_record.revision = result_revision(index_record.fingerprint, index_record.result)
        # Freeze identifiers before commit expires ORM state. The revision key keeps a stale
        # attempt from replacing the projection of a different accepted result.
        accepted_revision = index_record.revision
        projection = (index_record.id, accepted_revision, item.id, generation.id)
        db.session.commit()
        project_graph(*projection, result)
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
        save_chunks(index_record.id, chunks)
        index_record.result, index_record.revision = None, None
        accepted_revision = None
    # Content can change during graph projection. Never reactivate a stale submission.
    db.session.flush()
    db.session.expire_all()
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
    index_record.status, index_record.lease_until, index_record.retry_after = "ready", None, None
    index_record.updated = HragIndex.utcnow()
    db.session.commit()
    _continue_indexing(generation.id)
    return {"message": "HRAG result accepted"}, 200


def index_status(news_item_ids: list[str] | None = None) -> dict:
    generations = []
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
                "chunk_size": chunking["size"] if chunking else None,
                "chunk_overlap": chunking["overlap"] if chunking else None,
                "chunking_enabled": chunking["enabled"] if chunking else None,
                "content_limit": generation.config["limit"],
            }
        )
    errors = []
    settings = Settings.get_settings()
    if Config.HRAG_ENABLED and current_configuration("extraction", settings) is None:
        errors.append(
            "Assign compatible realtime extraction and Decisions verification endpoints, or disable relationship verification."
            if settings["hrag_relationship_verification_enabled"]
            else "Assign a compatible realtime HRAG extraction endpoint in LLM Endpoints."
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
    if not _can_index(generation):
        return {"error": "Generation is unavailable; configure its endpoint or build a current extraction generation"}, 409
    unsettled = db.session.scalar(
        db.select(db.func.count())
        .select_from(HragIndex)
        .where(HragIndex.generation_id == generation.id, HragIndex.status.not_in(("ready", "failed")))
    )
    if unsettled:
        return {"error": "Generation backfill is incomplete"}, 409
    db.session.execute(db.update(HragGeneration).where(HragGeneration.pipeline == generation.pipeline).values(active=False))
    generation.active = True
    db.session.commit()
    return {"message": "HRAG generation activated"}, 200


def reprocess(generation_id: str) -> tuple[dict, int]:
    generation = db.session.get(HragGeneration, generation_id)
    if not generation:
        return {"error": "Generation not found"}, 404
    if not _can_index(generation):
        return {"error": "Generation is unavailable; configure its endpoint or build a current extraction generation"}, 409
    db.session.rollback()
    from core.managers.queue_manager import queue_manager

    # The worker-owned pass resets results, so a failed enqueue leaves ready evidence intact.
    if not queue_manager.enqueue_task("misc", "hrag_reconcile", generation_id=generation_id, reset=True, job_timeout=720):
        return {"error": "HRAG reprocessing could not be queued; retry the action"}, 503
    return {"message": "HRAG reprocessing scheduled"}, 200
