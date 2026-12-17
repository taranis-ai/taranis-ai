import pytest
from fakeredis import FakeRedis
from niquests.exceptions import ConnectionError
from rq import Retry
from rq.job import Job

from worker.config import Config
from worker.endpoint_health import check_endpoint


def test_rejected_extraction_effort_keeps_endpoint_healthy(requests_mock):
    route = f"{Config.TARANIS_CORE_URL}/worker/endpoint-health/llm/test-id"
    config = {"base_url": "http://model.test/v1", "api_format": "chat_completions", "model": "gpt-4.1", "timeout": 10}
    requests_mock.get(route, json={"config": config, "extraction": {"api_format": "chat_completions", "reasoning_effort": "low"}})
    saved = requests_mock.post(route, json={"accepted": True})
    upstream = requests_mock.post(
        "http://model.test/v1/chat/completions",
        [
            {"status_code": 400, "json": {"error": {"message": "Unsupported parameter"}}},
            {"json": {"choices": [{"message": {"content": "OK"}}]}},
        ],
    )
    check_endpoint("llm", "test-id", "current-check")
    assert saved.last_request.json() == {"check_id": "current-check", "healthy": True, "extraction_rejected": True}
    assert upstream.request_history[0].json()["reasoning_effort"] == "low"
    assert "reasoning_effort" not in upstream.last_request.json()
    assert max(upstream.last_request.timeout) < config["timeout"]


@pytest.mark.parametrize("api_format", ["responses", "chat_completions"])
def test_batch_endpoint_check_waits_for_inference(requests_mock, monkeypatch, api_format):
    config = {
        "name": "Batch probe",
        "base_url": "https://batch.test/api/v1",
        "model": "deepseek/deepseek-v4.1-flash:batch",
        "processing_mode": "openrouter_batch",
        "api_format": api_format,
        "api_key": "probe-key",
        "timeout": 10,
    }
    other_format = "chat_completions" if api_format == "responses" else "responses"
    config["api_formats"] = {
        "embeddings": {"model": "embed-model"},
        "systemone": {"model": "topic-model", "base_url": "https://batch.test/api/classify"},
        api_format: {"model": config["model"]},
        other_format: {"model": config["model"]},
    }
    embeddings = requests_mock.post("https://batch.test/api/v1/embeddings", json={"data": [{"embedding": [1.0, 0.0]}]})
    decisions = requests_mock.post(
        "https://batch.test/api/classify",
        json={"answers": {"probe": {"type": "choice", "choice": "OK", "probabilities": {"OK": 1.0, "other": 0.0}}}},
    )
    route = f"{Config.TARANIS_CORE_URL}/worker/endpoint-health/llm/test-id"
    requests_mock.get(route, json={"config": config})
    saved = requests_mock.post(route, json={"accepted": True})
    submitted = requests_mock.post(
        f"{config['base_url']}/batches",
        [
            {"status_code": 202, "json": {"id": "batch_probe", "status": "validating"}},
            {"status_code": 202, "json": {"id": "batch_other", "status": "validating"}},
        ],
    )
    job = Job.create(check_endpoint, connection=FakeRedis())
    job.save()
    monkeypatch.setattr("worker.endpoint_health.get_current_job", lambda: job)
    assert isinstance(check_endpoint("llm", "test-id", "current-check"), Retry)
    assert saved.call_count == 0
    assert submitted.call_count == 2
    assert decisions.call_count == 1
    assert embeddings.call_count == 1
    request_id = submitted.request_history[0].json()["requests"][0]["custom_id"]
    other_id = submitted.request_history[1].json()["requests"][0]["custom_id"]
    requests_mock.get(f"{config['base_url']}/batches/batch_probe", json={"status": "in_progress"})
    requests_mock.get(f"{config['base_url']}/batches/batch_other", json={"status": "in_progress"})
    job = Job.fetch(job.id, connection=job.connection)
    assert isinstance(check_endpoint("llm", "test-id", "current-check"), Retry)
    assert saved.call_count == 0
    responses_body = {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}]}
    chat_body = {"choices": [{"message": {"content": "OK"}}]}
    body = chat_body if api_format == "chat_completions" else responses_body
    other_body = responses_body if api_format == "chat_completions" else chat_body
    completed = requests_mock.get(
        f"{config['base_url']}/batches/batch_probe",
        json={"status": "completed", "results": [{"custom_id": request_id, "response": {"status_code": 200, "body": body}}]},
    )
    assert isinstance(check_endpoint("llm", "test-id", "current-check"), Retry)
    job = Job.fetch(job.id, connection=job.connection)
    finished = job.meta["llm_batch_probe"][api_format]
    assert finished["healthy"] is True
    finished["batches"][0]["submitted_at"] -= 26 * 3600
    job.save_meta()
    requests_mock.get(
        f"{config['base_url']}/batches/batch_other",
        json={"status": "completed", "results": [{"custom_id": other_id, "response": {"status_code": 200, "body": other_body}}]},
    )
    check_endpoint("llm", "test-id", "current-check")
    assert saved.last_request.json() == {"check_id": "current-check", "healthy": True, "embedding_dimensions": 2}
    assert submitted.call_count == 2
    assert decisions.call_count == 1
    assert completed.call_count == 1
    assert decisions.last_request.json()["model"] == "topic-model"
    assert embeddings.call_count == 1
    assert embeddings.last_request.json()["model"] == "embed-model"
    assert "dimensions" not in embeddings.last_request.json()
    assert "llm_batch_probe" not in job.meta


@pytest.mark.parametrize(
    ("kind", "config", "url", "result"),
    [
        (
            "llm",
            {"base_url": "http://model.test/v1", "api_format": "responses", "model": "test-model", "api_key": "test-secret", "timeout": 10},
            "http://model.test/v1/responses",
            {"status": "completed", "error": None, "output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}]},
        ),
        (
            "llm",
            {"base_url": "http://model.test/v1", "api_format": "chat_completions", "timeout": 10},
            "http://model.test/v1/chat/completions",
            {"choices": [{"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}]},
        ),
        (
            "llm",
            {"base_url": "http://model.test/v1/systemone", "api_format": "systemone", "timeout": 10},
            "http://model.test/v1/systemone",
            {"answers": {"probe": {"type": "choice", "choice": "OK", "probabilities": {"OK": 1.0, "other": 0.0}}}},
        ),
        (
            "llm",
            {"base_url": "http://model.test/v1/decisions", "api_format": "openai_decisions", "timeout": 10},
            "http://model.test/v1/decisions",
            {
                "answers": [
                    {
                        "type": "choice",
                        "name": "probe",
                        "choice": "OK",
                        "probabilities": [{"value": "OK", "probability": 1.0}, {"value": "other", "probability": 0.0}],
                    }
                ]
            },
        ),
        (
            "llm",
            {"base_url": "http://model.test/v1", "api_format": "embeddings", "model": "test-model", "timeout": 10},
            "http://model.test/v1/embeddings",
            {"data": [{"embedding": [1, 0]}]},
        ),
    ],
)
def test_endpoint_check_failure_and_recovery(requests_mock, kind, config, url, result):
    route = f"{Config.TARANIS_CORE_URL}/worker/endpoint-health/{kind}/test-id"
    requests_mock.get(
        route,
        json={"config": config, "extraction": {"api_format": config["api_format"], "reasoning_effort": "none"}},
    )
    saved = requests_mock.post(route, json={"accepted": True})
    upstream = requests_mock.post(
        url,
        [
            {"exc": ConnectionError("private exception detail")},
            {"status_code": 401, "text": "private upstream detail"},
            {"json": {"unexpected": 123}},
            {"json": result},
        ],
    )
    for _ in range(3):
        with pytest.raises(RuntimeError, match="^Endpoint check failed$"):
            check_endpoint(kind, "test-id", "current-check")
        assert saved.last_request.json() == {"check_id": "current-check", "healthy": False}
    requests_mock.get(route, json={"config": {}})
    with pytest.raises(RuntimeError, match="^Endpoint check failed$"):
        check_endpoint(kind, "test-id", "current-check")
    assert saved.last_request.json() == {"check_id": "current-check", "healthy": False}
    requests_mock.get(
        route,
        json={"config": config, "extraction": {"api_format": config["api_format"], "reasoning_effort": "none"}},
    )
    check_endpoint(kind, "test-id", "current-check")
    assert saved.last_request.json()["healthy"] is True
    if config["api_format"] == "responses":
        assert upstream.last_request.json()["reasoning"] == {"effort": "none"}
    elif config["api_format"] == "chat_completions":
        assert upstream.last_request.json()["reasoning_effort"] == "none"
    if config.get("api_key"):
        assert upstream.last_request.headers["Authorization"] == "Bearer test-secret"
        assert upstream.last_request.json()["model"] == "test-model"
    requests_mock.get(route, json={"skip": True})
    check_endpoint(kind, "test-id", "old-check")
    assert upstream.call_count == 4
    if config["api_format"] == "embeddings":
        assert "dimensions" not in upstream.last_request.json()
        assert saved.last_request.json()["embedding_dimensions"] == 2
        requests_mock.get(route, json={"config": {**config, "dimensions": 2}})
        check_endpoint(kind, "test-id", "current-check")
        assert upstream.last_request.json()["dimensions"] == 2
        requests_mock.get(route, json={"config": {**config, "dimensions": 3}})
        with pytest.raises(RuntimeError, match="^Embedding output dimensions do not match"):
            check_endpoint(kind, "test-id", "current-check")
        assert saved.last_request.json()["healthy"] is False
        assert saved.last_request.json()["failure_reason"] == "embedding_dimensions_mismatch"
    extra_format = "responses" if config["api_format"] in {"systemone", "openai_decisions"} else "systemone"
    extra_url = "https://other-path.test/v1" if extra_format == "responses" else "https://other-path.test/api/classify"
    extra_result = (
        {"output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}]}
        if extra_format == "responses"
        else {"answers": {"probe": {"type": "choice", "choice": "OK", "probabilities": {"OK": 1.0, "other": 0.0}}}}
    )
    extra = requests_mock.post(extra_url + ("/responses" if extra_format == "responses" else ""), json=extra_result)
    combined = {
        **config,
        "api_formats": {
            config["api_format"]: {"model": config.get("model", "")},
            extra_format: {"model": "other-model", "base_url": extra_url},
        },
    }
    requests_mock.get(route, json={"config": combined})
    check_endpoint(kind, "test-id", "combined-check")
    assert saved.last_request.json()["healthy"] is True
    assert extra.last_request.json()["model"] == "other-model"
    requests_mock.post(extra.last_request.url, status_code=503)
    with pytest.raises(RuntimeError, match="^Endpoint check failed$"):
        check_endpoint(kind, "test-id", "combined-check")
    assert saved.last_request.json()["healthy"] is False
