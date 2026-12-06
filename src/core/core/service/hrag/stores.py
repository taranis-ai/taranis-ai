"""Database-specific HRAG operations and candidate traversal for authorized retrieval."""

import json
import os
import time
from collections.abc import Callable
from contextlib import contextmanager
from functools import lru_cache
from typing import LiteralString, cast

from models.hrag import RELATION_ENDPOINTS, ChunkEmbedding, ExtractionResult, GraphPlan, entity_identity
from neo4j import GraphDatabase, NotificationDisabledClassification, Query
from sqlalchemy import Select, func, select, text
from sqlalchemy import cast as sql_cast

from core.config import Config
from core.managers.db_manager import db
from core.model.hrag import Vector, chunk_embeddings
from core.service.hrag import falkor


def vectors_supported() -> bool:
    """Chunk vectors are stored only in PostgreSQL/pgvector."""
    return db.engine.dialect.name == "postgresql"


def save_chunks(index_id: str, chunks: list[ChunkEmbedding]):
    if db.engine.dialect.name != "postgresql":
        return
    db.session.execute(text("DELETE FROM news_item_chunk_embedding WHERE index_id = :id"), {"id": index_id})
    if chunks:
        db.session.execute(
            text("""INSERT INTO news_item_chunk_embedding (index_id, chunk_index, start_offset, end_offset, embedding)
            VALUES (:id, :index, :start, :end, CAST(:vector AS vector))"""),
            [
                {"id": index_id, "index": index, "start": chunk.start, "end": chunk.end, "vector": json.dumps(chunk.embedding)}
                for index, chunk in enumerate(chunks)
            ],
        )


def ranked_chunk_query(vector: list[float], candidate_indexes: Select, per_item: int):
    """Stream candidates in distance order with the source fingerprint used for that ranking."""
    indexes = candidate_indexes.subquery()
    chunks = chunk_embeddings.c
    distance = chunks.embedding.op("<=>")(sql_cast(json.dumps(vector), Vector()))
    ranked = (
        select(
            chunks.index_id,
            chunks.chunk_index,
            indexes.c.fingerprint,
            distance.label("distance"),
            func.row_number().over(partition_by=chunks.index_id, order_by=(distance, chunks.chunk_index)).label("item_rank"),
        )
        .join(indexes, indexes.c.id == chunks.index_id)
        .subquery()
    )
    return (
        select(ranked.c.index_id, ranked.c.chunk_index, ranked.c.fingerprint)
        .where(ranked.c.item_rank <= per_item)
        .order_by(ranked.c.distance, ranked.c.index_id, ranked.c.chunk_index)
    )


@lru_cache(maxsize=1)
def _neo_driver(pid: int, uri: str, user: str, password: str):
    return GraphDatabase.driver(
        uri,
        auth=(user, password),
        connection_timeout=5,
        connection_acquisition_timeout=10,
        max_transaction_retry_time=0,
        # A new graph normally contains only a few of the application-owned relationship types.
        notifications_disabled_classifications=[NotificationDisabledClassification.UNRECOGNIZED],
    )


@contextmanager
def graph_driver():
    yield _neo_driver(os.getpid(), Config.HRAG_NEO4J_URI, Config.HRAG_NEO4J_USER, Config.HRAG_NEO4J_PASSWORD)


def project_graph(index_id: str, revision: str, news_item_id: str, generation: str, result: ExtractionResult):
    """Write one accepted result under its revision key; other revisions are never replaced."""
    key = f"{index_id}:{revision}"
    entities = {entity.id: entity for entity in result.entities}
    identities = {eid: entity_identity(entity, news_item_id, generation + revision) for eid, entity in entities.items()}
    mentions = [{"id": identities[e.id], "name": e.name.casefold(), "type": e.type} for e in result.entities]
    relations = [
        {
            "source": identities[r.source_id],
            "target": identities[r.target_id],
            "type": r.type,
            "assertion": r.assertion,
            "index": index,
            "date": r.date,
        }
        for index, r in enumerate(result.relations)
    ]
    if Config.HRAG_GRAPH_BACKEND == "falkordb":
        return falkor.project(key, index_id, mentions, relations)
    with graph_driver() as driver, driver.session(database=Config.HRAG_NEO4J_DATABASE) as session:
        session.run("CREATE CONSTRAINT hrag_entity_id IF NOT EXISTS FOR (n:Entity) REQUIRE n.id IS UNIQUE").consume()
        session.run("CREATE CONSTRAINT hrag_document_key IF NOT EXISTS FOR (n:Document) REQUIRE n.key IS UNIQUE").consume()

        def write(tx):
            # Lock this projection before replacing assertions; duplicate callbacks and pruning serialize.
            tx.run(
                "MERGE (d:Document {key: $key}) SET d.index_id = $id, d.taranis_hrag = true",
                key=key,
                id=index_id,
            ).consume()
            tx.run("MATCH (d:Document {key: $key}) SET d.projected_at = datetime.realtime().epochMillis", key=key).consume()
            tx.run(
                "MATCH (:Entity)-[r:$any($relations) {key: $key}]->(:Entity) DELETE r",
                key=key,
                relations=list(RELATION_ENDPOINTS),
            ).consume()
            tx.run("MATCH (d:Document {key: $key})-[r:MENTIONS]->() DELETE r", key=key).consume()
            tx.run(
                """MATCH (d:Document {key: $key})
                WITH d UNWIND $mentions AS mention
                MERGE (n:Entity {id: mention.id}) SET n.name = mention.name, n.entity_type = mention.type, n.taranis_hrag = true
                MERGE (d)-[:MENTIONS]->(n)""",
                key=key,
                mentions=mentions,
            ).consume()
            tx.run(
                """UNWIND $relations AS relation
                MATCH (s:Entity {id: relation.source}), (t:Entity {id: relation.target})
                CREATE (s)-[r:$(relation.type)]->(t)
                SET r.key = $key, r.index_id = $id,
                    r.assertion = relation.assertion, r.idx = relation.index, r.date = relation.date""",
                key=key,
                id=index_id,
                relations=relations,
            ).consume()

        session.execute_write(write)


def _path_query(plan: GraphPlan, depth: int, bucketed: bool, filter_keys: bool) -> LiteralString:
    # Only application-owned identifiers enter the statement. Names, types and full keys are parameters.
    kinds = "|".join(kind for kind in RELATION_ENDPOINTS if not plan.relationships or kind in plan.relationships)
    predicates = []
    if plan.names:
        predicates.append("any(name IN $names WHERE n.name CONTAINS name)")
    if plan.entity_types:
        predicates.append("n.entity_type IN $types")
    pattern = "(n:Entity)"
    if depth == 0:
        pattern += "<-[:MENTIONS]-(d:Document)"
    evidence_vars = [f"r{i}" for i in range(depth)] or ["d"]
    columns = []
    order = []
    for i, var in enumerate(evidence_vars):
        allowed = f"$buckets['b'+substring({var}.key,37,2)]" if bucketed else "$allowed"
        predicates.append(f"{var}.key IN {allowed}" if filter_keys else f"{var}.key IS NOT NULL")
        columns.append(f"{var}.key AS k{i}")
        order.append(f"k{i}")
        if depth:
            pattern += f"-[{var}:{kinds}]-(:Entity)"
            columns.append(f"{var}.idx AS i{i}")
            order.append(f"i{i}")
            if depth > 1:
                predicates.extend([f"{var}.assertion='affirmed'", f"type({var}) <> 'ALIAS_OF'"])
                predicates.extend(f"{var} <> r{j}" for j in range(i))
    return cast(
        LiteralString,
        f"MATCH {pattern} WHERE {' AND '.join(predicates)} RETURN DISTINCT {','.join(columns)} ORDER BY {','.join(order)} SKIP $offset LIMIT $limit",
    )


def graph_search(
    plan: GraphPlan, allowed_keys: list[str] | Callable[[set[str]], set[str]], limit: int, timeout: float = 30
) -> list[list[dict]]:
    if not allowed_keys or limit <= 0:
        return []
    deadline = time.monotonic() + timeout
    use_falkor = Config.HRAG_GRAPH_BACKEND == "falkordb"
    buckets = falkor.visibility_buckets(allowed_keys) if use_falkor and isinstance(allowed_keys, list) else None
    params: dict = {"allowed": allowed_keys} if isinstance(allowed_keys, list) and not buckets else {}
    if plan.names:
        params["names"] = plan.names
    if plan.entity_types:
        params["types"] = plan.entity_types
    paths = []
    # Shorter paths rank first. For broad scopes, check every edge in each page before admitting the path.
    for depth in range(1, plan.hops + 1) if plan.hops else (0,):
        statement = _path_query(plan, depth, bool(buckets), isinstance(allowed_keys, list))
        page_size = 128 if callable(allowed_keys) else limit - len(paths)
        offset = 0
        while len(paths) < limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Graph search deadline elapsed")
            arguments = {**params, "offset": offset, "limit": page_size}
            if use_falkor:
                rows = falkor.query(statement, arguments, remaining, read=True, buckets=buckets)
            else:
                with graph_driver() as driver, driver.session(database=Config.HRAG_NEO4J_DATABASE) as session:
                    rows = session.run(Query(statement, timeout=remaining), arguments).values()
            allowed = allowed_keys({key for row in rows for key in row[::2]}) if callable(allowed_keys) and rows else None
            for row in rows:
                if allowed is not None and not all(key in allowed for key in row[::2]):
                    continue
                paths.append(
                    [
                        {"key": key, "index_id": key.rsplit(":", 1)[0], "idx": int(row[i + 1]) if depth else None}
                        for i, key in enumerate(row)
                        if i % 2 == 0
                    ]
                )
                if len(paths) == limit:
                    return paths
            if len(rows) < page_size or not callable(allowed_keys):
                break
            offset += len(rows)
    return paths


def prune_graph(obsolete_keys: list[str], cutoff: int):
    """Delete only HRAG projections that were obsolete in a snapshot and not rewritten after its cutoff."""
    if not obsolete_keys:
        return

    if Config.HRAG_GRAPH_BACKEND == "falkordb":
        return falkor.prune(obsolete_keys, cutoff)

    def prune(tx):
        # Take document locks in a separate statement so the cutoff is evaluated after any concurrent rewrite.
        tx.run(
            "MATCH (d:Document) WHERE d.taranis_hrag AND d.key IN $keys SET d.pruning = true REMOVE d.pruning",
            keys=obsolete_keys,
        ).consume()
        keys = [
            row["key"]
            for row in tx.run(
                "MATCH (d:Document) WHERE d.taranis_hrag AND d.key IN $keys AND d.projected_at < $cutoff RETURN d.key AS key",
                keys=obsolete_keys,
                cutoff=cutoff,
            )
        ]
        if not keys:
            return
        tx.run(
            "MATCH (:Entity)-[r:$any($relations)]->(:Entity) WHERE r.key IN $keys DELETE r",
            keys=keys,
            relations=list(RELATION_ENDPOINTS),
        ).consume()
        tx.run("MATCH (d:Document) WHERE d.key IN $keys DETACH DELETE d", keys=keys).consume()
        tx.run("MATCH (n:Entity) WHERE n.taranis_hrag AND NOT (n)--() DELETE n").consume()

    with graph_driver() as driver, driver.session(database=Config.HRAG_NEO4J_DATABASE) as session:
        session.execute_write(prune)


def graph_snapshot() -> tuple[set[str], int]:
    """Return projected keys and a store-specific pruning watermark."""
    if Config.HRAG_GRAPH_BACKEND == "falkordb":
        return falkor.snapshot()
    with graph_driver() as driver, driver.session(database=Config.HRAG_NEO4J_DATABASE) as session:
        rows = list(session.run(Query("MATCH (d:Document) WHERE d.taranis_hrag RETURN d.key AS key, timestamp() AS now", timeout=30)))
        if rows:
            return {row["key"] for row in rows}, rows[0]["now"]
        return set(), session.run("RETURN timestamp() AS now").single(strict=True)["now"]
