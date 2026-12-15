"""Opt-in real-store check; database names/credentials must refer to disposable services."""

import os
import time
import uuid

import pytest
from flask import Flask
from models.hrag import ChunkEmbedding, ExtractionResult, GraphPlan
from redis import ConnectionPool, Redis
from sqlalchemy import select, text

from core.config import Config
from core.managers.db_manager import db
from core.model.hrag import HragIndex, chunk_embeddings
from core.service.hrag import falkor, stores


@pytest.fixture
def hrag_stores(monkeypatch):
    uri = os.environ.get("HRAG_TEST_POSTGRES_URI")
    url = os.environ.get("HRAG_TEST_FALKORDB_URL")
    if not uri or not url:
        pytest.skip("Set disposable PostgreSQL and FalkorDB test URLs")
    monkeypatch.setattr(Config, "HRAG_FALKORDB_URL", url)
    monkeypatch.setattr(Config, "HRAG_FALKORDB_PASSWORD", os.environ.get("HRAG_TEST_FALKORDB_PASSWORD", ""))
    monkeypatch.setattr(Config, "HRAG_FALKORDB_GRAPH", "test_" + uuid.uuid4().hex)
    app = Flask("hrag-store-check")
    schema = "hrag_test_" + uuid.uuid4().hex
    app.config.update(SQLALCHEMY_DATABASE_URI=uri, SQLALCHEMY_ENGINE_OPTIONS={"connect_args": {"options": f"-csearch_path={schema},public"}})
    db.init_app(app)
    with app.app_context():
        with db.engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public"))
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            conn.execute(text("CREATE TABLE hrag_index (id varchar(36) PRIMARY KEY, fingerprint varchar(64))"))
        # Register PostgreSQL cleanup before pgvector setup, which can fail independently.
        try:
            chunk_embeddings.create(db.engine)
            # The shared app fixture redirects Redis.from_url to FakeRedis.
            pool = ConnectionPool.from_url(url, password=Config.HRAG_FALKORDB_PASSWORD or None, decode_responses=True, protocol=2)
            with Redis.from_pool(pool) as connection:
                monkeypatch.setattr(falkor, "client", lambda: connection)
                try:
                    yield schema
                finally:
                    connection.delete(Config.HRAG_FALKORDB_GRAPH)
        finally:
            db.session.remove()
            with db.engine.begin() as conn:
                conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            db.engine.dispose()


def test_authorized_paths_vector_ranking_projection_retry_and_deletion(hrag_stores):
    prefix = hrag_stores
    ids = [str(uuid.uuid4()) for _ in range(3)]
    for index_id in ids:
        db.session.execute(text("INSERT INTO hrag_index (id) VALUES (:id)"), {"id": index_id})
    for index_id in (ids[0], ids[2]):
        stores.save_chunks(
            index_id, [ChunkEmbedding(start=0, end=10, embedding=[1, 0, 0]), ChunkEmbedding(start=8, end=20, embedding=[0.9, 0.1, 0])]
        )
    db.session.commit()
    candidates = select(HragIndex.id, HragIndex.fingerprint).where(HragIndex.id == ids[2])

    def ranked_chunks(per_item):
        query = stores.ranked_chunk_query([1, 0, 0], candidates, per_item)
        return [(index_id, chunk) for index_id, chunk, _ in db.session.execute(query)]

    assert ranked_chunks(1) == [(ids[2], 0)]
    assert ranked_chunks(2) == [(ids[2], 0), (ids[2], 1)]
    stores.save_chunks(ids[2], [ChunkEmbedding(start=0, end=20, embedding=[0, 1, 0])])
    db.session.commit()
    assert ranked_chunks(2) == [(ids[2], 0)]
    db.session.execute(text("DELETE FROM hrag_index WHERE id = :id"), {"id": ids[2]})
    db.session.commit()
    assert db.session.scalar(select(chunk_embeddings.c.index_id).where(chunk_embeddings.c.index_id == ids[2])) is None
    assert ranked_chunks(2) == []

    keys = []
    results = []
    for index, (actor, assertion) in enumerate((("Alpha, Inc.", "affirmed"), ("Beta", "affirmed"), ("Gamma", "negated"))):
        content = f"{actor} exploits CVE-2026-9999." if assertion == "affirmed" else f"{actor} does not exploit CVE-2026-9999."
        cve_start = content.index("CVE")
        result = ExtractionResult.model_validate(
            {
                "entities": [
                    {"id": "a", "type": "GROUP", "name": actor, "evidence": {"start": 0, "end": len(actor), "quote": actor}},
                    {
                        "id": "v",
                        "type": "VULNERABILITY",
                        "name": "CVE-2026-9999",
                        "evidence": {"start": cve_start, "end": cve_start + 13, "quote": "CVE-2026-9999"},
                    },
                ],
                "relations": [
                    {
                        "type": "EXPLOITS",
                        "source_id": "a",
                        "target_id": "v",
                        "assertion": assertion,
                        "evidence": {"start": 0, "end": len(content), "quote": content},
                    }
                ],
            }
        ).validate_content(content)
        index_id = f"{prefix}-{index}"
        falkor.project_graph(index_id, "current", str(index), prefix, result)
        falkor.project_graph(index_id, "current", str(index), prefix, result)  # Idempotent replay.
        keys.append(f"{index_id}:current")
        results.append(result)
    rows = falkor.query("MATCH (:Entity)-[r]->(:Entity) WHERE r.key IN $keys RETURN type(r)", {"keys": keys}, read=True)
    assert rows == [["EXPLOITS"]] * 3
    plan = GraphPlan(names=["Alpha"], hops=3)

    def all_keys(page):
        return dict.fromkeys(page.intersection(keys), "current")

    def alpha_only(page):
        return dict.fromkeys(page & {keys[0]}, "current")

    deadline = time.monotonic() + 30
    assert list(falkor.graph_search(GraphPlan(names=["Al"], hops=0), all_keys, deadline)) == []
    full = list(falkor.graph_search(plan, all_keys, deadline))
    assert any(len(path) == 2 for path in full)
    assert not any(row["key"] == keys[2] for path in full for row in path)
    groups = list(falkor.graph_search(GraphPlan(entity_types=["GROUP"], hops=2), all_keys, deadline))
    assert [path for path in groups if len(path) == 2] == [full[1]]
    filtered = list(falkor.graph_search(plan, alpha_only, deadline))
    assert len(filtered) == 1 and len(filtered[0]) == 1
    assert list(falkor.graph_search(GraphPlan(names=["Alpha"], relationships=["EXPLOITS"]), alpha_only, deadline)) == filtered
    assert list(falkor.graph_search(GraphPlan(names=["Alpha"], relationships=["USES"]), all_keys, deadline)) == []
    assert list(falkor.graph_search(GraphPlan(names=["Alpha"], hops=0), alpha_only, deadline)) == [
        [{"key": keys[0], "index_id": f"{prefix}-0", "fingerprint": "current", "idx": None}]
    ]
    assert list(falkor.graph_search(GraphPlan(names=["'; MATCH (n) DETACH DELETE n //"]), all_keys, deadline)) == []
    assert list(falkor.graph_search(plan, lambda page: {}, deadline)) == []
    # A stale callback creates its own revision projection and cannot replace current evidence.
    falkor.project_graph(f"{prefix}-0", "old", "0", prefix, result)
    assert list(falkor.graph_search(plan, alpha_only, deadline)) == filtered
    projected = falkor.graph_snapshot()
    obsolete = [(key, write_id) for key, write_id in projected.items() if key != keys[0]]
    # A projection rewritten after the snapshot survives pruning.
    falkor.project_graph(f"{prefix}-1", "current", "1", prefix, results[1])
    falkor.prune_graph(obsolete)
    assert set(falkor.graph_snapshot()) == {keys[0], keys[1]}
    assert list(falkor.graph_search(plan, all_keys, deadline)) == full
    assert list(falkor.graph_search(GraphPlan(names=["Beta"], hops=0), alpha_only, deadline)) == []


def test_falkor_snapshot_and_visibility_at_scale(hrag_stores):
    # The default server row cap must never make reconciliation requeue accepted documents.
    falkor.query("UNWIND range(1,10001) AS i CREATE (:Document {taranis_hrag:true,key:toString(i)})", {})
    assert len(falkor.graph_snapshot()) == 10001

    # Only the complete authorized key may match.
    keys = [f"{uuid.UUID(int=i)}:{'af' * 32}" for i in range(130)]
    hidden = keys[0][:-1] + "0"
    name = 'quoted "group" with \\ slash'
    falkor.query(
        """UNWIND $keys AS key CREATE (d:Document {key:key})-[:MENTIONS]->(:Entity {name:$name})""",
        {"keys": [keys[0], hidden], "name": name},
    )
    deadline = time.monotonic() + 30
    paths = falkor.graph_search(GraphPlan(names=[name], hops=0), lambda page: dict.fromkeys(page.intersection(keys), "current"), deadline)
    assert [row["key"] for path in paths for row in path] == [keys[0]]
    # An entire denied page must leave room for a later accessible match.
    falkor.query(
        "UNWIND $keys AS key MERGE (d:Document {key:key}) CREATE (d)-[:MENTIONS]->(:Entity {name:'paged'})",
        {"keys": keys},
    )

    def allow_last(page):
        if keys[0] in page:
            falkor.query("MATCH (d:Document {key:$key}) DETACH DELETE d", {"key": keys[0]})
        return dict.fromkeys(page & {keys[128]}, "current")

    paths = falkor.graph_search(GraphPlan(names=["paged"], hops=0), allow_last, deadline)
    assert [row["key"] for path in paths for row in path] == [keys[128]]
    falkor.client().delete(Config.HRAG_FALKORDB_GRAPH)
    assert falkor.graph_snapshot() == {}
