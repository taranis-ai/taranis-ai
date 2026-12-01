"""Opt-in real-store check; database names/credentials must refer to disposable services."""

import os
import uuid

import pytest
from flask import Flask
from models.hrag import ChunkEmbedding, ExtractionResult, GraphPlan
from sqlalchemy import select, text

from core.config import Config
from core.managers.db_manager import db
from core.model.hrag import HragIndex, chunk_embeddings
from core.service.hrag import falkor, stores


@pytest.fixture(params=["neo4j", "falkordb"])
def hrag_stores(monkeypatch, request):
    uri = os.environ.get("HRAG_TEST_POSTGRES_URI")
    bolt = os.environ.get("HRAG_TEST_NEO4J_URI")
    backend = request.param
    url = os.environ.get("HRAG_TEST_FALKORDB_URL")
    if not uri or not (bolt if backend == "neo4j" else url):
        pytest.skip(f"Set disposable PostgreSQL and {backend} test URLs")
    monkeypatch.setattr(Config, "HRAG_GRAPH_BACKEND", backend)
    monkeypatch.setattr(Config, "HRAG_ENABLED", True)
    if backend == "neo4j":
        monkeypatch.setattr(Config, "HRAG_NEO4J_URI", bolt)
        monkeypatch.setattr(Config, "HRAG_NEO4J_PASSWORD", os.environ["HRAG_TEST_NEO4J_PASSWORD"])
    else:
        monkeypatch.setattr(Config, "HRAG_FALKORDB_URL", url)
        monkeypatch.setattr(Config, "HRAG_FALKORDB_PASSWORD", os.environ.get("HRAG_TEST_FALKORDB_PASSWORD", ""))
        monkeypatch.setattr(Config, "HRAG_FALKORDB_GRAPH", "test_" + uuid.uuid4().hex)
    app = Flask("hrag-store-check")
    schema = "hrag_test_" + uuid.uuid4().hex
    app.config.update(SQLALCHEMY_DATABASE_URI=uri, SQLALCHEMY_ENGINE_OPTIONS={"connect_args": {"options": f"-csearch_path={schema},public"}})
    db.init_app(app)
    with app.app_context():
        with db.engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            conn.execute(text("CREATE TABLE hrag_index (id varchar(36) PRIMARY KEY, fingerprint varchar(64))"))
        # Register PostgreSQL cleanup before pgvector setup, which can fail independently.
        try:
            chunk_embeddings.create(db.engine)
            try:
                yield schema
            finally:
                if backend == "falkordb":
                    falkor.client().delete(Config.HRAG_FALKORDB_GRAPH)
                else:
                    with stores.graph_driver() as driver, driver.session(database=Config.HRAG_NEO4J_DATABASE) as session:
                        session.run("MATCH (d:Document) WHERE d.index_id STARTS WITH $prefix DETACH DELETE d", prefix=schema).consume()
                        session.run("MATCH (:Entity)-[r]->(:Entity) WHERE r.index_id STARTS WITH $prefix DELETE r", prefix=schema).consume()
                        session.run("MATCH (n:Entity) WHERE n.taranis_hrag AND NOT (n)--() DELETE n").consume()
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
    assert ranked_chunks(2) == []

    keys = []
    for index, (actor, assertion) in enumerate((("Alpha", "affirmed"), ("Beta", "affirmed"), ("Gamma", "negated"))):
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
        stores.project_graph(index_id, "current", str(index), prefix, result)
        stores.project_graph(index_id, "current", str(index), prefix, result)  # Idempotent replay.
        keys.append(f"{index_id}:current")
    if Config.HRAG_GRAPH_BACKEND == "falkordb":
        rows = falkor.query("MATCH (:Entity)-[r]->(:Entity) WHERE r.key IN $keys RETURN type(r)", {"keys": keys}, read=True)
        assert rows == [["EXPLOITS"]] * 3
    else:
        with stores.graph_driver() as driver:
            rows, _, _ = driver.execute_query(
                "MATCH (:Entity)-[r]->(:Entity) WHERE r.key IN $keys RETURN type(r) AS type, properties(r) AS properties",
                keys=keys,
                database_=Config.HRAG_NEO4J_DATABASE,
            )
            assert len(rows) == 3
            assert all(row["type"] == "EXPLOITS" and "kind" not in row["properties"] for row in rows)
    plan = GraphPlan(names=["Alpha"], hops=3)
    full = stores.graph_search(plan, keys, 50)
    assert any(len(path) == 2 for path in full)
    assert not any(row["key"] == keys[2] for path in full for row in path)
    filtered = stores.graph_search(plan, [keys[0]], 50)
    assert stores.graph_search(plan, lambda batch: batch & {keys[0]}, 50) == filtered
    assert len(filtered) == 1 and len(filtered[0]) == 1
    assert stores.graph_search(GraphPlan(names=["Alpha"], relationships=["EXPLOITS"]), [keys[0]], 50) == filtered
    assert stores.graph_search(GraphPlan(names=["Alpha"], relationships=["USES"]), keys, 50) == []
    assert stores.graph_search(GraphPlan(names=["Alpha"], hops=0), [keys[0]], 50) == [
        [{"key": keys[0], "index_id": f"{prefix}-0", "idx": None}]
    ]
    assert stores.graph_search(GraphPlan(names=["'; MATCH (n) DETACH DELETE n //"]), keys, 50) == []
    assert stores.graph_search(plan, [], 50) == []
    # A stale callback creates its own revision projection and cannot replace current evidence.
    stores.project_graph(f"{prefix}-0", "old", "0", prefix, result)
    assert stores.graph_search(plan, [keys[0]], 50) == filtered
    projected, cutoff = stores.graph_snapshot()
    obsolete = sorted(key for key in projected if key.startswith(prefix) and key != keys[0])
    # A projection rewritten after the snapshot survives pruning.
    stores.project_graph(f"{prefix}-1", "current", "1", prefix, result)
    stores.prune_graph(obsolete, cutoff)
    assert {key for key in stores.graph_snapshot()[0] if key.startswith(prefix)} == {keys[0], keys[1]}
    assert stores.graph_search(plan, keys, 50) == filtered
    assert stores.graph_search(GraphPlan(names=["Beta"], hops=0), [keys[2]], 50) == []
    db.metadata.drop_all(bind=db.session.connection(), tables=[HragIndex.__table__, chunk_embeddings])
    db.session.commit()


@pytest.mark.parametrize("hrag_stores", ["falkordb"], indirect=True)
def test_falkor_snapshot_and_visibility_at_scale(hrag_stores):
    # The default server row cap must never make reconciliation requeue accepted documents.
    falkor.query("UNWIND range(1,10001) AS i CREATE (:Document {taranis_hrag:true,key:toString(i)})", {})
    assert len(stores.graph_snapshot()[0]) == 10001

    # Both revisions land in the same bucket. Only the complete authorized key may match.
    keys = [f"{uuid.UUID(int=i)}:{'af' * 32}" for i in range(512)]
    hidden = keys[0][:-1] + "0"
    name = 'quoted "group" with \\ slash'
    falkor.query(
        """UNWIND $keys AS key CREATE (d:Document {key:key})-[:MENTIONS]->(:Entity {name:$name})""",
        {"keys": [keys[0], hidden], "name": name},
    )
    paths = stores.graph_search(GraphPlan(names=[name], hops=0), keys, 50)
    assert [row["key"] for path in paths for row in path] == [keys[0]]
    # An entire denied page must leave room for a later accessible match.
    falkor.query(
        "UNWIND $keys AS key MERGE (d:Document {key:key}) CREATE (d)-[:MENTIONS]->(:Entity {name:'paged'})",
        {"keys": keys[:130]},
    )
    paths = stores.graph_search(GraphPlan(names=["paged"], hops=0), lambda page: page & {keys[129]}, 1)
    assert [row["key"] for path in paths for row in path] == [keys[129]]
    falkor.client().delete(Config.HRAG_FALKORDB_GRAPH)
    assert stores.graph_snapshot() == (set(), 0)
