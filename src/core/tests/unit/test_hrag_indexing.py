from datetime import timedelta
from unittest.mock import Mock

import pytest
from models.hrag import ChunkEmbedding, CompactExtractionResult, EvidenceReference, ExtractionResult, IndexJob, IndexSubmission

from core.config import Config
from core.managers.db_manager import db
from core.model.hrag import HragGeneration, HragIndex, chunk_embeddings
from core.model.news_item_attribute import NewsItemAttribute
from core.model.settings import Settings
from core.service.hrag import indexing
from core.service.hrag.retrieval import evidence_from_reference
from tests.application.support.builders import build_news_item_payload, create_story


@pytest.fixture
def configured_index(isolated_commits, monkeypatch):
    monkeypatch.setattr(Config, "HRAG_ENABLED", True)
    settings = Settings.with_defaults(
        {
            "llm_endpoints": {
                "extract": {
                    "name": "Extraction",
                    "base_url": "https://example.invalid/v1",
                    "api_formats": {"chat_completions": {"model": "extract"}},
                    "enabled": True,
                },
                "embed": {
                    "name": "Embedding",
                    "base_url": "https://example.invalid/v1",
                    "api_formats": {"embeddings": {"model": "embed", "dimensions": 3}},
                    "enabled": True,
                },
                "verify": {
                    "name": "Verification",
                    "base_url": "https://example.invalid/v1",
                    "api_formats": {"systemone": {"model": "verify"}},
                    "enabled": True,
                },
            },
            "llm_extraction_endpoint": "extract",
            "llm_embedding_endpoint": "embed",
            "llm_extraction_verification_endpoint": "verify",
            "hrag_relationship_verification_enabled": True,
        }
    )
    monkeypatch.setattr(Settings, "get_settings", classmethod(lambda cls: settings))
    monkeypatch.setattr("core.managers.queue_manager.queue_manager.enqueue_task", Mock(return_value=True))
    monkeypatch.setattr("core.managers.queue_manager.queue_manager.enqueue_at", Mock(return_value=True))
    monkeypatch.setattr(indexing, "vectors_supported", lambda: True)
    monkeypatch.setattr(indexing, "graph_available", lambda: True)
    monkeypatch.setattr(indexing, "prune_graph", Mock())
    monkeypatch.setattr(indexing, "project_graph", Mock())
    monkeypatch.setattr(
        indexing, "graph_snapshot", lambda: {w.graph_key: "write" for w in db.session.scalars(db.select(HragIndex)) if w.revision}
    )
    chunk_embeddings.create(isolated_commits.get_bind())
    return settings


def test_durable_index_lifecycle_cutoffs_retries_and_generations(configured_index):
    story = create_story(news_items=[build_news_item_payload(content="a" * 10000 + "b" * 10000)])
    item = story.news_items[0]
    indexing.reconcile()
    from core.managers.queue_manager import queue_manager

    assert {call.args[0] for call in queue_manager.enqueue_task.call_args_list} == {"embeddings", "hrag"}
    indexes = {
        db.session.get(HragGeneration, w.generation_id).pipeline: w
        for w in db.session.scalars(db.select(HragIndex).where(HragIndex.news_item_id == item.id))
    }
    extraction, embedding = indexes["extraction"], indexes["embedding"]
    assert db.session.get(HragGeneration, extraction.generation_id).config["schema"] == "v7"
    assert db.session.get(HragGeneration, embedding.generation_id).config["schema"] == "v2"
    assert db.session.get(HragGeneration, embedding.generation_id).config["limit"] == 10000
    original = {kind: index_record.fingerprint for kind, index_record in indexes.items()}
    job = indexing.claim(extraction.id)
    assert job and indexing.claim(extraction.id) is None
    assert job["reasoning_effort"] == "low"
    assert job["extraction_profile"] == "cybersecurity"
    assert job["verification_endpoint"]["model"] == "verify"
    initial = CompactExtractionResult.model_validate({"entities": [{"id": "a", "name": "a", "type": "ORG"}]}).resolve(job["content"])
    result = IndexSubmission(token=job["token"], fingerprint=job["fingerprint"], extraction=initial)
    assert indexing.submit(extraction.id, result)[1] == 200
    assert indexing.submit(extraction.id, result)[1] == 200
    reference = EvidenceReference(citation="G1", index_id=extraction.id, fingerprint=extraction.fingerprint, revision=extraction.revision)
    authorized = {extraction.id: (extraction, db.session.get(HragGeneration, extraction.generation_id), item)}
    assert evidence_from_reference(reference, authorized).quote == "a"
    # Citations never resolve against a different accepted result, including references saved without a revision.
    assert evidence_from_reference(reference.model_copy(update={"revision": "other"}), authorized) is None
    assert evidence_from_reference(reference.model_copy(update={"revision": None}), authorized) is None
    extraction.result = {"entities": [{**initial.entities[0].model_dump(), "evidence": {"start": 0, "end": 1, "quote": "x"}}]}
    assert evidence_from_reference(reference, authorized) is None
    extraction.result = initial.model_dump()
    item.title, item.review = "Edited title", "Reviewed"
    item.content += "Outside both cutoffs"
    db.session.commit()
    indexing.reconcile()
    assert extraction.fingerprint == original["extraction"]
    assert embedding.fingerprint != original["embedding"]
    original["embedding"] = embedding.fingerprint
    assert extraction.status == "ready"

    classification = NewsItemAttribute(key="classification", value="general news")
    item.attributes.append(classification)
    db.session.commit()
    assert indexing.submit(extraction.id, result)[1] == 409
    db.session.rollback()
    indexing.reconcile()
    assert extraction.fingerprint != original["extraction"]
    assert embedding.fingerprint == original["embedding"]
    job = indexing.claim(extraction.id)
    assert job["extraction_profile"] == "general"
    cyber_only = CompactExtractionResult.model_validate(
        {
            "entities": [{"id": "a", "name": "a", "type": "ORG"}, {"id": "b", "name": "b", "type": "ORG"}],
            "relations": [{"source_id": "a", "target_id": "b", "type": "ATTACKS", "quote": "a", "assertion": "affirmed"}],
        }
    ).resolve(job["content"])
    assert (
        indexing.submit(extraction.id, IndexSubmission(token=job["token"], fingerprint=job["fingerprint"], extraction=cyber_only))[1] == 400
    )
    result = IndexSubmission(token=job["token"], fingerprint=job["fingerprint"], extraction=ExtractionResult())
    assert indexing.submit(extraction.id, result)[1] == 200
    original["extraction"] = extraction.fingerprint
    classification.value = "other"
    db.session.commit()
    indexing.reconcile()
    assert extraction.status == "ready" and extraction.fingerprint == original["extraction"]

    item.content = "a" * 10000 + "changed inside extraction"
    db.session.commit()
    indexing.reconcile(user_id="admin")
    assert embedding.fingerprint == original["embedding"]
    assert extraction.fingerprint != original["extraction"]
    assert indexing.submit(extraction.id, result)[1] == 409
    db.session.rollback()
    # Simulate a lost RQ job and an expired durable lease.
    extraction.lease_until = HragIndex.utcnow() - timedelta(seconds=1)
    db.session.commit()
    assert indexing.resume_pending()["queued"] >= 1
    fresh = indexing.claim(extraction.id)
    item.content += " edited during extraction"
    db.session.commit()
    stale = IndexSubmission(token=fresh["token"], fingerprint=fresh["fingerprint"], extraction=ExtractionResult())
    assert indexing.submit(extraction.id, stale)[1] == 409
    assert extraction.status == "pending" and extraction.lease_until <= HragIndex.utcnow()
    assert queue_manager.enqueue_at.call_args.kwargs["index_id"] == extraction.id
    assert queue_manager.enqueue_at.call_args.kwargs["meta"]["user_id"] == "admin"
    fresh = indexing.claim(extraction.id)
    assert fresh["content"] == item.content
    assert indexing.submit(extraction.id, stale)[1] == 409 and extraction.token == fresh["token"]
    failure = IndexSubmission(token=fresh["token"], fingerprint=fresh["fingerprint"], failure="retryable")
    queue_manager.enqueue_at.return_value = False
    assert indexing.submit(extraction.id, failure)[1] == 503
    queue_manager.enqueue_at.return_value = True
    indexing.resume_pending()
    assert extraction.status == "pending" and extraction.lease_until > HragIndex.utcnow()
    assert indexing.claim(extraction.id) is None
    extraction.lease_until, extraction.attempts = None, indexing.MAX_ATTEMPTS - 1
    db.session.commit()
    fresh = indexing.claim(extraction.id)
    failure = IndexSubmission(token=fresh["token"], fingerprint=fresh["fingerprint"], failure="retryable")
    assert indexing.submit(extraction.id, failure)[1] == 200
    assert extraction.status == "failed" and indexing.claim(extraction.id) is None

    configured_index["llm_endpoints"]["embed"]["api_formats"]["embeddings"]["dimensions"] = 2
    indexing.reconcile()
    generations = list(db.session.scalars(db.select(HragGeneration).where(HragGeneration.pipeline == "embedding")))
    assert len(generations) == 2
    pending = next(g for g in generations if not g.active)
    assert pending.config["dimensions"] == 2
    active_embedding = db.session.get(HragGeneration, embedding.generation_id)
    assert active_embedding.active and active_embedding.config["dimensions"] == 3
    assert indexing.generation_endpoint(active_embedding)["dimensions"] == 3
    pending_index = db.session.scalar(db.select(HragIndex).where(HragIndex.generation_id == pending.id, HragIndex.news_item_id == item.id))
    assert indexing.claim(pending_index.id)["dimensions"] == 2
    assert indexing.activate(pending.id)[1] == 409
    db.session.rollback()
    # A worker killed on its last attempt cannot send a failure callback.
    pending_index.lease_until, pending_index.attempts = HragIndex.utcnow(), indexing.MAX_ATTEMPTS
    db.session.commit()
    indexing.resume_pending()
    assert indexing.claim(pending_index.id) is None and pending_index.status == "failed"
    configured_index["llm_endpoints"]["verify"]["api_key"] = "rotated-key"
    configured_index["llm_endpoints"]["verify"]["api_formats"]["systemone"]["model"] = "replacement-verifier"
    configured_index["hrag_extraction_reasoning_effort"] = "none"
    indexing.reconcile()
    extraction_generations = list(db.session.scalars(db.select(HragGeneration).where(HragGeneration.pipeline == "extraction")))
    assert len(extraction_generations) == 2
    original_generation = db.session.get(HragGeneration, extraction.generation_id)
    formats = configured_index["llm_endpoints"]["extract"]["api_formats"]
    formats["responses"] = {"base_url": "https://new.example.invalid/v1"}
    assert indexing.generation_endpoint(original_generation)["api_format"] == "chat_completions"
    formats["chat_completions"]["base_url"] = "https://moved.example.invalid/v1"
    assert indexing.generation_endpoint(original_generation) is None
    frozen = indexing.generation_verification_endpoint(original_generation)
    assert frozen["model"] == "verify" and frozen["api_key"] == "rotated-key"
    assert "api_key" not in original_generation.config["verification"]
    replacement = next(g for g in extraction_generations if not g.active)
    assert replacement.config["reasoning_effort"] == "none"
    assert replacement.config["verification"]["model"] == "replacement-verifier"
    configured_index["llm_endpoints"]["verify"]["enabled"] = False
    assert indexing.generation_verification_endpoint(original_generation) is None
    assert indexing.current_configuration("extraction", configured_index) is None
    assert indexing.current_configuration("embedding", configured_index) is not None
    configured_index["hrag_relationship_verification_enabled"] = False
    configured_index["llm_extraction_verification_endpoint"] = ""
    del configured_index["llm_endpoints"]["verify"]
    indexing.reconcile()
    unverified = db.session.scalar(
        db.select(HragGeneration).where(HragGeneration.pipeline == "extraction").order_by(HragGeneration.created.desc())
    )
    assert unverified.id not in {original_generation.id, replacement.id}
    assert unverified.config["verification"] is None and not unverified.active
    assert original_generation.active
    assert indexing.index_status()["configuration_errors"] == []
    unverified_index = db.session.scalar(
        db.select(HragIndex).where(HragIndex.generation_id == unverified.id, HragIndex.news_item_id == item.id)
    )
    job = IndexJob.model_validate(indexing.claim(unverified_index.id))
    assert job.verification_endpoint is None
    assert (
        indexing.submit(unverified_index.id, IndexSubmission(token=job.token, fingerprint=job.fingerprint, extraction=ExtractionResult()))[1]
        == 200
    )
    configured_index["hrag_relationship_verification_enabled"] = True
    assert indexing.current_configuration("extraction", configured_index) is None
    assert indexing.index_status()["configuration_errors"]
    db.session.delete(item)
    db.session.commit()
    assert not list(db.session.scalars(db.select(HragIndex).where(HragIndex.news_item_id == item.id)))


def test_runtime_chunk_sizes_build_independent_generations(configured_index):
    story = create_story(news_items=[build_news_item_payload(content="x" * 200_000), build_news_item_payload(content="Short")])
    item, short = sorted(story.news_items, key=lambda item: -len(item.content))
    configured_index.update(hrag_embedding_limit=200_000, hrag_chunk_size=500, hrag_chunk_overlap=249, hrag_chunking_enabled=False)
    records = (
        db.select(HragIndex, HragGeneration)
        .join(HragGeneration)
        .where(HragGeneration.pipeline == "embedding", HragIndex.news_item_id == item.id)
    )
    indexing.reconcile()
    original, previous = db.session.execute(records).one()
    single = indexing.claim(original.id)
    assert single and single["chunks"] == [{"start": 0, "end": len(item.content)}]
    vector = ChunkEmbedding(**single["chunks"][0], embedding=[1, 0, 0])
    assert indexing.submit(original.id, IndexSubmission(token=single["token"], fingerprint=single["fingerprint"], chunks=[vector]))[1] == 200

    # The replacement fits the submission size limit, but 25 provider calls exceed the worker budget.
    configured_index["hrag_chunking_enabled"] = True
    indexing.reconcile()
    record, generation = db.session.execute(records.where(~HragGeneration.active)).one()
    assert indexing.claim(record.id) is None and record.status == "failed" and record.attempts == 0
    # Settle any other rows from the shared corpus as failures too.
    db.session.execute(db.update(HragIndex).where(HragIndex.generation_id == generation.id).values(status="failed"))
    db.session.commit()
    assert indexing.activate(generation.id)[1] == 409
    assert previous.active

    # A title-only item is ready but cannot replace the old generation's searchable article.
    short.content = ""
    db.session.commit()
    indexing.reconcile(generation.id)
    empty = db.session.scalar(db.select(HragIndex).filter_by(news_item_id=short.id, generation_id=generation.id))
    assert indexing.claim(empty.id) is None and empty.status == "ready"
    assert indexing.activate(generation.id)[1] == 409 and previous.active

    item.content = "First paragraph. " * 50 + "\n\n" + "Relevant final paragraph. " * 50
    db.session.commit()
    indexing.reconcile(generation.id)
    job = indexing.claim(record.id)
    assert job
    chunks = [ChunkEmbedding(**span, embedding=[1, 0, 0]) for span in job["chunks"]]
    assert len(chunks) > 1
    submission = IndexSubmission(token=job["token"], fingerprint=job["fingerprint"], chunks=chunks)
    invalid = submission.model_copy(deep=True)
    invalid.chunks[0].end -= 1
    assert indexing.submit(record.id, invalid)[1] == 400
    db.session.rollback()
    assert indexing.submit(record.id, submission)[1] == 200
    rows = db.select(chunk_embeddings.c.chunk_index).where(chunk_embeddings.c.index_id == record.id)
    assert sorted(db.session.scalars(rows)) == list(range(len(chunks)))
    reference = EvidenceReference(citation="V1", index_id=record.id, fingerprint=record.fingerprint, chunk_index=len(chunks) - 1)
    evidence = evidence_from_reference(reference, {record.id: (record, generation, item)})
    assert evidence and evidence.quote == item.content[chunks[-1].start : chunks[-1].end]
    assert indexing.activate(generation.id)[1] == 200
    assert generation.active and not previous.active
    item.content = ""
    db.session.commit()
    indexing.reconcile(generation.id)
    assert indexing.claim(record.id) is None and db.session.scalar(rows) is None


def test_backfill_drains_dispatch_batches_and_continues_scans(configured_index, monkeypatch):
    from core.managers.queue_manager import queue_manager

    story = create_story(news_items=[build_news_item_payload(content=f"Index item {number}.") for number in range(51)])
    item_ids = [item.id for item in story.news_items]
    indexing.reconcile(user_id="admin")
    generations = list(db.session.scalars(db.select(HragGeneration)))
    for generation in generations:
        records = list(db.session.scalars(db.select(HragIndex).where(HragIndex.generation_id == generation.id)))
        assert sum(record.status == "queued" for record in records) == 50
        assert sum(record.status == "pending" for record in records) > 0
        assert sum(record.news_item_id in item_ids for record in records) == 51
        for _ in records:
            record = next(record for record in records if record.status == "queued")
            job = indexing.claim(record.id)
            if job is None:
                assert record.status == "ready"
                continue
            submission = IndexSubmission(token=job["token"], fingerprint=job["fingerprint"])
            if generation.pipeline == "extraction":
                submission.extraction = ExtractionResult()
            else:
                submission.chunks = [ChunkEmbedding(**span, embedding=[1, 0, 0]) for span in job["chunks"]]
            assert indexing.submit(record.id, submission)[1] == 200
        assert all(record.status == "ready" for record in records)
    enqueue = queue_manager.enqueue_task
    assert all(call.kwargs["meta"]["user_id"] == "admin" for call in enqueue.call_args_list)
    generation = next(generation for generation in generations if generation.pipeline == "embedding")
    enqueue.return_value = False
    assert indexing.reprocess(generation.id, "admin")[1] == 503
    ready = db.select(HragIndex.news_item_id).filter_by(generation_id=generation.id, status="ready")
    assert generation.scanned and set(item_ids) <= set(db.session.scalars(ready))
    enqueue.return_value = True
    assert indexing.reprocess(generation.id, "admin")[1] == 200
    queued = enqueue.call_args.kwargs
    assert queued["generation_id"] == generation.id and queued["reset"] and queued["meta"]["user_id"] == "admin"
    assert generation.scanned
    monkeypatch.setattr(indexing, "SCAN_BATCH_SIZE", 50)
    enqueue.return_value = False
    with pytest.raises(indexing.DispatchError, match="continuation"):
        indexing.reconcile(generation.id, reset=True, user_id="admin")
    enqueue.reset_mock()
    enqueue.return_value = True
    assert indexing.resume_pending()["queued"] > 1
    assert all(call.kwargs["meta"]["user_id"] == "admin" for call in enqueue.call_args_list)
    continuation = next(call.kwargs for call in enqueue.call_args_list if call.args[1] == "hrag_reconcile")
    cursor = continuation["cursor"]
    assert continuation["generation_id"] == generation.id and cursor and not generation.scanned
    # A stale continuation cannot restart or advance the scan.
    indexing.reconcile(generation.id, cursor="stale")
    assert generation.cursor == cursor
    indexing.reconcile(generation.id, cursor=cursor)
    assert generation.cursor == "" and generation.scanned
    assert len(list(db.session.scalars(db.select(HragGeneration)))) == 2


def test_unreachable_graph_pauses_paid_extraction(configured_index, monkeypatch):
    from core.managers.queue_manager import queue_manager

    monkeypatch.setattr(indexing, "graph_available", lambda: False)
    story = create_story(news_items=[build_news_item_payload(content="Acme reported an incident.")])
    indexing.reconcile(scheduled=True)
    assert {call.args[0] for call in queue_manager.enqueue_task.call_args_list} == {"embeddings"}
    extraction = db.session.scalar(
        db.select(HragIndex)
        .join(HragGeneration)
        .where(HragIndex.news_item_id == story.news_items[0].id, HragGeneration.pipeline == "extraction")
    )
    assert indexing.claim(extraction.id) is None
    assert extraction.status == "pending" and extraction.attempts == 0
    assert any("FalkorDB is unreachable" in error for error in indexing.index_status()["configuration_errors"])

    monkeypatch.setattr(indexing, "graph_available", lambda: True)
    queue_manager.enqueue_task.return_value = False
    with pytest.raises(RuntimeError, match="dispatch"):
        indexing.resume_pending()
    assert extraction.status == "pending" and extraction.lease_until is None
    queue_manager.enqueue_task.return_value = True
    assert indexing.resume_pending()["queued"]
    assert queue_manager.enqueue_task.call_args.kwargs["meta"]["user_id"] is None
    assert indexing.claim(extraction.id)["pipeline"] == "extraction"


def test_scan_keeps_a_claim_made_after_it_read_the_index(configured_index, monkeypatch):
    item = create_story(news_items=[build_news_item_payload(content="Acme reported an incident.")]).news_items[0]
    indexing.reconcile()
    extraction = db.session.scalar(
        db.select(HragIndex).join(HragGeneration).where(HragIndex.news_item_id == item.id, HragGeneration.pipeline == "extraction")
    )
    item.content = "Acme patched the incident."
    db.session.commit()
    scan_fingerprint = indexing.fingerprint

    def claim_during_scan(news_item, generation):
        expected = scan_fingerprint(news_item, generation)
        if generation.id == extraction.generation_id:
            # A worker claims the edited item after the scan read the stale row.
            db.session.execute(
                db.update(HragIndex)
                .where(HragIndex.id == extraction.id)
                .values(fingerprint=expected, status="running", token="worker")
                .execution_options(synchronize_session=False)
            )
        return expected

    monkeypatch.setattr(indexing, "fingerprint", claim_during_scan)
    indexing.reconcile()
    assert (extraction.status, extraction.token) == ("running", "worker")


def test_superseded_replacement_stops_indexing_until_settings_return(configured_index):
    from core.managers.queue_manager import queue_manager

    item = create_story(news_items=[build_news_item_payload(content="Acme reported an incident.")]).news_items[0]
    indexing.reconcile()
    configured_index["hrag_chunk_size"] = 1000
    indexing.reconcile()
    replacement = db.session.scalar(db.select(HragGeneration).where(HragGeneration.pipeline == "embedding", ~HragGeneration.active))
    record = db.session.scalar(db.select(HragIndex).filter_by(generation_id=replacement.id, news_item_id=item.id))
    configured_index["hrag_chunk_size"] = 1500
    indexing.reconcile()
    record.status, record.lease_until = "pending", None
    db.session.commit()
    queue_manager.enqueue_task.reset_mock()
    indexing.resume_pending()
    assert record.id not in {call.kwargs.get("index_id") for call in queue_manager.enqueue_task.call_args_list}
    assert indexing.claim(record.id) is None and record.status == "pending"
    assert indexing.reprocess(replacement.id, "admin")[1] == 409
    assert indexing.retry_failed(replacement.id, "admin")[1] == 409
    assert not next(g for g in indexing.index_status()["generations"] if g["id"] == replacement.id)["maintained"]
    configured_index["hrag_chunk_size"] = 1000
    assert indexing.claim(record.id)["pipeline"] == "embedding"


def test_replacement_keeps_indexing_while_its_endpoint_is_rechecked(configured_index, monkeypatch):
    check = {"embedding_dimensions": 3, "extraction_rejected": False}
    monkeypatch.setattr("core.service.endpoint_health.get_status", lambda *args: check)
    del configured_index["llm_endpoints"]["embed"]["api_formats"]["embeddings"]["dimensions"]
    item = create_story(news_items=[build_news_item_payload(content="Acme reported an incident.")]).news_items[0]
    indexing.reconcile()
    configured_index["hrag_chunk_size"] = 1000
    indexing.reconcile()
    replacement = db.session.scalar(db.select(HragGeneration).where(HragGeneration.pipeline == "embedding", ~HragGeneration.active))
    record = db.session.scalar(db.select(HragIndex).filter_by(generation_id=replacement.id, news_item_id=item.id))
    check["embedding_dimensions"] = None  # A saved endpoint queues a new check.
    assert indexing.claim(record.id)["dimensions"] == 3


def test_rejected_reasoning_effort_pauses_only_its_extraction(configured_index, monkeypatch):
    from core.managers.queue_manager import queue_manager

    check = {"embedding_dimensions": None, "extraction_rejected": False}
    monkeypatch.setattr("core.service.endpoint_health.get_status", lambda *args: check)
    configured_index["hrag_extraction_reasoning_effort"] = "default"
    item = create_story(news_items=[build_news_item_payload(content="Acme reported an incident.")]).news_items[0]
    indexing.reconcile()
    configured_index["hrag_extraction_reasoning_effort"] = "low"
    check["extraction_rejected"] = True
    queue_manager.enqueue_task.reset_mock()
    indexing.reconcile()
    records = {
        generation.active: db.session.scalar(db.select(HragIndex).filter_by(generation_id=generation.id, news_item_id=item.id))
        for generation in db.session.scalars(db.select(HragGeneration).where(HragGeneration.pipeline == "extraction"))
    }
    rejected = records[False]
    assert rejected.id not in {call.kwargs.get("index_id") for call in queue_manager.enqueue_task.call_args_list}
    assert indexing.claim(rejected.id) is None and (rejected.status, rejected.attempts) == ("pending", 0)
    assert any("extraction is paused" in error for error in indexing.index_status()["configuration_errors"])
    assert indexing.claim(records[True].id)["reasoning_effort"] is None
    # Stored results only replay into the graph, so graph repairs continue.
    rejected.result, rejected.revision = ExtractionResult().model_dump(), "stored"
    db.session.commit()
    queue_manager.enqueue_task.reset_mock()
    indexing.resume_pending()
    assert rejected.id in {call.kwargs.get("index_id") for call in queue_manager.enqueue_task.call_args_list}
    assert indexing.claim(rejected.id)["cached_result"] == ExtractionResult().model_dump()


def test_failing_graph_projection_stops_after_max_attempts(configured_index, monkeypatch):
    item = create_story(news_items=[build_news_item_payload(content="Acme reported an incident.")]).news_items[0]
    indexing.reconcile()
    extraction = db.session.scalar(
        db.select(HragIndex).join(HragGeneration).where(HragIndex.news_item_id == item.id, HragGeneration.pipeline == "extraction")
    )
    project = Mock(side_effect=RuntimeError("Graph write timed out"))
    monkeypatch.setattr(indexing, "project_graph", project)
    # Inference succeeds on its last attempt; graph projection gets its own attempts.
    extraction.attempts = indexing.MAX_ATTEMPTS - 1
    db.session.commit()
    for _ in range(2 * indexing.MAX_ATTEMPTS):
        if (job := indexing.claim(extraction.id)) is None:
            break
        result = ExtractionResult.model_validate(job["cached_result"] or {})
        with pytest.raises(RuntimeError):
            indexing.submit(extraction.id, IndexSubmission(token=job["token"], fingerprint=job["fingerprint"], extraction=result))
        db.session.rollback()
        failure = IndexSubmission(token=job["token"], fingerprint=job["fingerprint"], failure="retryable")
        assert indexing.submit(extraction.id, failure)[1] == 200
        extraction.lease_until = None
        db.session.commit()
    assert extraction.status == "failed" and extraction.result is not None
    assert project.call_count == indexing.MAX_ATTEMPTS + 1


def test_retry_failed_gives_failed_items_fresh_attempts(configured_index):
    from core.managers.queue_manager import queue_manager

    item = create_story(news_items=[build_news_item_payload(content="Acme reported an incident.")]).news_items[0]
    indexing.reconcile()
    record = db.session.scalar(
        db.select(HragIndex).join(HragGeneration).where(HragIndex.news_item_id == item.id, HragGeneration.pipeline == "embedding")
    )
    record.status, record.attempts, record.lease_until = "failed", indexing.MAX_ATTEMPTS, None
    db.session.commit()
    assert next(g for g in indexing.index_status()["generations"] if g["id"] == record.generation_id)["maintained"]
    queue_manager.enqueue_task.return_value = False
    assert indexing.retry_failed(record.generation_id, "admin")[1] == 503 and record.status == "pending"
    record.status = "failed"
    db.session.commit()
    queue_manager.enqueue_task.return_value = True
    queue_manager.enqueue_task.reset_mock()
    assert indexing.retry_failed(record.generation_id, "admin")[1] == 200
    assert (record.status, record.attempts) == ("queued", 0)
    assert queue_manager.enqueue_task.call_args.kwargs["meta"]["user_id"] == "admin"
    assert indexing.claim(record.id)["pipeline"] == "embedding"
