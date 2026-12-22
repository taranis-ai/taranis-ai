import json
from hashlib import sha256
from pathlib import Path

import pytest
from fakeredis import FakeRedis
from models.file_transfer import TOKEN_HEADER, FileTransfer

from worker.config import Config
from worker.misc.sbom_import import sbom_import_task


FIXTURE = Path(__file__).resolve().parents[3] / "core/tests/test_data/sbom/software.cdx.json"


@pytest.fixture
def sbom_job(mock_job, monkeypatch, requests_mock):
    mock_job.connection = FakeRedis()
    mock_job.meta = {"user_id": "owner"}
    monkeypatch.setattr("worker.misc.sbom_import.get_current_job", lambda: mock_job)
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/worker/sbom-uploads/{mock_job.id}/start", json={"status": "PROCESSING"})
    requests_mock.post(f"{Config.TARANIS_CORE_URL}/tasks", json={"id": mock_job.id})
    return mock_job


def stage(job, raw):
    file = FileTransfer.begin(job.connection, job.meta["user_id"], "sbom", len(raw), 2, 60, expected=len(raw))
    return file.append(job.connection, 0, raw).finish(job.connection)


def test_worker_prepares_inventory_in_bounded_batches(requests_mock, monkeypatch, sbom_job):
    limit = 32 * 1024
    monkeypatch.setattr("worker.misc.sbom_import.MAX_CALLBACK_BYTES", limit)
    document = json.loads(FIXTURE.read_bytes())
    location = "é" * limit
    document["components"][0]["evidence"] = {"occurrences": [{"location": location}]}
    document["components"].extend({"type": "library", "name": f"package-{i}"} for i in range(150))
    endpoint = f"{Config.TARANIS_CORE_URL}/worker/sbom-uploads/{sbom_job.id}"
    raw = json.dumps(document).encode()
    file = stage(sbom_job, raw)
    begin = requests_mock.post(endpoint + "/begin", json={"status": "PROCESSING"})
    components = requests_mock.post(endpoint + "/components", json={"status": "PROCESSING"})
    requests_mock.post(endpoint + "/complete", json={"status": "READY", "import_id": "preview-id"})
    result = sbom_import_task(file.id)
    assert not sbom_job.connection.exists(file.key)
    assert begin.last_request.headers[TOKEN_HEADER] == file.worker_token
    assert begin.last_request.json()["sha256"] == sha256(raw).hexdigest()
    assert result == {"status": "READY", "import_id": "preview-id"}
    assert begin.last_request.json()["summary"]["component_count"] == 153
    assert begin.last_request.json()["summary"]["excluded_files"] == 1
    *chunks, last = components.request_history
    assert all(len(r.body) <= limit for r in components.request_history)
    assert all("Content-Range" in r.headers for r in chunks)
    first = json.loads(b"".join(r.body for r in chunks))
    assert first["offset"] == 0 and len(first["items"]) == 100
    assert any(location in occ["locations"] for item in first["items"] for occ in item["occurrences"])
    assert last.json()["offset"] == 100 and len(last.json()["items"]) == 53


def test_worker_reports_curated_invalid_sbom_error(requests_mock, sbom_job):
    endpoint = f"{Config.TARANIS_CORE_URL}/worker/sbom-uploads/{sbom_job.id}"
    file = stage(sbom_job, b"private malformed source")
    failure = requests_mock.post(endpoint + "/failure", json={"status": "FAILED"})
    with pytest.raises(RuntimeError, match="SBOM preparation failed"):
        sbom_import_task(file.id)
    assert not sbom_job.connection.exists(file.key)
    message = failure.last_request.json()["public_message"]
    assert "CycloneDX" in message
    assert "private malformed source" not in message
