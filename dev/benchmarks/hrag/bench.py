"""Compare authenticated HRAG chat requests on disposable Podman services."""

import argparse
import hashlib
import json
import logging
import os
import secrets
import statistics
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from http.server import ThreadingHTTPServer
from itertools import batched
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
import requests
from core.config import Config
from core.log import logger
from core.managers.db_manager import db
from core.model.hrag import HragGeneration
from core.model.settings import Settings
from core.service.hrag import falkor, retrieval, stores
from core.service.hrag.indexing import current_configuration, result_revision
from models.hrag import ExtractionResult, entity_identity, input_fingerprint
from neo4j import GraphDatabase
from neo4j.exceptions import ServiceUnavailable
from pydantic import SecretStr
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry
from werkzeug.serving import make_server

from core import create_app

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src/frontend/tests/playwright/fixtures"))
from chat_provider import DemoChatProvider

IMAGES = {
    "redis": ("docker.io/library/redis:8-alpine", 6379),
    "postgres": ("docker.io/pgvector/pgvector:0.8.7-pg18-trixie", 5432),
    "neo4j": ("docker.io/library/neo4j:2026.10.2-community", 7687),
    "falkordb": ("docker.io/falkordb/falkordb:6.2.1", 6379),
}


def podman(*args, env=None):
    return subprocess.check_output(["podman", *args], text=True, env=env).strip()


@contextmanager
def server(engine):
    image, port = IMAGES[engine]
    password = secrets.token_hex(24)
    env = {
        "postgres": {"POSTGRES_PASSWORD": password},
        "redis": {"REDISCLI_AUTH": password},
        "neo4j": {
            "NEO4J_AUTH": f"neo4j/{password}",
            "NEO4J_server_memory_heap_initial__size": "256m",
            "NEO4J_server_memory_heap_max__size": "512m",
            "NEO4J_server_memory_pagecache_size": "256m",
        },
        "falkordb": {
            "BROWSER": "0",
            "VALKEY_ARGS": f"--requirepass {password} --appendonly yes --appendfsync everysec",
        },
    }[engine]
    start = time.perf_counter()
    cid = podman(
        "run",
        "-d",
        "--rm",
        "--memory=2g",
        "--cpus=2",
        "--shm-size=256m",
        "-p",
        f"127.0.0.1::{port}",
        *(v for k in env for v in ("-e", k)),
        image,
        *(
            [
                "sh",
                "-c",
                'exec redis-server --save "" --appendonly no --requirepass "$REDISCLI_AUTH"',
            ]
            if engine == "redis"
            else []
        ),
        env=os.environ | env,
    )
    try:
        local_port = int(podman("port", cid, str(port)).split(":")[-1])
        for attempt in range(120):
            try:
                if engine == "postgres":
                    client = psycopg.connect(
                        host="127.0.0.1",
                        port=local_port,
                        user="postgres",
                        password=password,
                        autocommit=True,
                    )
                elif engine == "neo4j":
                    client = GraphDatabase.driver(
                        f"bolt://127.0.0.1:{local_port}", auth=("neo4j", password)
                    )
                    try:
                        client.verify_connectivity()
                    except Exception:
                        client.close()
                        raise
                else:
                    client = Redis(
                        host="127.0.0.1",
                        port=local_port,
                        password=password,
                        decode_responses=True,
                        protocol=2,
                        # Let the server report its 30 s query deadline before the socket expires.
                        socket_timeout=45,
                        retry=Retry(NoBackoff(), 0),
                    )
                    client.ping()
                break
            except (psycopg.OperationalError, ServiceUnavailable, RedisError):
                if attempt == 119:
                    raise
                time.sleep(0.5)
        with client:
            yield (
                client,
                cid,
                local_port,
                password,
                round(time.perf_counter() - start, 2),
            )
    finally:
        podman("stop", "--time=10", cid)


@contextmanager
def serve(server):
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


class BenchmarkProvider(DemoChatProvider):
    """Optionally pass just synthesis through to a real Responses model."""

    def handle_responses(self, payload):
        if (
            not self.server.answer_url
            or payload.get("text", {}).get("format", {}).get("name") != "hrag_response"
        ):
            return super().handle_responses(payload)
        request = {**payload, "model": self.server.answer_model}
        if self.server.llama_no_thinking:
            request.update(
                temperature=0,
                max_output_tokens=256,
                reasoning={"effort": "none"},
                chat_template_kwargs={"enable_thinking": False},
            )
        calls = self.server.synthesis_calls
        started = time.perf_counter()
        with requests.post(
            self.server.answer_url.rstrip("/") + "/responses",
            json=request,
            stream=True,
            timeout=(5, 180),
            allow_redirects=False,
        ) as upstream:
            self.send_response(upstream.status_code)
            self.send_header(
                "Content-Type", upstream.headers.get("Content-Type", "application/json")
            )
            self.end_headers()
            try:
                for chunk in upstream.iter_content(1024):
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return  # Core closed the stream at its turn deadline.
            finally:
                calls.append(round((time.perf_counter() - started) * 1000, 1))


def configure(provider_url, chat_url, model):
    row = Settings.get_settings_entry()
    configured = Settings.get_settings()
    configured["llm_endpoints"] = {
        "benchmark": {
            "name": "Benchmark",
            "base_url": provider_url,
            "enabled": True,
            "api_formats": {
                "responses": {"model": "demo"},
                "embeddings": {"model": "demo", "dimensions": 3},
            },
        },
    }
    for feature in ("chat", "graph_planning", "extraction", "embedding"):
        configured[f"llm_{feature}_endpoint"] = "benchmark"
    if chat_url:
        configured["llm_endpoints"]["local"] = {
            "name": "Local model",
            "base_url": chat_url,
            "enabled": True,
            "api_formats": {"chat_completions": {"model": model}},
        }
        configured["llm_chat_endpoint"] = "local"
        configured["llm_graph_planning_endpoint"] = "local"
    if model:
        configured["hrag_vector_limit"] = 1
    row.settings = configured
    for pipeline in ("extraction", "embedding"):
        config = current_configuration(pipeline, configured)
        if not config:
            raise RuntimeError(f"Missing {pipeline} configuration")
        db.session.add(
            HragGeneration(
                id=pipeline, pipeline=pipeline, config=config, active=True, scanned=True
            )
        )
    db.session.commit()


def uid(i):
    return str(UUID(int=i))


def load_corpus(client, rows):
    """Bulk-load accepted indexes, preserving the PR's document-scoped identities and shared CVEs."""
    docs, entities, mentions, edges = [], {}, [], []
    client.execute("""CREATE TEMP TABLE fixture(
        story text,item text,ext text,emb text,content text,unread bool,fp text,vfp text,rev text,result json)""")
    with client.cursor().copy("COPY fixture FROM STDIN") as copy:
        for i, (story, *tags) in enumerate(rows, 1):
            item, ext, emb = uid(i), uid(2 * i + len(rows)), uid(2 * i + 1 + len(rows))
            actor = "Demo" if i % 17 == 1 else f"Group {tags[0] if tags else i}"
            cve = f"CVE-2026-{tags[-1] if tags else i:05d}"
            content = (
                f"{actor} exploits {cve}. Ransomware and incident response report."
            )
            payload = {"entities": [], "relations": []}
            if tags:
                payload["entities"] = [
                    {
                        "id": "a",
                        "name": actor,
                        "type": "GROUP",
                        "evidence": {"start": 0, "end": len(actor), "quote": actor},
                    },
                    {
                        "id": "v",
                        "name": cve,
                        "type": "VULNERABILITY",
                        "evidence": {
                            "start": content.index(cve),
                            "end": content.index(cve) + len(cve),
                            "quote": cve,
                        },
                    },
                ]
                payload["relations"] = [
                    {
                        "source_id": "a",
                        "target_id": "v",
                        "type": "EXPLOITS",
                        "assertion": "affirmed",
                        "evidence": {"start": 0, "end": len(content), "quote": content},
                    }
                ]
            result = ExtractionResult.model_validate(payload).validate_content(content)
            fp = input_fingerprint(content, "extraction\0cybersecurity")
            rev = result_revision(fp, result.model_dump(mode="json"))
            key = ext + ":" + rev
            copy.write_row(
                (
                    uid(story + 1),
                    item,
                    ext,
                    emb,
                    content,
                    story % 200 == 0,
                    fp,
                    input_fingerprint(content, "embedding"),
                    rev,
                    result.model_dump_json(),
                )
            )
            docs.append((key, ext))
            nodes = []
            for e in result.entities:
                ident = entity_identity(e, item, "extraction" + rev)
                entities[ident] = (ident, e.name.casefold(), e.type)
                mentions.append((key, ident))
                nodes.append(ident)
            if nodes:
                edges.append((nodes[0], nodes[1], key, ext))
    client.execute("""INSERT INTO story (id,title,created,updated,read,important,revision,news_item_order)
        SELECT DISTINCT story,'Ransomware report',timestamp '2026-01-01',timestamp '2026-01-01',NOT unread,false,0,'[]'::jsonb FROM fixture;
        INSERT INTO news_item(id,hash,title,content,story_id,osint_source_id,collected,published)
        SELECT item,item,'Ransomware report',content,story,(SELECT id FROM osint_source WHERE key='manual'),now(),now() FROM fixture;
        INSERT INTO news_item_attribute(id,key,value) VALUES ('bench-clear','TLP','clear');
        INSERT INTO story_news_item_attribute (story_id,news_item_attribute_id) SELECT DISTINCT story,'bench-clear' FROM fixture;
        INSERT INTO hrag_index(id,generation_id,news_item_id,fingerprint,status,attempts,result,revision,truncated,updated)
        SELECT ext,'extraction',item,fp,'ready',0,result,rev,false,now() FROM fixture
        UNION ALL SELECT emb,'embedding',item,vfp,'ready',0,NULL,NULL,false,now() FROM fixture;
        INSERT INTO news_item_chunk_embedding SELECT emb,0,0,length(content),
            (CASE WHEN content LIKE 'Demo %' THEN '[1,0,0]' ELSE '[0,1,0]' END)::vector FROM fixture;
        ANALYZE;""")
    return docs, entities.values(), mentions, edges


def load_graph(engine, client, graph):
    docs, entities, mentions, edges = graph

    def write(query, **params):
        if engine == "falkordb":
            return falkor.query(query, params)
        with client.session(database="neo4j") as session:
            return session.run(query, params).consume()

    for label, prop in (("Document", "key"), ("Entity", "id")):
        write(
            f"CREATE INDEX FOR (n:{label}) ON (n.{prop})"
            if engine == "falkordb"
            else f"CREATE CONSTRAINT FOR (n:{label}) REQUIRE n.{prop} IS UNIQUE"
        )
    for records, clause in (
        (
            docs,
            "CREATE (:Document {key:r[0],index_id:r[1],taranis_hrag:true,projected_at:0})",
        ),
        (
            entities,
            "CREATE (:Entity {id:r[0],name:r[1],entity_type:r[2],taranis_hrag:true})",
        ),
        (
            mentions,
            "MATCH (d:Document {key:r[0]}),(n:Entity {id:r[1]}) CREATE (d)-[:MENTIONS]->(n)",
        ),
        (
            edges,
            "MATCH (a:Entity {id:r[0]}),(b:Entity {id:r[1]}) CREATE (a)-[:EXPLOITS {key:r[2],index_id:r[3],idx:0,assertion:'affirmed',date:''}]->(b)",
        ),
    ):
        for batch in batched(records, 1000):
            write("UNWIND $rows AS r " + clause, rows=batch)


PROMPTS = {
    "narrow": "Find unread ransomware stories about Demo. Which vulnerabilities did Demo exploit? Cite the evidence.",
    "broad": "Find ransomware stories about Demo. Which vulnerabilities did Demo exploit? Cite the evidence.",
}


def turn(session, url, prompt):
    start = time.perf_counter()
    response = session.post(
        url + "/api/chat/conversations",
        json={"content": prompt, "turn_id": str(uuid4()), "mode": "hrag"},
        timeout=550,
    )
    response.raise_for_status()
    conversation = response.json()["conversation"]
    elapsed = time.perf_counter() - start
    answer = conversation["messages"][-1]
    result = answer["hrag_result"]
    branches = {e["branch"] for e in result["evidence"]}
    if (
        branches != {"graph", "vector"}
        or not any(
            f"[{e['citation']}]" in answer["content"] for e in result["evidence"]
        )
        or any("unavailable" in n.lower() for n in result["notices"])
    ):
        raise ValueError(
            f"Incomplete turn: {branches}, filters={result.get('filters')}, {result['notices']}"
        )
    return (
        elapsed,
        hashlib.sha256(answer["content"].encode()).hexdigest(),
        [
            (
                e["citation"],
                e["index_id"],
                e["relation_index"],
                e["chunk_index"],
                tuple(e["support_ids"]),
            )
            for e in result["evidence"]
        ],
    )


def main(args):
    rows = [
        list(map(int, line.split())) for line in args.fixture.read_text().splitlines()
    ]
    result = {
        "stories": len({r[0] for r in rows}),
        "news_items": len(rows),
        "fixture_sha256": hashlib.sha256(args.fixture.read_bytes()).hexdigest(),
        "provider": args.model or "scripted HTTP",
        "model_stages": ["filters", "plan", "answer"]
        if args.chat_url
        else ["answer"]
        if args.answer_url
        else [],
        "repeats": args.repeats,
        "llama_no_thinking": args.llama_no_thinking,
        "images": {engine: image for engine, (image, _) in IMAGES.items()},
        "order": args.order,
    }
    for handler in logger.logger.handlers:
        if (
            isinstance(handler, logging.StreamHandler)
            and handler.stream is sys.__stdout__
        ):
            handler.setStream(sys.stderr)
    logging.getLogger("neo4j.notifications").setLevel(logging.ERROR)
    os.chdir(ROOT / "src/core")
    oracle = {}
    with ExitStack() as stack:
        pg, _, port, pwd, _ = stack.enter_context(server("postgres"))
        _, _, rport, rpwd, _ = stack.enter_context(server("redis"))
        fixture_server = ThreadingHTTPServer(("127.0.0.1", 0), BenchmarkProvider)
        fixture_server.answer_url = args.answer_url
        fixture_server.answer_model = args.model
        fixture_server.llama_no_thinking = args.llama_no_thinking
        fixture_server.synthesis_calls = []
        provider = stack.enter_context(serve(fixture_server)) + "/v1"
        Config.SQLALCHEMY_DATABASE_URI = (
            f"postgresql+psycopg://postgres:{pwd}@127.0.0.1:{port}/postgres"
        )
        Config.SQLALCHEMY_DATABASE_URI_MASK = "disposable PostgreSQL"
        Config.REDIS_URL = f"redis://127.0.0.1:{rport}"
        Config.REDIS_PASSWORD = SecretStr(rpwd)
        Config.PRE_SEED_PASSWORD_USER = secrets.token_hex(18)
        Config.PRE_SEED_PASSWORD_ADMIN = secrets.token_hex(18)
        Config.CHAT_ENABLED = Config.HRAG_ENABLED = True
        if args.model:
            Config.HRAG_GRAPH_LIMIT = 1
        Config.CACHE_REDIS_URL = None
        Config.CACHE_REDIS_PASSWORD = None
        Config.REALTIME_ENABLED = False
        Config.JWT_SECRET_KEY = secrets.token_hex(32)
        app = create_app()
        with app.app_context():
            configure(provider, args.chat_url, args.model)
        print("Loading accepted indexes into PostgreSQL", file=sys.stderr, flush=True)
        graph = load_corpus(pg, rows)
        result["relations"] = len(graph[-1])
        url = stack.enter_context(
            serve(make_server("127.0.0.1", 0, app, threaded=True))
        )
        session = stack.enter_context(requests.Session())
        login = session.post(
            url + "/api/auth/login",
            json={"username": "user", "password": Config.PRE_SEED_PASSWORD_USER},
        )
        login.raise_for_status()
        session.headers["Authorization"] = "Bearer " + login.json()["access_token"]
        graph_ms = []

        def timed_graph_search(*args, **kwargs):
            start = time.perf_counter()
            try:
                return stores.graph_search(*args, **kwargs)
            finally:
                graph_ms.append(round((time.perf_counter() - start) * 1000, 1))

        stack.enter_context(patch.object(retrieval, "graph_search", timed_graph_search))
        for engine in args.order:
            with server(engine) as (client, container, port, pwd, ready_seconds):
                Config.HRAG_GRAPH_BACKEND = engine
                if engine == "falkordb":
                    Config.HRAG_FALKORDB_URL = f"redis://127.0.0.1:{port}"
                    Config.HRAG_FALKORDB_PASSWORD = pwd
                else:
                    Config.HRAG_NEO4J_URI = f"bolt://127.0.0.1:{port}"
                    Config.HRAG_NEO4J_PASSWORD = pwd
                print("Loading graph", engine, file=sys.stderr, flush=True)
                load_graph(engine, client, graph)
                times = {k: [] for k in args.cases}
                graph_times = {k: [] for k in args.cases}
                synthesis_times = {k: [] for k in args.cases}
                answer_hashes = {k: [] for k in args.cases}
                failures = {k: [] for k in args.cases}
                evidence_hashes = {k: [] for k in args.cases}
                for rep in range(args.repeats + 1):
                    for case in args.cases:
                        prompt = PROMPTS[case]
                        if args.model:
                            scope = "unread " if case == "narrow" else ""
                            prompt = f"Find {scope}ransomware stories about Demo. Name one vulnerability Demo exploited in one sentence using exactly one inline citation to the supporting graph fact."
                        graph_ms.clear()
                        fixture_server.synthesis_calls = []
                        started = time.perf_counter()
                        try:
                            seconds, answer_hash, evidence = turn(session, url, prompt)
                        except (requests.RequestException, ValueError) as exc:
                            if not args.model:
                                raise
                            failure = {
                                "iteration": rep,
                                "ms": round((time.perf_counter() - started) * 1000, 1),
                                "error": type(exc).__name__,
                            }
                            if (
                                isinstance(exc, requests.HTTPError)
                                and exc.response is not None
                            ):
                                failure["http_status"] = exc.response.status_code
                            failures[case].append(failure)
                            print(engine, case, failure, file=sys.stderr, flush=True)
                            continue
                        if not args.chat_url and evidence != oracle.setdefault(
                            case, evidence
                        ):
                            raise AssertionError(f"{engine} {case} evidence differs")
                        if rep:
                            graph_times[case].append(graph_ms[0])
                            answer_hashes[case].append(answer_hash)
                            synthesis_times[case].append(
                                fixture_server.synthesis_calls.copy()
                            )
                            evidence_hashes[case].append(
                                hashlib.sha256(
                                    json.dumps(evidence).encode()
                                ).hexdigest()
                            )
                            times[case].append(round(seconds * 1000, 1))
                        print(
                            engine,
                            case,
                            rep,
                            round(seconds, 3),
                            "s",
                            len(evidence),
                            "citations",
                            file=sys.stderr,
                            flush=True,
                        )
                result[engine] = {
                    case: {
                        "ms": samples,
                        "median_ms": statistics.median(samples) if samples else None,
                        "failures": failures[case],
                        "graph_ms": graph_times[case],
                        "answer_sha256": answer_hashes[case],
                        **(
                            {"synthesis_calls_ms": synthesis_times[case]}
                            if args.answer_url
                            else {}
                        ),
                        "evidence_sha256": evidence_hashes[case],
                    }
                    for case, samples in times.items()
                }
                result.setdefault("graph_resources", {})[engine] = {
                    "ready_seconds": ready_seconds,
                    "memory_after_turns": podman(
                        "stats", "--no-stream", "--format", "{{.MemUsage}}", container
                    ),
                }
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument(
        "--order", nargs=2, choices=("falkordb", "neo4j"), default=["neo4j", "falkordb"]
    )
    providers = parser.add_mutually_exclusive_group()
    providers.add_argument(
        "--answer-url",
        help="Responses endpoint for real synthesis with reproducible filters, graph plans and embeddings.",
    )
    providers.add_argument(
        "--chat-url",
        help="Optional Chat Completions generation endpoint. Only generated benchmark text is sent.",
    )
    parser.add_argument("--model")
    parser.add_argument(
        "--llama-no-thinking",
        action="store_true",
        help="For local llama.cpp synthesis, disable thinking, use temperature zero and cap output at 256 tokens.",
    )
    parser.add_argument("--cases", nargs="+", choices=PROMPTS, default=list(PROMPTS))
    args = parser.parse_args()
    if args.llama_no_thinking and not args.answer_url:
        parser.error("--llama-no-thinking requires --answer-url")
    if (
        args.repeats < 1
        or len(set(args.order)) != 2
        or bool(args.chat_url or args.answer_url) != bool(args.model)
    ):
        parser.error(
            "Choose both different backends, positive repeats and both or neither provider options"
        )
    # Keep stdout machine readable even during application bootstrap.
    from contextlib import redirect_stdout

    with redirect_stdout(sys.stderr):
        data = main(args)
    print(json.dumps(data, indent=2))
