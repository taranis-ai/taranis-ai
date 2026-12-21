import json
from pathlib import Path

from worker.config import Config
from worker.misc.sbom_import import sbom_import_task


FIXTURE = Path(__file__).resolve().parents[3] / "core/tests/test_data/sbom/software.cdx.json"


def test_worker_prepares_inventory_in_bounded_batches(requests_mock, monkeypatch):
    limit = 32 * 1024
    monkeypatch.setattr("worker.misc.sbom_import.MAX_CALLBACK_BYTES", limit)
    document = json.loads(FIXTURE.read_bytes())
    location = "é" * limit
    document["components"][0]["evidence"] = {"occurrences": [{"location": location}]}
    document["components"].extend({"type": "library", "name": f"package-{i}"} for i in range(150))
    endpoint = f"{Config.TARANIS_CORE_URL}/worker/sbom-uploads/upload-id"
    requests_mock.get(endpoint, content=json.dumps(document).encode())
    begin = requests_mock.post(endpoint + "/begin", json={"status": "PROCESSING"})
    components = requests_mock.post(endpoint + "/components", json={"status": "PROCESSING"})
    requests_mock.post(endpoint + "/complete", json={"status": "READY", "import_id": "preview-id"})
    result = sbom_import_task("upload-id")
    assert result == {"status": "READY", "import_id": "preview-id"}
    assert begin.last_request.json()["component_count"] == 153
    assert begin.last_request.json()["excluded_files"] == 1
    *chunks, last = components.request_history
    assert all(len(r.body) <= limit for r in components.request_history)
    assert all("Content-Range" in r.headers for r in chunks)
    first = json.loads(b"".join(r.body for r in chunks))
    assert first["offset"] == 0 and len(first["items"]) == 100
    assert any(location in occ["locations"] for item in first["items"] for occ in item["occurrences"])
    assert last.json()["offset"] == 100 and len(last.json()["items"]) == 53


def test_worker_reports_curated_invalid_sbom_error(requests_mock):
    import pytest

    endpoint = f"{Config.TARANIS_CORE_URL}/worker/sbom-uploads/invalid"
    requests_mock.get(endpoint, content=b"private malformed source")
    failure = requests_mock.post(endpoint + "/failure", json={"status": "FAILED"})
    with pytest.raises(RuntimeError, match="SBOM preparation failed"):
        sbom_import_task("invalid")
    message = failure.last_request.json()["public_message"]
    assert "CycloneDX" in message
    assert "private malformed source" not in message
