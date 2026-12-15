"""FalkorDB projection and parameterized openCypher transport."""

import asyncio
import json
import os
import re
import time
from collections import defaultdict
from collections.abc import Callable
from functools import lru_cache

from models.hrag import RELATION_ENDPOINTS, ExtractionResult, GraphPlan, entity_identity
from redis import Redis
from redis.asyncio import Redis as AsyncRedis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError, ResponseError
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


# Cache the answer so page loads and indexing dispatch do not each wait on an outage.
_AVAILABILITY_TTL_SECONDS = 30
_availability = {"checked": float("-inf"), "ok": False}


def available() -> bool:
    """Whether FalkorDB answers a ping within one second. Core runs without it."""
    now = time.monotonic()
    if now - _availability["checked"] >= _AVAILABILITY_TTL_SECONDS:
        try:
            with Redis.from_url(
                Config.HRAG_FALKORDB_URL,
                password=Config.HRAG_FALKORDB_PASSWORD or None,
                socket_connect_timeout=1,
                socket_timeout=1,
                retry=Retry(NoBackoff(), 0),
            ) as connection:
                ok = bool(connection.ping())
        except (RedisError, OSError, ValueError):
            ok = False
        _availability.update(checked=now, ok=ok)
    return bool(_availability["ok"])


def _command(
    statement: str, params: dict, timeout: float = 30, read: bool = False, buckets: dict | None = None, compact: bool = False
) -> list:
    # Falkor's wire protocol encodes parameters in a CYPHER prefix. Parameter names are application constants.
    args = [f"{k}={json.dumps(v, ensure_ascii=False, separators=(',', ':'), allow_nan=False)}" for k, v in params.items()]
    if buckets is not None:
        # Field names are a fixed 'b' followed by two validated hex digits.
        args.append("buckets={" + ",".join(k + ":" + json.dumps(v, separators=(",", ":")) for k, v in buckets.items()) + "}")
    command = "CYPHER " + " ".join(args) + " " + statement if args else statement
    return [
        "GRAPH.RO_QUERY" if read else "GRAPH.QUERY",
        Config.HRAG_FALKORDB_GRAPH,
        command,
        "timeout",
        max(1, int(timeout * 1000)),
        *(["--compact"] if compact else []),
    ]


def _rows(result) -> list:
    if not isinstance(result, list):
        raise TypeError("Invalid graph response")
    for value in result:
        if isinstance(value, ResponseError):
            raise value
    return result[1] if len(result) == 3 else []


def query(statement: str, params: dict, timeout: float = 30, read: bool = False, compact: bool = False) -> list:
    return _rows(client().execute_command(*_command(statement, params, timeout, read=read, compact=compact)))


@lru_cache(maxsize=1)
def _indexes(connection: Redis, graph: str):
    for label, prop in (("Document", "key"), ("Entity", "id")):
        try:
            connection.execute_command("GRAPH.QUERY", graph, f"CREATE INDEX FOR (n:{label}) ON (n.{prop})")
        except ResponseError as exc:
            if exc.args != (f"Attribute '{prop}' is already indexed",):
                raise


def project_graph(index_id: str, revision: str, news_item_id: str, generation: str, result: ExtractionResult):
    key = f"{index_id}:{revision}"
    identities = {e.id: entity_identity(e, news_item_id, generation + revision) for e in result.entities}
    _indexes(client(), Config.HRAG_FALKORDB_GRAPH)
    # A revision identifies immutable accepted evidence. MERGE makes replay idempotent.
    # A single graph write publishes the document and all assertions atomically.
    statement = """MERGE (clock:HragClock {id:'projection'}) SET clock.tick=coalesce(clock.tick,0)+1
        MERGE (d:Document {key:$key}) SET d.index_id=$id,d.taranis_hrag=true,d.projected_at=clock.tick
        FOREACH (e IN $mentions |
            MERGE (n:Entity {id:e[0]}) SET n.name=e[1],n.entity_type=e[2],n.taranis_hrag=true
            MERGE (d)-[:MENTIONS]->(n))"""
    params = {"key": key, "id": index_id, "mentions": [[identities[e.id], e.name.casefold(), e.type] for e in result.entities]}
    grouped = defaultdict(list)
    for index, relation in enumerate(result.relations):
        grouped[relation.type].append(
            [identities[relation.source_id], identities[relation.target_id], index, relation.assertion, relation.date]
        )
    for kind, rows in grouped.items():
        if kind not in RELATION_ENDPOINTS:
            raise ValueError("Invalid relationship type")
        params[kind] = rows
        statement += f""" FOREACH (r IN ${kind} |
            MERGE (a:Entity {{id:r[0]}}) MERGE (b:Entity {{id:r[1]}})
            MERGE (a)-[edge:{kind} {{key:$key,idx:r[2]}}]->(b)
            SET edge.index_id=$id,edge.assertion=r[3],edge.date=r[4])"""
    query(statement, params)


def graph_snapshot() -> tuple[set[str], int]:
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


def prune_graph(keys: list[str], cutoff: int):
    if not keys:
        return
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


def _path_query(plan: GraphPlan, depth: int, bucketed: bool, filter_keys: bool, after: bool) -> str:
    # Only application-owned identifiers enter the statement. Names, types and full keys are parameters.
    kinds = "|".join(kind for kind in RELATION_ENDPOINTS if not plan.relationships or kind in plan.relationships)
    predicates = []
    exact_name = "replace(replace(n.name, '-', ''), ' ', '') IN $normalized"
    if plan.names:
        predicates.append(f"({exact_name} OR n.name =~ $name_pattern)")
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
    # Collapse paths reached from both ends before ranking or paging them.
    rank = f"min(CASE WHEN {exact_name} THEN 0 ELSE 1 END)" if plan.names else "0"
    columns.append(f"{rank} AS match_rank")
    sort = ["match_rank", *order]
    statement = f"MATCH {pattern} WHERE {' AND '.join(predicates)} WITH DISTINCT {','.join(columns)}"
    if after:
        # Lexicographic keyset comparison, including the rank column.
        later = "false"
        for key in reversed(sort):
            later = f"({key} > ${key} OR ({key} = ${key} AND {later}))"
        statement += f" WHERE {later}"
    return statement + f" RETURN {','.join(sort)} ORDER BY {','.join(sort)} LIMIT $limit"


def graph_search(
    plan: GraphPlan, allowed_keys: list[str] | Callable[[set[str]], set[str]], limit: int, timeout: float = 30
) -> list[list[dict]]:
    if not allowed_keys or limit <= 0:
        return []

    async def search():
        # Include DNS, connection setup and the complete read in the graph budget.
        async with (
            asyncio.timeout(timeout),
            AsyncRedis.from_url(
                Config.HRAG_FALKORDB_URL, password=Config.HRAG_FALKORDB_PASSWORD or None, decode_responses=True, protocol=2
            ) as connection,
        ):
            return await _search_pages(connection, plan, allowed_keys, limit, time.monotonic() + timeout)

    return asyncio.run(search())


async def _search_pages(connection, plan, allowed_keys, limit, deadline):
    buckets = visibility_buckets(allowed_keys) if isinstance(allowed_keys, list) else None
    params: dict = {"allowed": allowed_keys} if isinstance(allowed_keys, list) and not buckets else {}
    if plan.names:
        names = "|".join("[ -]".join(re.escape(part) for part in re.split("[ -]", name)) for name in plan.names)
        params["name_pattern"] = rf"(^|[^\p{{L}}\p{{N}}])(?:{names})($|[^\p{{L}}\p{{N}}])"
        params["normalized"] = [name.replace("-", "").replace(" ", "") for name in plan.names]
    if plan.entity_types:
        params["types"] = plan.entity_types
    paths = []
    # Shorter paths rank first. For broad scopes, check every edge in each page before admitting the path.
    for depth in range(1, plan.hops + 1) if plan.hops else (0,):
        page_size = 128 if callable(allowed_keys) else limit - len(paths)
        cursor = {}
        while len(paths) < limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Graph search deadline elapsed")
            statement = _path_query(plan, depth, bool(buckets), isinstance(allowed_keys, list), bool(cursor))
            command = _command(statement, {**params, **cursor, "limit": page_size}, remaining, read=True, buckets=buckets)
            ranked = _rows(await connection.execute_command(*command))
            rows = [row[1:] for row in ranked]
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
            cursor = {"match_rank": ranked[-1][0]}
            for i, value in enumerate(rows[-1]):
                cursor[f"{'i' if i % 2 else 'k'}{i // 2}"] = value
    return paths
