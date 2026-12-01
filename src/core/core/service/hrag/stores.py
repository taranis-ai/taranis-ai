"""Database-specific HRAG operations. All retrieval receives authorized keys."""

import json
import os
import time
from contextlib import contextmanager
from functools import lru_cache
from typing import LiteralString, cast

from models.hrag import RELATION_ENDPOINTS, ChunkEmbedding, ExtractionResult, GraphPlan, entity_identity
from neo4j import GraphDatabase, NotificationDisabledClassification, Query
from sqlalchemy import String, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY

from core.config import Config
from core.managers.db_manager import db
from core.service.hrag import falkor


def initialize_vectors(engine):
    if not Config.HRAG_ENABLED:
        return
    if engine.dialect.name != "postgresql":
        return
    with engine.begin() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        connection.execute(
            text("""CREATE TABLE IF NOT EXISTS news_item_chunk_embedding (
            index_id varchar(36) NOT NULL REFERENCES hrag_index(id) ON DELETE CASCADE,
            chunk_index integer NOT NULL,
            start_offset integer NOT NULL,
            end_offset integer NOT NULL,
            embedding vector NOT NULL,
            PRIMARY KEY (index_id, chunk_index)
        )""")
        )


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


def search_chunk_vectors(vector: list[float], allowed_ids: list[str], limit: int, per_item: int) -> list[tuple[str, int]]:
    if not allowed_ids:
        return []
    query = text("""WITH ranked AS (
        SELECT index_id, chunk_index, embedding <=> CAST(:vector AS vector) AS distance,
        row_number() OVER (PARTITION BY index_id ORDER BY embedding <=> CAST(:vector AS vector), chunk_index) AS item_rank
        FROM news_item_chunk_embedding WHERE index_id = ANY(:ids)
    ) SELECT index_id, chunk_index FROM ranked WHERE item_rank <= :per_item
    ORDER BY distance, index_id, chunk_index LIMIT :limit""").bindparams(bindparam("ids", type_=ARRAY(String())))
    return [
        (row[0], row[1])
        for row in db.session.execute(query, {"ids": allowed_ids, "vector": json.dumps(vector), "limit": limit, "per_item": per_item})
    ]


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
                "MERGE (d:Document {key: $key}) SET d.index_id = $id, d.taranis_hrag = true, d.projected_at = timestamp()",
                key=key,
                id=index_id,
            ).consume()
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


def _path_query(plan: GraphPlan, depth: int, bucketed: bool) -> LiteralString:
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
        predicates.append(f"{var}.key IN {allowed}")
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
        f"MATCH {pattern} WHERE {' AND '.join(predicates)} RETURN DISTINCT {','.join(columns)} ORDER BY {','.join(order)} LIMIT $limit",
    )


def graph_search(plan: GraphPlan, allowed_keys: list[str], limit: int, timeout: float = 30) -> list[list[dict]]:
    if not allowed_keys or limit <= 0:
        return []
    deadline = time.monotonic() + timeout
    use_falkor = Config.HRAG_GRAPH_BACKEND == "falkordb"
    buckets = falkor.visibility_buckets(allowed_keys) if use_falkor else None
    params: dict = {} if buckets else {"allowed": allowed_keys}
    if plan.names:
        params["names"] = plan.names
    if plan.entity_types:
        params["types"] = plan.entity_types
    paths = []
    # The retrieval contract ranks shorter paths first. Stop expanding when the result budget is full.
    for depth in range(1, plan.hops + 1) if plan.hops else (0,):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Graph search deadline elapsed")
        statement = _path_query(plan, depth, bool(buckets))
        arguments = {**params, "limit": limit - len(paths)}
        if use_falkor:
            rows = falkor.query(statement, arguments, remaining, read=True, buckets=buckets)
        else:
            with graph_driver() as driver, driver.session(database=Config.HRAG_NEO4J_DATABASE) as session:
                rows = session.run(Query(statement, timeout=remaining), arguments).values()
        for row in rows:
            paths.append(
                [
                    {"key": key, "index_id": key.rsplit(":", 1)[0], "idx": int(row[i + 1]) if depth else None}
                    for i, key in enumerate(row)
                    if i % 2 == 0
                ]
            )
        if len(paths) == limit:
            break
    return paths


def prune_graph(obsolete_keys: list[str], cutoff: int):
    """Delete only HRAG projections that were obsolete in a snapshot and not rewritten after its cutoff."""
    if not obsolete_keys:
        return

    if Config.HRAG_GRAPH_BACKEND == "falkordb":
        return falkor.prune(obsolete_keys, cutoff)

    def prune(tx):
        # SET takes write locks, so a concurrent projection of the same key commits before or after this cleanup.
        keys = [
            row["key"]
            for row in tx.run(
                """MATCH (d:Document) WHERE d.taranis_hrag AND d.key IN $keys AND d.projected_at <= $cutoff
                SET d.pruning = true RETURN d.key AS key""",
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
