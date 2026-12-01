"""FalkorDB projection and parameterized openCypher transport."""

import json
import os
from collections import defaultdict
from functools import lru_cache

from models.hrag import RELATION_ENDPOINTS
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import ResponseError
from redis.retry import Retry

from core.config import Config


@lru_cache(maxsize=1)
def _client(pid: int, url: str, password: str) -> Redis:
    return Redis.from_url(
        url,
        password=password or None,
        decode_responses=True,
        protocol=2,
        socket_connect_timeout=5,
        socket_timeout=45,
        retry=Retry(NoBackoff(), 0),
    )


def client() -> Redis:
    return _client(os.getpid(), Config.HRAG_FALKORDB_URL, Config.HRAG_FALKORDB_PASSWORD)


def query(
    statement: str, params: dict, timeout: float = 30, *, read: bool = False, buckets: dict | None = None, compact: bool = False
) -> list:
    # Falkor's wire protocol encodes parameters in a CYPHER prefix. Parameter names are application constants.
    args = [f"{k}={json.dumps(v, ensure_ascii=False, separators=(',', ':'), allow_nan=False)}" for k, v in params.items()]
    if buckets is not None:
        # Field names are a fixed 'b' followed by two validated hex digits.
        args.append("buckets={" + ",".join(k + ":" + json.dumps(v, separators=(",", ":")) for k, v in buckets.items()) + "}")
    command = "CYPHER " + " ".join(args) + " " + statement if args else statement
    result = client().execute_command(
        "GRAPH.RO_QUERY" if read else "GRAPH.QUERY",
        Config.HRAG_FALKORDB_GRAPH,
        command,
        "timeout",
        max(1, int(timeout * 1000)),
        *(["--compact"] if compact else []),
    )
    if not isinstance(result, list):
        raise TypeError("Invalid graph response")
    for value in result:
        if isinstance(value, ResponseError):
            raise value
    return result[1] if len(result) == 3 else []


@lru_cache(maxsize=1)
def _indexes(connection: Redis, graph: str):
    for label, prop in (("Document", "key"), ("Entity", "id")):
        try:
            connection.execute_command("GRAPH.QUERY", graph, f"CREATE INDEX FOR (n:{label}) ON (n.{prop})")
        except ResponseError as exc:
            if exc.args != (f"Attribute '{prop}' is already indexed",):
                raise


def project(key, index_id, mentions, relations):
    _indexes(client(), Config.HRAG_FALKORDB_GRAPH)
    # A revision identifies immutable accepted evidence. MERGE makes replay idempotent.
    # A single graph write publishes the document and all assertions atomically.
    statement = """MERGE (clock:HragClock {id:'projection'}) SET clock.tick=coalesce(clock.tick,0)+1
        MERGE (d:Document {key:$key}) SET d.index_id=$id,d.taranis_hrag=true,d.projected_at=clock.tick
        FOREACH (e IN $mentions |
            MERGE (n:Entity {id:e[0]}) SET n.name=e[1],n.entity_type=e[2],n.taranis_hrag=true
            MERGE (d)-[:MENTIONS]->(n))"""
    params = {"key": key, "id": index_id, "mentions": [[e["id"], e["name"], e["type"]] for e in mentions]}
    grouped = defaultdict(list)
    for r in relations:
        grouped[r["type"]].append([r["source"], r["target"], r["index"], r["assertion"], r["date"]])
    for kind, rows in grouped.items():
        if kind not in RELATION_ENDPOINTS:
            raise ValueError("Invalid relationship type")
        params[kind] = rows
        statement += f""" FOREACH (r IN ${kind} |
            MERGE (a:Entity {{id:r[0]}}) MERGE (b:Entity {{id:r[1]}})
            MERGE (a)-[edge:{kind} {{key:$key,idx:r[2]}}]->(b)
            SET edge.index_id=$id,edge.assertion=r[3],edge.date=r[4])"""
    query(statement, params)


def snapshot() -> tuple[set[str], int]:
    # The graph volume may have been replaced while Core was running. Recreate indexes on a full reconciliation.
    _indexes.cache_clear()
    _indexes(client(), Config.HRAG_FALKORDB_GRAPH)
    rows = query(
        """OPTIONAL MATCH (c:HragClock {id:'projection'}) WITH coalesce(c.tick,0) AS cutoff
        OPTIONAL MATCH (d:Document {taranis_hrag:true}) RETURN collect(d.key),cutoff""",
        {},
        read=True,
        compact=True,
    )
    # A row per key silently truncates at RESULTSET_SIZE (10,000 by default).
    # In compact RESP each value is [type, value], including the members of the collected array.
    (_, members), (_, cutoff) = rows[0]
    return {key for _, key in members if key is not None}, int(cutoff)


def prune(keys: list[str], cutoff: int):
    for start in range(0, len(keys), 500):
        query(
            """UNWIND $keys AS key MATCH (d:Document {key:key})
            WHERE d.taranis_hrag AND d.projected_at <= $cutoff
            OPTIONAL MATCH (d)-[:MENTIONS]->(:Entity)-[r]->(:Entity) WHERE r.key=d.key
            DELETE r DETACH DELETE d""",
            {"keys": keys[start : start + 500], "cutoff": cutoff},
        )
    query("MATCH (n:Entity) WHERE n.taranis_hrag AND NOT (n)--() DELETE n", {})


_BUCKET_NAMES = {f"{i:02x}" for i in range(256)}


def visibility_buckets(keys: list[str]) -> dict[str, list[str]] | None:
    if len(keys) < 512:
        return None
    groups = defaultdict(list)
    for key in keys:
        prefix = key[37:39]
        if prefix not in _BUCKET_NAMES:
            return None
        groups["b" + prefix].append(key)
    return groups
