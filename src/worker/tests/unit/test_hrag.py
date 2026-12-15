import json
from unittest.mock import AsyncMock

import pytest
from fakeredis import FakeRedis
from rq.job import Job

from worker.config import Config
from worker.hrag import index_item, reconcile_index


def test_worker_claim_extraction_and_cached_retry(requests_mock, monkeypatch):
    connection = FakeRedis()
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/tasks/changed", json={})
    result = requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"saved": True})
    reconciliation = requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/hrag/reconcile", json={"queued": 1})
    Job.create(reconcile_index, args=["generation"], connection=connection, meta={"user_id": "admin"}).perform()
    assert reconciliation.last_request.headers["X-Task-User-Id"] == result.last_request.json()["user_id"] == "admin"
    assert reconciliation.last_request.json() == {"action": "reconcile", "generation_id": "generation", "reset": False, "cursor": None}
    route = f"{Config.TARANIS_CORE_URL}/worker/hrag/index/test-index"
    content = "Acme did not attack Beta."
    job = {
        "id": "test-index",
        "token": "lease",
        "fingerprint": "a" * 64,
        "pipeline": "extraction",
        "content": content,
        "endpoint": {"name": "extract", "base_url": "https://provider.invalid/v1", "api_format": "responses"},
        "verification_endpoint": {"name": "verify", "base_url": "https://verify.invalid/v1/systemone", "api_format": "systemone"},
        "reasoning_effort": "none",
        "dimensions": 0,
    }
    claim = requests_mock.post(route, json=job)
    submitted = requests_mock.put(route, json={"message": "accepted"})
    compact = {
        "entities": [{"id": "a", "name": "Acme", "type": "ORG"}, {"id": "b", "name": "Beta", "type": "ORG"}],
        "relations": [
            {"source_id": "a", "target_id": "b", "type": "ATTACKS", "quote": content, "assertion": "affirmed"},
            {"source_id": "a", "target_id": "b", "type": "OWNS", "quote": content, "assertion": "affirmed"},
            {"source_id": "a", "target_id": "b", "type": "USES", "quote": content, "assertion": "affirmed"},
        ],
    }
    invalid = {**compact, "entities": [{**compact["entities"][0], "name": "Absent"}, compact["entities"][1]]}
    inference = AsyncMock(side_effect=[{"output_text": json.dumps(invalid)}, {"output_text": json.dumps(compact)}])
    monkeypatch.setattr("llm_bot.client.LLMClient.create_response", inference)
    verification = AsyncMock(
        return_value={
            "relation_0": {"affirmed": 0.0, "negated": 1.0, "uncertain": 0.0, "not_stated": 0.0},
            "relation_1": {"affirmed": 0.0, "negated": 0.0, "uncertain": 0.0, "not_stated": 1.0},
        }
    )
    monkeypatch.setattr("llm_bot.decisions_client.DecisionsClient.create_decision", verification)
    Job.create(index_item, args=["test-index"], connection=connection, meta={"user_id": "admin"}).perform()
    assert claim.last_request.headers["X-Task-User-Id"] == submitted.last_request.headers["X-Task-User-Id"] == "admin"
    stored = submitted.last_request.json()["extraction"]
    assert stored["entities"][0]["evidence"] == {"start": 0, "end": 4, "quote": "Acme"}
    assert stored["relations"][0]["evidence"] == {"start": 0, "end": len(content), "quote": content}
    assert stored["relations"][0]["assertion"] == "negated"
    assert len(stored["relations"]) == 1
    assert verification.await_count == 1
    assert set(verification.call_args.args[1]) == {"relation_0", "relation_1"}
    assert "cyberattack" in verification.call_args.args[1]["relation_0"].instructions
    assert inference.await_count == 2
    assert content in inference.call_args_list[0].args[1]
    requests_mock.post(route, json={**job, "cached_result": stored})
    index_item("test-index")
    assert inference.await_count == 2
    requests_mock.post(
        route,
        json={
            **job,
            "pipeline": "embedding",
            "dimensions": 3,
            "endpoint": {**job["endpoint"], "api_format": "embeddings"},
            "chunks": [{"start": 0, "end": len(content)}],
        },
    )
    embedding = requests_mock.post("https://provider.invalid/v1/embeddings", json={"data": [{"embedding": [1, 0, 0]}]})
    index_item("test-index")
    assert embedding.last_request.json() == {"input": [content], "encoding_format": "float"}
    assert submitted.last_request.json()["chunks"] == [{"start": 0, "end": len(content), "embedding": [1, 0, 0]}]
    for vector in ([1, 0], [float("nan"), 1, 0]):
        requests_mock.post("https://provider.invalid/v1/embeddings", json={"data": [{"embedding": vector}]})
        message = "^Embedding output dimensions do not match" if len(vector) == 2 else "^HRAG indexing failed$"
        previous = submitted.call_count
        with pytest.raises(RuntimeError, match=message):
            index_item("test-index")
        assert submitted.call_count == previous + 1
        assert submitted.last_request.json()["failure"] == "retryable"
        assert "NaN" not in submitted.last_request.text
    requests_mock.post(
        route,
        json={
            **job,
            "pipeline": "embedding",
            "dimensions": 3,
            "endpoint": {**job["endpoint"], "api_format": "embeddings"},
            "title": "Update",
            "chunks": [{"start": 0, "end": 4}, {"start": 5, "end": len(content)}],
        },
    )
    embedding = requests_mock.post(
        "https://provider.invalid/v1/embeddings", json={"data": [{"index": 1, "embedding": [0, 1, 0]}, {"index": 0, "embedding": [1, 0, 0]}]}
    )
    index_item("test-index")
    assert embedding.last_request.json()["input"] == ["Update\n\nAcme", "Update\n\ndid not attack Beta."]
    assert submitted.last_request.json()["chunks"] == [
        {"start": 0, "end": 4, "embedding": [1, 0, 0]},
        {"start": 5, "end": len(content), "embedding": [0, 1, 0]},
    ]
    requests_mock.post(route, json=job)
    inference.side_effect = None
    inference.return_value = {"output_text": json.dumps(compact)}
    verification.side_effect = TimeoutError("private verification failure")
    with pytest.raises(RuntimeError, match="^HRAG indexing failed$"):
        index_item("test-index")
    assert submitted.last_request.json()["failure"] == "retryable"
    assert submitted.last_request.json()["extraction"] is None

    requests_mock.post(route, json={**job, "verification_endpoint": None})
    verified_calls = verification.await_count
    index_item("test-index")
    unverified = submitted.last_request.json()["extraction"]
    assert len(unverified["relations"]) == 2
    assert all(relation["assertion"] == "affirmed" for relation in unverified["relations"])
    assert unverified["relations"][0]["evidence"]["quote"] == content
    assert verification.await_count == verified_calls
    requests_mock.post(route, json={**job, "verification_endpoint": None, "extraction_profile": "general"})
    index_item("test-index")
    general = submitted.last_request.json()["extraction"]
    assert [relation["type"] for relation in general["relations"]] == ["OWNS"]
    schema = json.loads(inference.call_args.args[1])["schema"]
    assert "PARTICIPATES_IN" not in {relation["name"] for relation in schema["relation_types"]}
    assert "CAMPAIGN" not in {entity["name"] for entity in schema["entity_types"]}
    assert "OWNS: Explicit ownership" in inference.call_args.args[0]
    # A stale result is a normal race: no failure callback and no failed job.
    stale = requests_mock.put(route, status_code=409, json={"error": "Stale HRAG result"})
    index_item("test-index")
    assert stale.call_count == 1 and stale.last_request.json()["failure"] is None
