import json
from datetime import datetime

import pytest
from models.scanmate import prepare_scanmate

from core.model.asset import Asset, AssetGroup
from core.model.organization import Organization
from core.service.runtime_evidence import record_scanmate, runtime_evidence


@pytest.fixture
def report():
    return {
        "schema_version": 2,
        "inventory": {"id": "capture", "source": "lab"},
        "status": "complete",
        "collected_at": "2026-01-01T00:01:00Z",
        "hosts": [
            {
                "id": "host",
                "host_key": "node",
                "alias": "ssh",
                "network_namespace_id": "root",
                "collection": {"external": "complete", "runtime": "complete", "docker": "complete", "observed_at": ["2026-01-01T00:00:00Z"]},
            }
        ],
        "containers": [
            {
                "id": "app",
                "host_id": "host",
                "network_namespace_id": "net",
                "identity": ["name", "web"],
                "published_ports": [{"protocol": "tcp", "host_address": "0.0.0.0", "host_port": 8080, "container_port": 80}],
            }
        ],
        "network_namespaces": [
            {"id": "root", "host_id": "host", "is_host": True, "container_ids": []},
            {"id": "net", "host_id": "host", "is_host": False, "container_ids": ["app"]},
        ],
        "processes": [
            {"id": "p", "host_id": "host", "container_id": "app", "pid": 42, "started_ticks": 5, "name": "web", "packages": ["host-only"]}
        ],
        "endpoints": [
            {
                "id": "http",
                "host_id": "host",
                "network_namespace_id": "net",
                "container_ids": ["app"],
                "address": "192.0.2.1",
                "port": 80,
                "protocol": "tcp",
                "runtime_observed": True,
                "process_ids": ["p"],
            }
        ],
        "relationships": [
            {
                "id": "flow",
                "kind": "observed_communication",
                "direction": "consumer_to_service",
                "source_host_id": "host",
                "source_network_namespace_id": "root",
                "source_container_ids": [],
                "source_process_ids": [],
                "target_endpoint_id": "http",
                "evidence": [
                    {
                        "kind": "listener_match",
                        "observed_at": "2026-01-01T01:00:00+01:00",
                        "local": {"address": "192.0.2.2", "port": 45000},
                        "remote": {"address": "192.0.2.1", "port": 80},
                    }
                ],
            }
        ],
    }


@pytest.fixture
def assets(isolated_commits, admin_user):
    group = AssetGroup("Lab", "", admin_user.organization_id)
    host = Asset("host", "", "", group)
    app = Asset("web", "", "", group)
    isolated_commits.add_all([group, host, app])
    isolated_commits.flush()
    return {"node": host.id, "node/docker/container/web": app.id}


def test_last_positive_sighting_and_history(admin_user, assets, report):
    host, app = assets.values()
    original = json.dumps(report).encode()
    first = record_scanmate(admin_user, "lab", original, assets)
    assert record_scanmate(admin_user, "lab", original, {}).id == first.id
    report["status"] = "partial"
    report["processes"][0]["pid"] = 81
    sample = report["relationships"][0]["evidence"][0]
    sample["local"]["port"] = 46000
    sample["observed_at"] = "2026-01-01T00:05:00Z"
    report["collected_at"] = "2026-01-01T00:06:00Z"
    recent = record_scanmate(admin_user, "lab", json.dumps(report).encode(), {})
    record_scanmate(admin_user, "lab", original + b"\n", {})
    report["relationships"] = []
    report["collected_at"] = "2026-01-01T00:10:00Z"
    record_scanmate(admin_user, "lab", json.dumps(report).encode(), {})

    current = runtime_evidence(admin_user, app)
    assert sorted(row.kind for row in current) == ["listener", "observed_communication", "published", "runs_on"]
    edge = next(row for row in current if row.kind == "observed_communication")
    assert (edge.asset_id, edge.peer_asset_id, edge.report_id) == (host, app, recent.id)
    assert edge.observed_at == datetime(2026, 1, 1, 0, 5)
    assert edge.observed_at != recent.imported_at
    assert edge.evidence["target_processes"][0]["packages"] == []
    history = [row for row in runtime_evidence(admin_user, host, history=True) if row.kind == edge.kind]
    assert [row.evidence["relationship"]["evidence"][0]["local"]["port"] for row in history] == [46000, 45000, 45000]
    assert [row.evidence["target_processes"][0]["pid"] for row in history] == [81, 42, 42]


def test_both_ends_require_current_access(isolated_commits, admin_user, assets, report):
    raw = json.dumps(report).encode()
    record_scanmate(admin_user, "lab", raw, assets)
    host, app = assets.values()
    other = AssetGroup("Other", "", Organization("Other"))
    isolated_commits.add(other)
    isolated_commits.get(Asset, app).asset_group_id = other.id
    assert runtime_evidence(admin_user, host) == []
    with pytest.raises(PermissionError):
        record_scanmate(admin_user, "lab", raw, {})


def test_scoped_owners_and_unresolved_peer(report):
    endpoint = report["endpoints"][0]
    endpoint["network_namespace_id"] = "root"
    with pytest.raises(ValueError, match="namespace"):
        prepare_scanmate(json.dumps(report).encode(), "lab")
    endpoint.update(host_id=None, network_namespace_id=None, process_ids=[], container_ids=[], runtime_observed=False)
    edge = report["relationships"][0]
    edge["direction"] = "unknown"
    edge["evidence"][0]["kind"] = "recently_closed_socket"
    capture = prepare_scanmate(json.dumps(report).encode(), "lab")
    flow = next(row for row in capture.observations if row.kind == "observed_communication")
    assert flow.peer is None
    assert flow.evidence["relationship"]["direction"] == "unknown"
    assert flow.evidence["source_processes"] == []


def test_shared_network_requires_process_evidence_for_workload_ownership(report):
    report["containers"].append({"id": "proxy", "host_id": "host", "network_namespace_id": "net", "identity": ["name", "proxy"]})
    report["network_namespaces"][1]["container_ids"].append("proxy")
    endpoint = report["endpoints"][0]
    report["endpoints"].append(dict(endpoint, id="unknown", process_ids=[], container_ids=[], port=9000))
    capture = prepare_scanmate(json.dumps(report).encode(), "lab")
    listeners = {row.evidence["endpoint"]["port"]: row.asset for row in capture.observations if row.kind == "listener"}
    assert listeners == {80: "node/docker/container/web", 9000: "node"}
    assert [row.peer for row in capture.observations if row.kind == "observed_communication"] == ["node/docker/container/web"]
