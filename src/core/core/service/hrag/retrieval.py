"""Retrieval over current, authorized evidence; no provider-generated query code."""

import asyncio
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace

from llm_bot.embedding_client import EmbeddingClient
from llm_bot.schemas import GraphQueryGenerationRequest, ImageInput
from llm_bot.tasks.graph_query_generation import prepare_graph_query_generation
from models.hrag import (
    EmbeddingResult,
    EvidenceReference,
    ExtractionResult,
    GraphPlan,
    HragResult,
    RetrievalEvidence,
    bounded_content,
    extraction_profile,
    extraction_vocabulary,
    relationship_instructions,
    split_content,
)
from models.llm import EmbeddingDimensionMismatch
from psycopg.errors import QueryCanceled
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import defer, joinedload, load_only, selectinload, undefer

from core.config import Config
from core.log import logger
from core.managers.db_manager import db
from core.model.hrag import HragGeneration, HragIndex
from core.model.news_item import NewsItem
from core.model.osint_source import OSINTSource
from core.model.role import TLPLevel
from core.model.settings import Settings
from core.model.story import Story
from core.model.user import User
from core.service.chat import ChatClient, ChatProviderError, ChatProviderTimeoutError, ChatUnavailableError, ProviderTransport
from core.service.hrag import falkor, stores
from core.service.hrag.indexing import fingerprint, generation_endpoint


LIMIT_NOTICE = (
    "Evidence covers currently accessible indexed content only. Retrieval limits and unresolved names prevent complete corpus counts."
)


class PlanningClient:
    """Adapt the existing deadline-aware Chat transport to the library task API."""

    def __init__(self, client: ChatClient):
        self.client = client

    async def create_response(self, system_input: str, user_input: str | ImageInput, response_format: dict | None = None) -> dict:
        if not isinstance(user_input, str):
            raise TypeError("HRAG requires text input")
        return self.client.create_response(
            [{"role": "user", "content": user_input}],
            lambda _delta: None,
            prompt=system_input,
            response_format=response_format,
            use_answer_language=False,
        )


def _graph_planner(settings: dict | None = None, deadline: float | None = None) -> ChatClient | None:
    active = db.session.scalar(select(HragGeneration.id).where(HragGeneration.active, HragGeneration.pipeline == "extraction"))
    if not active or not falkor.available():
        return None
    try:
        return ChatClient(settings, deadline=deadline, feature="graph_planning")
    except ChatUnavailableError:
        return None


def _embedding_source() -> tuple[HragGeneration, dict] | None:
    generation = db.session.scalar(select(HragGeneration).where(HragGeneration.active, HragGeneration.pipeline == "embedding"))
    if generation and stores.vectors_supported() and (endpoint := generation_endpoint(generation)):
        return generation, endpoint
    return None


def search_available() -> bool:
    """Either searchable generation can supply a partial answer."""
    return Config.HRAG_ENABLED and (_embedding_source() is not None or _graph_planner() is not None)


def query_embedding(question: str, endpoint: dict, dimensions: int, deadline: float) -> tuple[EmbeddingResult, dict | None]:
    client = EmbeddingClient(base_url=endpoint["base_url"], api_key=endpoint["api_key"], model=endpoint["model"], timeout=endpoint["timeout"])
    transport = ProviderTransport(client.base_url, client.path, client.api_key, client.timeout, deadline)
    with transport._response(client.build_request(question, dimensions=endpoint.get("dimensions"))) as response:
        response.raise_for_status()
        body = response.json()
        vector = client.parse_response(body)[0]
    if len(vector) != dimensions:
        raise EmbeddingDimensionMismatch(EmbeddingDimensionMismatch.public_message)
    return EmbeddingResult(embedding=vector), body.get("usage")


def run_inference(coroutine, deadline: float):
    async def bounded():
        return await asyncio.wait_for(coroutine, timeout=max(0.001, deadline - time.monotonic()))

    return asyncio.run(bounded())


def _candidate_indexes(user: User, pipeline: str | None = None, filters: dict | None = None, ids: list[str] | None = None):
    story_query = Story.visible_query(user, Story.get_filter_query({**(filters or {}), "_user": user})).with_only_columns(Story.id)
    query = (
        select(HragIndex, HragGeneration, NewsItem)
        .join(HragGeneration, HragGeneration.id == HragIndex.generation_id)
        .join(NewsItem, NewsItem.id == HragIndex.news_item_id)
        .where(NewsItem.story_id.in_(story_query))
    )
    if filters and any(filters.get(key) for key in ("source", "group", "language")):
        matching = db.select(NewsItem.id).join(OSINTSource, NewsItem.osint_source_id == OSINTSource.id)
        query = query.where(NewsItem.id.in_(Story.filter_matching_news_items(matching, filters).correlate(None)))
    # Saved references may point at a replaced generation; they stay valid while their records remain current.
    if ids is None or pipeline:
        query = query.where(HragGeneration.active, HragIndex.status == "ready")
    else:
        # A saved assertion lives in PostgreSQL even while its graph projection is being repaired.
        query = query.where(
            db.or_(HragIndex.status == "ready", db.and_(HragGeneration.pipeline == "extraction", HragIndex.revision.is_not(None)))
        )
    if pipeline:
        query = query.where(HragGeneration.pipeline == pipeline)
    if ids is not None:
        query = query.where(HragIndex.id.in_(ids))
    return query


def iter_authorized_indexes(user: User, pipeline: str | None = None, filters: dict | None = None, ids: list[str] | None = None):
    """Check current content, ACL and both item and story TLP before admitting evidence."""
    query = _candidate_indexes(user, pipeline, filters, ids)
    accessible_tlps = user.get_highest_tlp().get_accessible_levels()
    if ids is not None and pipeline is None:
        query = query.options(undefer(HragIndex.result))
    query = query.options(
        load_only(HragIndex.id, HragIndex.revision, HragIndex.fingerprint),
        # Every item in a generation uses the same config. Fetch it once per identity map.
        defer(HragGeneration.config),
        load_only(NewsItem.id, NewsItem.story_id, NewsItem.osint_source_id, NewsItem.title, NewsItem.content),
        joinedload(NewsItem.osint_source).load_only(OSINTSource.parameters),
        selectinload(NewsItem.attributes),
        joinedload(NewsItem.story).load_only(Story.id).selectinload(Story.attributes),
    ).execution_options(yield_per=500)
    # A source decision is shared only within this pass; final reauthorization starts a fresh transaction and cache.
    sources = {}
    for index_record, generation, item in db.session.execute(query):
        if item.osint_source_id not in sources:
            sources[item.osint_source_id] = (
                item.osint_source.tlp_level
                if item.osint_source
                else TLPLevel(Settings.get_settings().get("default_tlp_level", TLPLevel.CLEAR.value)),
                item.allowed_with_acl(user, require_write_access=False),
            )
        source_tlp, readable = sources[item.osint_source_id]
        if (
            readable
            and item.tlp_with_source(source_tlp).value in accessible_tlps
            and item.story
            and item.story.tlp_level.value in accessible_tlps
            and bool(bounded_content(item.content, generation.config["limit"]).strip())
            and index_record.fingerprint == fingerprint(item, generation)
        ):
            yield index_record, generation, item


def authorized_indexes(
    user: User, pipeline: str | None = None, filters: dict | None = None, ids: list[str] | None = None
) -> dict[str, tuple]:
    return {
        index_record.id: (index_record, generation, item)
        for index_record, generation, item in iter_authorized_indexes(user, pipeline, filters, ids)
    }


def evidence_from_reference(reference: EvidenceReference, authorized: dict[str, tuple]) -> RetrievalEvidence | None:
    record = authorized.get(reference.index_id)
    if not record:
        return None
    index_record, generation, item = record
    if reference.fingerprint != index_record.fingerprint:
        return None
    for key in reference.support_ids:
        support_id, _, expected = key.partition(":")
        support = authorized.get(support_id)
        if not support or not support[0].revision or support[0].revision != expected:
            return None
    branch = "graph" if generation.pipeline == "extraction" else "vector"
    # A citation must never resolve to a different accepted extraction result.
    if branch == "graph" and (not reference.revision or reference.revision != index_record.revision):
        return None
    content = bounded_content(item.content, generation.config["limit"])
    quote, assertion, description = content, None, ""
    if branch == "vector":
        if reference.chunk_index is None:
            return None
        chunks = split_content(content, **generation.config["chunking"])
        if reference.chunk_index >= len(chunks):
            return None
        span = chunks[reference.chunk_index]
        quote = content[span.start : span.end]
    if branch == "graph":
        try:
            result = (
                ExtractionResult.model_validate(index_record.result)
                .validate_content(content)
                .validate_profile(extraction_profile(item.get_classification()))
            )
        except ValueError:
            logger.warning("HRAG extraction evidence failed validation")
            return None
        if reference.relation_index is not None:
            if reference.relation_index >= len(result.relations):
                return None
            relation = result.relations[reference.relation_index]
            entities = {entity.id: entity for entity in result.entities}
            quote, assertion = relation.evidence.quote, relation.assertion
            description = f"{entities[relation.source_id].name} — {relation.type} → {entities[relation.target_id].name}"
            if relation.date:
                description += f" ({relation.date})"
        else:
            quote = "\n".join(dict.fromkeys(entity.evidence.quote for entity in result.entities))
        if not quote:
            return None
    return RetrievalEvidence(
        **reference.model_dump(include=set(EvidenceReference.model_fields)),
        branch=branch,
        news_item_id=item.id,
        story_id=item.story_id,
        title=item.title,
        quote=quote,
        description=description,
        assertion=assertion,
        truncated=len(item.content or "") > generation.config["limit"],
    )


def reauthorize(
    references: Sequence[EvidenceReference], user_id: str, deadline: float | None, filters: dict | None = None
) -> list[RetrievalEvidence]:
    if not references:
        return []
    db.session.rollback()
    with _retrieval_user(user_id, deadline) as user:
        if "ASSESS_ACCESS" not in user.get_permissions():
            return []
        ids = {ref.index_id for ref in references}
        ids.update(key.partition(":")[0] for ref in references for key in ref.support_ids)
        authorized = authorized_indexes(user, filters=filters, ids=list(ids))
        return [evidence for ref in references if (evidence := evidence_from_reference(ref, authorized))]


@contextmanager
def _retrieval_user(user_id: str, deadline: float | None):
    """Bound each query, including ORM relationship loads, to the remaining time."""
    connection = db.session.connection()
    if deadline is not None and connection.dialect.name == "postgresql":

        @event.listens_for(connection, "before_cursor_execute")
        def set_timeout(_conn, cursor, _statement, _parameters, _context, _executemany):
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                raise ChatProviderTimeoutError("HRAG retrieval deadline elapsed")
            with cursor.connection.cursor() as control:
                control.execute("SELECT set_config('statement_timeout', %s, true)", (str(remaining_ms),))

    try:
        user = db.session.get(User, user_id)
        if user is None:
            raise ValueError("User unavailable")
        yield user
        if deadline is not None and time.monotonic() >= deadline:
            raise ChatProviderTimeoutError("HRAG retrieval deadline elapsed")
    except OperationalError as exc:
        if deadline is None or not isinstance(exc.orig, QueryCanceled):
            raise
        raise ChatProviderTimeoutError("HRAG retrieval deadline elapsed") from exc
    finally:
        # End the local timeout and release the connection before the next provider call.
        db.session.rollback()


def _graph_references(user: User, plan: GraphPlan, filters: dict, deadline: float) -> Iterator[EvidenceReference]:
    def authorize(keys: set[str]) -> dict[str, str]:
        ids = list({key.partition(":")[0] for key in keys})
        return {
            record.graph_key: record.fingerprint
            for record, _, _ in iter_authorized_indexes(user, "extraction", filters, ids)
            if record.revision
        }

    limit = min(50, max(1, Config.HRAG_GRAPH_LIMIT))
    count = 0
    seen = set()
    for path_number, path in enumerate(falkor.graph_search(plan, authorize, deadline), start=1):
        supports = list(dict.fromkeys(row["key"] for row in path))
        additions = []
        for row in path:
            identity = (row["key"], row["idx"], tuple(supports))
            if identity in seen:
                continue
            seen.add(identity)
            additions.append(
                EvidenceReference(
                    citation=f"G{count + len(additions) + 1}",
                    index_id=row["index_id"],
                    fingerprint=row["fingerprint"],
                    revision=row["key"].partition(":")[2],
                    support_ids=supports,
                    relation_index=row["idx"],
                    path_id=path_number,
                )
            )
        count += len(additions)
        if count > limit:
            return
        yield from additions
        if count == limit:
            return


def _vector_references(user: User, vector: list[float], generation_id: str, filters: dict, settings: dict) -> list[EvidenceReference]:
    candidates = (
        _candidate_indexes(user, "embedding", filters)
        .with_only_columns(HragIndex.id, HragIndex.fingerprint)
        .where(HragIndex.generation_id == generation_id)
    )
    query = stores.ranked_chunk_query(vector, candidates, settings["hrag_chunks_per_item"])
    limit = settings["hrag_vector_limit"]
    references = []
    # All chunks of one item share an access decision. A denied or changed item cannot consume a result slot.
    with db.session.execute(query.execution_options(yield_per=128)) as ranked:
        for batch in ranked.partitions():
            ids = list({row.index_id for row in batch})
            authorized = {(record.id, record.fingerprint) for record, _, _ in iter_authorized_indexes(user, "embedding", filters, ids)}
            for index_id, chunk, fingerprint in batch:
                if (index_id, fingerprint) in authorized:
                    references.append(
                        EvidenceReference(citation=f"V{len(references) + 1}", index_id=index_id, fingerprint=fingerprint, chunk_index=chunk)
                    )
                    if len(references) == limit:
                        break
            if len(references) == limit:
                break
    if not db.session.scalar(select(HragGeneration.active).where(HragGeneration.id == generation_id)):
        raise ValueError("Embedding generation changed during retrieval")
    return references


def retrieve(context: dict, user_id: str, settings: dict, stream, filters: dict, client: ChatClient) -> HragResult:
    if not Config.HRAG_ENABLED:
        raise ChatUnavailableError("HRAG is disabled")
    result = HragResult(notices=[LIMIT_NOTICE], filters=filters)
    plan = None
    references = []
    retrieved = False
    try:
        graph_deadline = (time.monotonic() + client.deadline) / 2
        if not (planner := _graph_planner(settings, graph_deadline)):
            raise ValueError("Graph planning unavailable")
        planner.usage = client.usage
        planner.check_access = client.check_access
        db.session.rollback()
        request = GraphQueryGenerationRequest.model_validate(
            {"question": context["latest_message"], "schema": extraction_vocabulary(), "context": context}
        )
        task = prepare_graph_query_generation(request)
        task = replace(
            task,
            system_input=task.system_input
            + "\nPreserve entity names as written in the question or conversation, including their language and spelling.\n"
            + relationship_instructions(),
        )
        proposed = run_inference(task.run(PlanningClient(planner)), graph_deadline)
        plan = GraphPlan.model_validate(proposed.model_dump())
        stream.stage("searching")
        graph_deadline = min(graph_deadline, time.monotonic() + 30)
        with _retrieval_user(user_id, graph_deadline) as user:
            references.extend(_graph_references(user, plan, filters, graph_deadline))
        retrieved = True
    except Exception:
        db.session.rollback()
        logger.error("HRAG graph retrieval failed")
        if references:
            result.notices.append("Graph search stopped early. Only partial graph results are available.")
            retrieved = True
        elif plan is not None:
            result.notices.append("Graph retrieval is unavailable. The answer uses vector evidence where available.")
        else:
            result.notices.append("Graph planning is unavailable. Vector matching uses the Chat-resolved filters.")
    try:
        if not (source := _embedding_source()):
            raise ValueError("Embedding generation unavailable")
        generation, endpoint = source
        dimensions = generation.config["dimensions"]
        embedding_generation_id = generation.id
        endpoint_id = generation.config["endpoint_id"]
        db.session.rollback()
        # Reserve half the remaining turn for synthesis, even if a provider stalls.
        vector_deadline = (time.monotonic() + client.deadline) / 2
        vector, usage = query_embedding(context["latest_message"], endpoint, dimensions, vector_deadline)
        client.usage.append(
            {
                "feature": "embedding",
                "endpoint_id": endpoint_id,
                "endpoint_name": endpoint["name"],
                "model": endpoint["model"],
                "api_format": endpoint["api_format"],
                "usage": usage,
            }
        )
        with _retrieval_user(user_id, vector_deadline) as user:
            passages = _vector_references(user, vector.embedding, embedding_generation_id, result.filters, settings)
        references.extend(passages)
        retrieved = True
    except EmbeddingDimensionMismatch:
        db.session.rollback()
        logger.error("HRAG query embedding dimensions changed")
        result.notices.append(EmbeddingDimensionMismatch.public_message)
    except Exception:
        db.session.rollback()
        logger.error("HRAG vector retrieval failed")
        result.notices.append("Vector retrieval is unavailable; the answer uses graph evidence where available.")
    if not retrieved:
        raise ChatProviderError(
            EmbeddingDimensionMismatch.public_message
            if EmbeddingDimensionMismatch.public_message in result.notices
            else "HRAG retrieval failed"
        )
    result.evidence = reauthorize(references, user_id, (time.monotonic() + client.deadline) / 2, filters)
    return result


def reference_metadata(result: HragResult) -> dict:
    return {
        "references": [e.model_dump(include=set(EvidenceReference.model_fields)) for e in result.evidence],
        "notices": result.notices,
        "filters": result.filters,
    }
