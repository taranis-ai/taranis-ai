import json
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import pytest
from models.file_transfer import PART_SIZE, TOKEN_HEADER, FileTransfer
from models.sbom_parser import SbomValidationError, parse_sbom

from core.managers import queue_manager
from core.managers.db_manager import db
from core.model.asset import Asset, AssetCpe, AssetGroup, AssetObservable, AssetTag, AssetVulnerability
from core.model.asset_intelligence import AssetMatchRun
from core.model.asset_sbom import AssetSbomComponent, AssetSbomImport, AssetSbomUpload
from core.model.attribute import AttributeType
from core.model.news_item_attribute import NewsItemAttribute
from core.model.organization import Organization
from core.model.permission import Permission
from core.model.report_item import ReportItem, ReportItemAttribute, ReportItemCpe
from core.model.report_item_type import ReportItemType
from core.model.role import Role, TLPLevel
from core.model.role_based_access import ItemType
from core.model.user import User
from tests.application.support.builders import build_news_item_payload, create_osint_source, create_story
from tests.application.support.rbac import grant_acl


FIXTURE = Path(__file__).resolve().parents[1] / "test_data/sbom/software.cdx.json"


def stage(client, headers, raw=None, target=None):
    raw = raw or FIXTURE.read_bytes()
    response = client.post(
        "/api/assets/sbom-imports", query_string={"asset_id": target}, headers=headers, json={"filename": "host.json", "size": len(raw)}
    )
    if response.status_code >= 400:
        return response
    url = f"/api/assets/sbom-uploads/{response.json['id']}"
    size = response.json["part_size"]
    for index, offset in enumerate(range(0, len(raw), size)):
        part = client.put(f"{url}/parts/{index}", headers=headers, data=raw[offset : offset + size])
        assert part.status_code == 204, part.json
    return client.post(f"{url}/complete", headers=headers)


def claim_upload(upload_id, worker_headers):
    redis = queue_manager.queue_manager.redis
    upload = db.session.get(AssetSbomUpload, upload_id)
    file = FileTransfer.get(redis, upload.file_id, "sbom", upload.user_id).claim(redis)
    return file, {**worker_headers, TOKEN_HEADER: file.worker_token}


def upload(client, headers, api_header, document=None, target=None):
    response = stage(client, headers, json.dumps(document).encode() if document is not None else None, target)
    assert response.status_code in (200, 202), response.json
    if response.json["status"] != "READY":
        prepare_upload(client, response.json["id"], api_header)
    progress = client.get(f"/api/assets/sbom-uploads/{response.json['id']}", headers=headers)
    return client.get(f"/api/assets/sbom-imports/{progress.json['import_id']}", headers=headers, query_string={"asset_id": target})


def prepare_upload(client, upload_id, worker_headers):
    from models.sbom import SBOM_BATCH_SIZE

    endpoint = f"/api/worker/sbom-uploads/{upload_id}"
    redis = queue_manager.queue_manager.redis
    file, worker_headers = claim_upload(upload_id, worker_headers)
    assert client.post(endpoint + "/start", headers=worker_headers).status_code == 200
    raw = b"".join(file.parts(redis))
    parsed = parse_sbom(raw)
    response = client.post(
        endpoint + "/begin", headers=worker_headers, json={"summary": parsed.summary.model_dump(), "sha256": sha256(raw).hexdigest()}
    )
    assert response.status_code == 200, response.json
    for offset in range(0, len(parsed.components), SBOM_BATCH_SIZE):
        response = client.post(
            endpoint + "/components",
            headers=worker_headers,
            json={"offset": offset, "items": [item.model_dump() for item in parsed.components[offset : offset + SBOM_BATCH_SIZE]]},
        )
        assert response.status_code == 200, response.json
    response = client.post(endpoint + "/complete", headers=worker_headers, json={})
    assert response.status_code == 200, response.json
    file.delete(redis)


@pytest.mark.parametrize("version", ["1.5", "1.6", "1.7"])
def test_cyclonedx_inventory_preserves_identity_and_coverage(version):
    document = json.loads(FIXTURE.read_bytes())
    document["specVersion"] = version
    document.pop("version")
    document["components"][0]["publisher"] = "Vendor B"
    document["components"][1]["publisher"] = "Vendor A"
    document["components"][0]["evidence"] = {
        "occurrences": [{"bom-ref": "installation-a", "location": "usr/lib/libssl.so"}, {"location": "opt/lib/libssl.so"}]
    }
    parsed = parse_sbom(json.dumps(document).encode())
    summary, components = parsed.summary, parsed.components
    assert summary.software_records == 4
    assert summary.excluded_files == 1
    assert summary.component_count == 3
    assert summary.components_with_cpes == 2
    assert summary.invalid_cpe_count == 1
    openssl = next(c for c in components if c.purl == "pkg:generic/openssl@3.0.2")
    assert openssl.suppliers == ["Vendor A", "Vendor B"]
    assert openssl.cpes == [document["components"][0]["cpe"]]
    assert [(o.reference, o.occurrence_reference, o.locations) for o in openssl.occurrences] == [
        ("openssl-a", "installation-a", ["usr/lib/libssl.so"]),
        ("openssl-a", "", ["opt/lib/libssl.so"]),
        ("openssl-b", "", ["opt/app/libssl.so"]),
    ]
    assert next(c for c in components if c.purl.startswith("pkg:gem/")).cpes


@pytest.mark.parametrize("raw", [b"not json", b"[]", b'{"bomFormat":"SPDX"}', b'{"bomFormat":"CycloneDX","specVersion":"1.7","version":1}'])
def test_rejects_unsupported_or_cpe_free_documents(raw):
    with pytest.raises(SbomValidationError):
        parse_sbom(raw)


@pytest.mark.parametrize(
    ("source_name", "suggested_name"),
    [
        ("SBOMProber / spwebcam", "spwebcam"),
        ("\u00a0SBOMProber\u00a0/\u00a0spwebcam\u00a0", "spwebcam"),
        ("Group / host / subsystem", "host / subsystem"),
        ("  spwebcam  ", "spwebcam"),
        ("path/to/host", "path/to/host"),
        (" / spwebcam", "/ spwebcam"),
        ("Group / ", "Group /"),
    ],
)
def test_import_suggests_shorter_name_and_preserves_source(source_name, suggested_name):
    document = json.loads(FIXTURE.read_bytes())
    document["metadata"]["component"]["name"] = source_name
    summary = parse_sbom(json.dumps(document).encode()).summary
    assert summary.suggested_name == suggested_name
    assert summary.source_name == source_name


def test_asset_import_preview_confirmation_and_inventory(client, auth_header, api_header, isolated_commits):
    before = db.session.query(Asset).count()
    response = upload(client, auth_header, api_header)
    assert response.status_code == 200, response.json
    preview = response.json
    assert db.session.query(Asset).count() == before
    endpoint = f"/api/assets/sbom-imports/{preview['id']}"
    assert upload(client, auth_header, api_header).json["id"] == preview["id"]
    assert client.get(endpoint, headers=auth_header).json["summary"]["component_count"] == 3
    assert client.post(endpoint, headers=auth_header, json={"name": "", "asset_group_id": "default"}).status_code == 400
    assert db.session.query(Asset).count() == before
    group = AssetGroup.get_default_group()
    created = client.post(
        endpoint,
        headers=auth_header,
        json={"name": "Customer portal", "asset_group_id": group.id, "tags": [" SBOMProber ", "SBOMPROBER", "sbomprober_network", ""]},
    )
    assert created.status_code == 201, created.json
    asset_id = created.json["id"]
    repeated = client.post(endpoint, headers=auth_header, json={"name": "Different name", "asset_group_id": group.id})
    assert repeated.status_code == 200
    assert repeated.json["id"] == asset_id
    assert db.session.query(Asset).count() == before + 1
    asset = Asset.get(asset_id)
    assert asset.name == "Customer portal"
    assert client.get(f"/api/assets/{asset_id}", headers=auth_header).json["tags"] == ["sbomprober", "sbomprober_network"]
    assert len(asset.asset_cpes) == 2
    inventory = client.get(f"/api/assets/{asset_id}/sbom", headers=auth_header)
    assert inventory.status_code == 200
    assert inventory.json["sha256"] == preview["sha256"]
    assert inventory.json["components"] == preview["components"]
    assert client.delete(f"/api/assets/{asset_id}", headers=auth_header).status_code == 200
    assert not db.session.scalar(db.select(AssetTag).filter_by(asset_id=asset_id))
    assert db.session.get(AssetSbomImport, preview["id"]) is None
    assert not db.session.scalar(db.select(AssetSbomComponent).filter_by(import_id=preview["id"]))


def test_import_boundaries_persistent_preview_and_pagination(client, auth_header, api_header, auth_header_user_permissions, isolated_commits):
    document = json.loads(FIXTURE.read_bytes())
    document["components"].extend({"name": f"component-{i}", "type": "library"} for i in range(55))
    response = upload(client, auth_header, api_header, document)
    assert response.status_code == 200
    endpoint = f"/api/assets/sbom-imports/{response.json['id']}"
    assert len(response.json["components"]) == 50
    assert len(client.get(endpoint + "?page=2", headers=auth_header).json["components"]) == 8
    other_user = User.find_by_name("user")
    original_roles = list(other_user.roles)
    other_user.roles = list(User.find_by_name("admin").roles)
    db.session.commit()
    assert client.get(endpoint, headers=auth_header_user_permissions).status_code == 404
    assert (
        client.post(endpoint, headers=auth_header_user_permissions, json={"name": "Private", "asset_group_id": "default"}).status_code == 404
    )
    other_user.roles = original_roles
    db.session.commit()
    other_org = Organization(name="Other SBOM organization")
    db.session.add(other_org)
    db.session.flush()
    other_group = AssetGroup(name="Private hosts", description="", organization=other_org)
    db.session.add(other_group)
    db.session.commit()
    denied = client.post(endpoint, headers=auth_header, json={"name": "Denied", "asset_group_id": other_group.id})
    assert denied.status_code == 403
    record = db.session.get(AssetSbomImport, response.json["id"])
    record.created -= timedelta(days=60)
    db.session.commit()
    assert upload(client, auth_header, api_header).status_code == 200
    owner = User.find_by_name("admin")
    owner.roles = [Role("Asset creator", permissions=["ASSETS_CREATE"])]
    db.session.commit()
    assert client.get("/api/asset-groups", headers=auth_header).status_code == 403
    reopened = upload(client, auth_header, api_header, document).json
    assert reopened["id"] == record.id
    group = AssetGroup.get_default_group()
    assert {"id": group.id, "name": group.name} in reopened["groups"]
    assert other_group.id not in {choice["id"] for choice in reopened["groups"]}
    created = client.post(endpoint, headers=auth_header, json={"name": "Saved preview", "asset_group_id": group.id})
    assert created.status_code == 201
    assert client.get(f"/api/assets/{created.json['id']}/sbom", headers=auth_header).status_code == 403
    assert client.get(endpoint, headers=auth_header_user_permissions).status_code == 403
    assert (
        client.post(endpoint, headers=auth_header_user_permissions, json={"name": "Private", "asset_group_id": "default"}).status_code == 403
    )


def test_asset_inventory_uses_current_organization_access(client, auth_header, api_header, isolated_commits):
    user = User.find_by_name("admin")
    user.organization = Organization("Organization without groups")
    db.session.commit()
    assert client.get("/api/asset-groups", headers=auth_header).json["items"] == []
    preview = upload(client, auth_header, api_header).json
    created = client.post(
        f"/api/assets/sbom-imports/{preview['id']}", headers=auth_header, json={"name": "Private", "asset_group_id": "default"}
    )
    assert created.status_code == 201
    group = Asset.get(created.json["id"]).asset_group
    assert group.organization == user.organization
    organization = Organization(name="New SBOM owner")
    db.session.add(organization)
    db.session.flush()
    group.organization = organization
    db.session.commit()
    assert client.get(f"/api/assets/{created.json['id']}/sbom", headers=auth_header).status_code == 404
    assert client.get(f"/api/assets/sbom-imports/{preview['id']}", headers=auth_header).status_code == 404

    details = {"name": "Manual host", "description": "", "serial": ""}
    assert client.post("/api/assets", headers=auth_header, json={**details, "group": group.id}).status_code == 403
    manual = client.post("/api/assets", headers=auth_header, json=details)
    assert manual.status_code == 201
    assert Asset.get(manual.json["id"]).asset_group.organization == user.organization


def test_asset_tag_updates_filters_and_access(client, auth_header, isolated_commits):
    group = AssetGroup("Tagged hosts", "", User.find_by_name("admin").organization)
    private_org = Organization(name="Private tag organization")
    db.session.add_all([group, private_org])
    db.session.flush()
    private_group = AssetGroup("Private tags", "", private_org)
    db.session.add(private_group)
    db.session.commit()
    ids = []
    for name in ("Tag host A", "Tag host B"):
        response = client.post(
            "/api/assets",
            headers=auth_header,
            json={"name": name, "serial": "", "description": "", "group": group.id, "tags": [" Fleet ", "fleet", "network", ""]},
        )
        assert response.status_code == 201, response.json
        ids.append(response.json["id"])
    private_asset = Asset("Private tag host", "", "", group=private_group, tags=["secret-tag", "fleet"])
    db.session.add(private_asset)
    db.session.commit()
    catalog = client.get("/api/assets/tags", headers=auth_header).json["tags"]
    assert "fleet" in catalog and "network" in catalog and "secret-tag" not in catalog
    first = f"/api/assets/{ids[0]}"
    assert client.put(first, headers=auth_header, json={"name": "Renamed tag host"}).status_code == 201
    assert client.get(first, headers=auth_header).json["tags"] == ["fleet", "network"]
    assert client.put(first, headers=auth_header, json={"tags": ["network", " NETWORK ", "fleet"]}).status_code == 201
    for page in (1, 2):
        result = client.get(
            "/api/assets",
            headers=auth_header,
            query_string={"tag": " FLEET ", "group": group.id, "limit": 1, "page": page, "order": "name_asc"},
        ).json
        assert result["total_count"] == 2 and len(result["items"]) == 1
        assert result["items"][0]["id"] == ids[page - 1]
    assert client.get("/api/assets", headers=auth_header, query_string={"tag": "flee"}).json["items"] == []
    assert client.get("/api/assets", headers=auth_header, query_string={"tag": "fleet", "search": "no-such-host"}).json["items"] == []
    for invalid in ("fleet", [1], None):
        assert client.put(first, headers=auth_header, json={"tags": invalid}).status_code == 400
    assert client.put(f"/api/assets/{private_asset.id}", headers=auth_header, json={"tags": ["network"]}).status_code == 403
    edit_token = client.get(first, headers=auth_header).json["edit_token"]
    assert client.put(first, headers=auth_header, json={"tags": [], "edit_token": edit_token}).status_code == 201
    stale = {"tags": ["reassigned"], "edit_token": edit_token, "serial": "0001"}
    assert client.put(first, headers=auth_header, json=stale).status_code == 409
    assert client.get(first, headers=auth_header).json["tags"] == []
    assert client.delete(first, headers=auth_header).status_code == 200
    assert not db.session.scalar(db.select(AssetTag).filter_by(asset_id=ids[0]))

    User.find_by_name("admin").organization = None
    db.session.commit()
    assert client.get("/api/assets/tags", headers=auth_header).json["tags"] == []
    assert client.get("/api/assets?tag=fleet", headers=auth_header).json["items"] == []
    assert stage(client, auth_header).status_code == 403


def test_sbom_preparation_is_private_and_requires_complete_worker_batches(
    client, auth_header, auth_header_user_permissions, api_header, isolated_commits
):
    assert client.post("/api/assets/sbom-imports").status_code == 401
    assert client.post("/api/assets/sbom-imports", headers=auth_header_user_permissions).status_code == 403
    raw = FIXTURE.read_bytes()
    reserve = "/api/assets/sbom-imports"
    assert client.post(reserve, headers=auth_header, json={"filename": "empty", "size": 0}).status_code == 400
    assert client.post(reserve, headers=auth_header, json={"filename": "too-big", "size": 250 * 1024**2 + 1}).status_code == 413
    data = {"filename": "host.json", "size": PART_SIZE + len(raw)}
    reservation = client.post(reserve, headers=auth_header, json=data)
    assert reservation.status_code == 201
    url = f"/api/assets/sbom-uploads/{reservation.json['id']}"
    assert client.post(reserve, headers=auth_header, json=data).json == reservation.json
    assert client.put(url + "/parts/1", headers=auth_header, data=raw).status_code == 409
    first = b" " * PART_SIZE
    for _ in range(2):
        assert client.put(url + "/parts/0", headers=auth_header, data=first).status_code == 204
    assert client.put(url + "/parts/0", headers=auth_header, data=b"different").status_code == 409
    assert client.post(url + "/complete", headers=auth_header).status_code == 409
    assert client.put(url + "/parts/1", headers=auth_header, data=raw).status_code == 204
    response = client.post(url + "/complete", headers=auth_header)
    assert response.status_code == 202
    upload_id = response.json["id"]
    progress_url = f"/api/assets/sbom-uploads/{upload_id}"
    worker_url = f"/api/worker/sbom-uploads/{upload_id}"
    assert response.json["status"] == "QUEUED" and response.json["import_id"] is None
    other_user = User.find_by_name("user")
    other_user.roles = list(User.find_by_name("admin").roles)
    db.session.commit()
    assert client.get(progress_url, headers=auth_header_user_permissions).status_code == 404
    assert client.post(url + "/complete", headers=auth_header).json["id"] == upload_id
    assert client.delete(url + "/parts", headers=auth_header).status_code == 409
    assert client.post(worker_url + "/start", headers=auth_header).status_code == 401
    file, assigned = claim_upload(upload_id, api_header)
    assert client.post(worker_url + "/start", headers=api_header).status_code == 403
    assert client.post(worker_url + "/start", headers=assigned).status_code == 200
    source = b"".join(file.parts(queue_manager.queue_manager.redis))
    assert source == first + raw
    parsed = parse_sbom(source)
    begin = client.post(
        worker_url + "/begin", headers=assigned, json={"summary": parsed.summary.model_dump(), "sha256": sha256(source).hexdigest()}
    )
    preview_url = f"/api/assets/sbom-imports/{begin.json['import_id']}"
    assert client.get(preview_url, headers=auth_header).status_code == 409
    assert client.post(preview_url, headers=auth_header, json={"name": "Partial", "asset_group_id": "default"}).status_code == 409
    assert client.post(worker_url + "/complete", headers=assigned, json={}).status_code == 409
    batch = {"offset": 0, "items": [c.model_dump() for c in parsed.components]}
    body = json.dumps(batch).encode()
    split = len(body) // 2
    first = {**assigned, "Content-Range": f"bytes 0-{split - 1}/{len(body)}"}
    last = {**assigned, "Content-Range": f"bytes {split}-{len(body) - 1}/{len(body)}"}
    assert client.post(worker_url + "/components", headers=last, data=body[split:]).status_code == 409
    partial = client.post(worker_url + "/components", headers=first, data=body[:split])
    assert partial.status_code == 200 and partial.json["components_received"] == 0
    assert client.post(worker_url + "/complete", headers=assigned, json={}).status_code == 409
    assert client.post(worker_url + "/components", headers=last, data=body[split:]).status_code == 200
    assert client.post(worker_url + "/components", headers=assigned, json=batch).status_code == 200
    ready = client.post(worker_url + "/complete", headers=assigned, json={})
    assert ready.json["status"] == "READY"
    task = {"id": upload_id, "task": "sbom_import_task", "status": "FAILURE", "result": {"message": "Worker stopped"}}
    assert client.post("/api/tasks", headers=assigned, json=task).json["status"] == "SUCCESS"
    assert client.get(progress_url, headers=auth_header).json["status"] == "READY"
    assert client.get(preview_url, headers=auth_header).json["summary"]["component_count"] == 3
    assert client.get(preview_url, headers=auth_header).json["sha256"] == sha256(source).hexdigest()
    file.delete(queue_manager.queue_manager.redis)


def test_sbom_preparation_failure_discards_partial_preview_and_allows_retry(
    client, auth_header, api_header, isolated_commits, monkeypatch, redis_client
):
    from rq.job import Job

    queued = stage(client, auth_header)
    assert queued.status_code == 202
    upload_id = queued.json["id"]
    assert stage(client, auth_header).json["id"] == upload_id
    endpoint = f"/api/worker/sbom-uploads/{upload_id}"
    file, assigned = claim_upload(upload_id, api_header)
    assert client.post(endpoint + "/start", headers=assigned).status_code == 200
    raw = FIXTURE.read_bytes()
    parsed = parse_sbom(raw)
    started = client.post(
        endpoint + "/begin", headers=assigned, json={"summary": parsed.summary.model_dump(), "sha256": sha256(raw).hexdigest()}
    )
    import_id = started.json["import_id"]
    assert (
        client.post(endpoint + "/components", headers=assigned, json={"offset": 0, "items": [parsed.components[0].model_dump()]}).status_code
        == 200
    )
    task = {"id": upload_id, "task": "sbom_import_task", "status": "FAILURE", "result": {"message": "Worker stopped"}}
    assert client.post("/api/tasks", headers=api_header, json=task).status_code == 403
    assert client.post("/api/tasks", headers=assigned, json=task).json["status"] == "FAILURE"
    assert db.session.get(AssetSbomUpload, upload_id).status == "FAILED"
    assert not redis_client.exists(file.key)
    assert db.session.get(AssetSbomImport, import_id) is None
    assert client.post(endpoint + "/complete", headers=assigned, json={}).status_code == 404
    retry_id = stage(client, auth_header).json["id"]
    assert retry_id != upload_id
    retry = db.session.get(AssetSbomUpload, retry_id)
    redis_client.delete(Job.key_for(retry_id))
    retry.updated -= timedelta(minutes=2)
    db.session.commit()
    fresh_id = stage(client, auth_header).json["id"]
    assert fresh_id != retry_id
    assert not redis_client.exists(f"taranis:transfer:{retry.file_id}")
    retry_id = fresh_id
    retry = db.session.get(AssetSbomUpload, retry_id)
    retry.updated -= timedelta(days=2)
    db.session.commit()
    from core.service.task import TaskService

    TaskService.cleanup_history()
    assert db.session.get(AssetSbomUpload, retry_id).status == "FAILED"
    assert not redis_client.exists(f"taranis:transfer:{retry.file_id}")

    with monkeypatch.context() as patch:
        patch.setattr(queue_manager.queue_manager, "enqueue_task", lambda *args, **kwargs: False)
        assert stage(client, auth_header).status_code == 503
    blocked = client.post("/api/assets/sbom-imports", headers=auth_header, json={"filename": "other.json", "size": 42})
    assert blocked.status_code == 409
    assert client.delete(f"/api/assets/sbom-uploads/{blocked.json['unfinished_id']}/parts", headers=auth_header).status_code == 204
    assert not list(FileTransfer.active(redis_client))


def test_sbom_worker_rechecks_importer_permission(client, auth_header, api_header, isolated_commits):
    response = stage(client, auth_header)
    upload_id = response.json["id"]
    file, assigned = claim_upload(upload_id, api_header)
    owner = User.find_by_name("admin")
    owner.roles = []
    db.session.commit()
    assert client.post(f"/api/worker/sbom-uploads/{upload_id}/start", headers=assigned).status_code == 404
    upload = db.session.get(AssetSbomUpload, upload_id)
    assert upload.status == "FAILED" and upload.import_id is None
    assert not queue_manager.queue_manager.redis.exists(file.key)


def test_replacement_updates_report_links_and_preserves_manual_details(
    client, auth_header, api_header, auth_header_user_permissions, isolated_commits
):
    document = json.loads(FIXTURE.read_bytes())
    old_cpe = document["components"][0]["cpe"]
    report = ReportItem(
        "OpenSSL notice",
        ReportItemType.get_by_title("Vulnerability Report").id,
        completed=True,
        report_item_cpes=[ReportItemCpe("cpe:/a:openssl:openssl:3.0.2:")],
    )
    asset = Asset("Customer portal", "asset-123", "Maintained description", tags=["production"])
    asset.asset_observables.append(AssetObservable("domain", "example.invalid"))
    manual_cpe = "cpe:/a:manual:software:1"
    asset.asset_cpes.append(AssetCpe(manual_cpe))
    document["components"][0]["properties"].append({"name": "syft:cpe23", "value": manual_cpe})
    manual_report = ReportItem(
        "Restricted notice",
        report.report_item_type_id,
        completed=True,
        attributes=[
            ReportItemAttribute(value=manual_cpe, attribute_type=AttributeType.CPE),
            ReportItemAttribute(value="red", attribute_type=AttributeType.TLP),
        ],
    )
    reader = User.find_by_name("user")
    reader_role = Role("Asset reader", permissions=["ASSETS_ACCESS", "ANALYZE_ACCESS"])
    db.session.add(reader_role)
    reader.roles = [reader_role]
    reader.organization = User.find_by_name("admin").organization
    db.session.add_all([asset, report, manual_report])
    db.session.commit()
    base = f"/api/assets/{asset.id}"
    preview = upload(client, auth_header, api_header, document, target=asset.id).json
    body = {"import_id": preview["id"], "expected_sha256": None}
    endpoint = f"/api/assets/sbom-imports/{preview['id']}"
    assert client.post(endpoint, headers=auth_header, json={"name": "New asset", "asset_group_id": "default"}).status_code == 409
    assert client.put(base + "/sbom", headers=auth_header, json=body).status_code == 200
    assert {v.report_item_id for v in asset.vulnerabilities} == {report.id, manual_report.id}
    assert client.put(base, headers=auth_header, json={"tags": ["production"]}).status_code == 201
    assert client.get(base, headers=auth_header).json["vulnerabilities_count"] == 2
    assert client.get(base, headers=auth_header_user_permissions).json["vulnerabilities_count"] == 1

    document["components"] = document["components"][2:]
    document["components"].append({"type": "library", "name": "new-software", "version": "1"})
    new = upload(client, auth_header, api_header, document, target=asset.id).json
    comparison = new["comparison"]
    assert comparison["components_added"] == 1 and comparison["components_removed"] == 1
    assert comparison["expected_sha256"] == preview["sha256"]
    body["import_id"] = new["id"]
    assert client.put(base + "/sbom", headers=auth_header, json=body).status_code == 409
    assert client.get(base + "/sbom", headers=auth_header).json["id"] == preview["id"]
    body["expected_sha256"] = preview["sha256"]
    assert client.put(base + "/sbom", headers=auth_header, json=body).status_code == 200
    assert client.put(base + "/sbom", headers=auth_header, json=body).status_code == 200
    assert db.session.get(AssetSbomImport, preview["id"]) is None
    assert client.get(base + "/sbom", headers=auth_header).json["id"] == new["id"]
    assert client.get(base, headers=auth_header).json["tags"] == ["production"]
    assert (asset.name, asset.serial, asset.description) == ("Customer portal", "asset-123", "Maintained description")
    assert [o.value for o in asset.asset_observables] == ["example.invalid"]
    assert manual_cpe in {c.value for c in asset.asset_cpes}
    assert old_cpe not in {c.value for c in asset.asset_cpes}
    assert [v.report_item_id for v in asset.vulnerabilities] == [manual_report.id]
    restricted = client.get(base, headers=auth_header_user_permissions).json
    assert restricted["vulnerabilities"] == [] and restricted["vulnerability_reports"] == {}
    filtered = client.get("/api/assets?tag=production&vulnerable=true", headers=auth_header_user_permissions)
    assert filtered.json["items"] == []
    assert client.delete(f"/api/analyze/report-items/{manual_report.id}", headers=auth_header).status_code == 200
    assert not asset.vulnerabilities and asset.vulnerabilities_count == 0


def test_inventory_retains_independent_links_and_follows_completed_reports(
    client, auth_header, auth_header_user_permissions, api_header, isolated_commits
):
    asset = Asset("Web host", "", "")
    report_type = ReportItemType.get_by_title("Vulnerability Report")
    independent = ReportItem("Manually linked", report_type.id, completed=True)
    link = AssetVulnerability(asset.id, independent.id)
    link.solved = True
    asset.vulnerabilities.append(link)
    cpe = ReportItemAttribute(value="cpe:/a:openssl:openssl:3.0.2:::", attribute_type=AttributeType.CPE)
    report = ReportItem("OpenSSL notice", report_type.id, attributes=[cpe])
    other_group = AssetGroup("Private hosts", "", Organization("Other inventory"))
    other = Asset("Other host", "", "", group=other_group)
    other.asset_cpes.append(AssetCpe(cpe.value))
    db.session.add_all([asset, independent, report, other_group, other])
    db.session.commit()
    document = json.loads(FIXTURE.read_bytes())
    for item in document["components"][:2]:
        item["cpe"] = "cpe:/a:openssl:openssl:3.0.2:"
    preview = upload(client, auth_header, api_header, document, target=asset.id).json
    body = {"import_id": preview["id"], "expected_sha256": None}
    assert client.put(f"/api/assets/{asset.id}/sbom", headers=auth_header, json=body).status_code == 200
    assert asset.vulnerabilities == [link] and link.solved
    endpoint = f"/api/analyze/report-items/{report.id}"
    assert client.put(endpoint, headers=auth_header, json={"completed": True}).status_code == 200
    assert asset.vulnerabilities_count == 1
    assert not other.vulnerabilities
    foreign_link = AssetVulnerability(other.id, report.id, automatic=True)
    foreign_link.solved = True
    other.vulnerabilities.append(foreign_link)
    db.session.commit()
    automatic = next(v for v in asset.vulnerabilities if v.report_item_id == report.id)
    details = client.get(f"/api/assets/{asset.id}", headers=auth_header).json
    reviewed = next(key for key in details["vulnerabilities"] if details["vulnerability_reports"][key] == report.id)
    solve = f"/api/assets/{asset.id}/vulnerabilities/{reviewed}"
    assert client.put(solve, headers=auth_header, json={"solved": True}).status_code == 200
    replacement = upload(client, auth_header, api_header, {**json.loads(FIXTURE.read_bytes()), "version": 2}, target=asset.id).json
    body = {"import_id": replacement["id"], "expected_sha256": preview["sha256"]}
    assert client.put(f"/api/assets/{asset.id}/sbom", headers=auth_header, json=body).status_code == 200
    assert automatic in asset.vulnerabilities and automatic.solved
    assert cpe.value == "cpe:/a:openssl:openssl:3.0.2:::"
    editor = User.find_by_name("user")
    editor.organization = User.find_by_name("admin").organization
    role = Role("Report editor", permissions=["ANALYZE_ACCESS", "ANALYZE_UPDATE"])
    db.session.add(role)
    editor.roles = [role]
    db.session.commit()
    assert client.put(endpoint, headers=auth_header_user_permissions, json={"completed": False}).status_code == 200
    assert automatic in asset.vulnerabilities and automatic.solved
    assert (
        client.put(
            endpoint, headers=auth_header, json={"completed": True, "attributes": {cpe.id: "cpe:/a:openssl:openssl:3.0.3"}}
        ).status_code
        == 200
    )
    assert asset.vulnerabilities == [link] and link.solved and asset.vulnerabilities_count == 0
    assert other.vulnerabilities == [foreign_link] and foreign_link.solved


def test_component_trigger_review_collection_and_explainable_matches(client, auth_header, api_header, isolated_commits):
    source = create_osint_source(rank=0)
    original = build_news_item_payload(source.id, title="OpenSSL advisory", content="Python requests and OpenSSL are discussed.")
    assert client.post("/api/worker/news-items", headers=api_header, json=[original]).status_code == 200
    document = json.loads(FIXTURE.read_bytes())
    document["components"].extend(
        {"name": "requests", "type": "library", "version": version, "purl": f"pkg:pypi/requests@{version}"}
        for version in ("2.32.0", "2.32.1")
    )
    document["components"].append(document["components"][0] | {"bom-ref": "vendor-openssl", "purl": "pkg:generic/vendor/openssl@3.0.2"})
    preview = upload(client, auth_header, api_header, document).json
    assert any(s["phrase"] == "openssl" and s["enabled"] for c in preview["components"] for s in c["suggestions"])
    asset_id = client.post(
        f"/api/assets/sbom-imports/{preview['id']}",
        headers=auth_header,
        json={"name": "Intelligence portal", "asset_group_id": AssetGroup.get_default_group().id},
    ).json["id"]
    base = f"/api/assets/{asset_id}"
    triggers = client.get(base + "/triggers", headers=auth_header).json["items"]
    assert not next(t for t in triggers if t["phrase"] == "ruby-lang")["enabled"]
    requests = next(t for t in triggers if t["phrase"] == "requests")
    assert requests["enabled"] and requests["context"] == ["Python"] and not requests["has_cpe"]
    openssl = [t for t in triggers if t["phrase"] == "openssl"]
    assert len(openssl) == 3
    assert all(t["enabled"] for t in openssl)
    assert set(openssl[0]["sources"]) == {"sbom", "cpe"}
    url = f"/api/assess/stories?asset_id={asset_id}"
    assert client.get(url, headers=auth_header).json["items"] == []

    selected = [requests["id"], *[t["id"] for t in openssl]]
    scan = client.get(base + "/match-runs", headers=auth_header).json["run"]
    assert scan["status"] == "QUEUED" and scan["days"] == 30
    batch_url = f"/api/worker/asset-match-runs/{scan['id']}/batch"
    assert client.post(batch_url, headers=api_header, json={}).json["status"] == "COMPLETED"
    assert client.post(batch_url, headers=api_header, json={}).json["status"] == "COMPLETED"

    stories = client.get(url, headers=auth_header).json
    assert stories["counts"]["total_count"] == 1
    evidence_url = f"/api/assess/stories/{stories['items'][0]['id']}/asset-matches"
    matches = client.get(evidence_url, headers=auth_header).json["items"]
    assert {m["article_id"] for m in matches} == {original["id"]}
    assert len({m["purl"] for m in matches}) == 5
    assert next(m for m in matches if m["component"] == "requests")["reasons"][0]["context"] == ["Python"]
    assert any(r["field"] == "title" and r["matched_text"] == "OpenSSL" for m in matches for r in m["reasons"])

    unrelated = build_news_item_payload(source.id, title="Feature requests", content='<p>OpenSSLish requests</p><a title="Python">Plans</a>')
    assert client.post("/api/worker/news-items", headers=api_header, json=[unrelated]).status_code == 200
    assert client.get(url, headers=auth_header).json["counts"]["total_count"] == 1
    arriving = build_news_item_payload(source.id, title="Python update", content="<b>Requests</b> advisory")
    assert client.post("/api/worker/news-items", headers=api_header, json=[arriving]).status_code == 200
    assert client.get(url, headers=auth_header).json["counts"]["total_count"] == 2
    arriving["content"] = "Unrelated correction"
    assert client.post("/api/worker/news-items", headers=api_header, json=[arriving]).status_code == 200
    assert client.get(url, headers=auth_header).json["counts"]["total_count"] == 1

    assert client.post(base + "/triggers/selection", headers=auth_header, json={"enabled": False, "trigger_ids": selected}).status_code == 200
    assert not client.get(url, headers=auth_header).json["items"]
    assert client.get(evidence_url, headers=auth_header).status_code == 404


def test_asset_rule_sharing_and_replacement(client, auth_header, api_header, isolated_commits, monkeypatch):
    document = json.loads(FIXTURE.read_bytes())
    assets = []
    for name in ("Site A", "Site B"):
        document["metadata"]["component"]["name"] = name
        preview = upload(client, auth_header, api_header, document).json
        created = client.post(
            f"/api/assets/sbom-imports/{preview['id']}",
            headers=auth_header,
            json={"name": name, "asset_group_id": "default", "enable_software_matching": name == "Site A", "tags": [name]},
        )
        assets.append(created.json["id"])
    a, b = (f"/api/assets/{asset_id}" for asset_id in assets)
    trigger = client.get(a + "/triggers?search=internal", headers=auth_header).json["items"][0]
    changes = {"phrase": "Updated module", "context": ["Advisory"], "enabled": False}
    assert client.put(b + "/triggers/" + trigger["id"], headers=auth_header, json=changes).status_code == 404
    assert client.put(a + "/triggers/" + trigger["id"], headers=auth_header, json=changes).status_code == 200
    alias = {"component_id": trigger["component_id"], "phrase": "Extra module", "enabled": True}
    assert client.post(a + "/triggers", headers=auth_header, json=alias).status_code == 201
    other = client.get(b + "/triggers?search=module", headers=auth_header).json["items"]
    assert len(other) == 2 and not any(t["enabled"] for t in other)
    assert client.get(b + "/match-runs", headers=auth_header).json["run"] is None
    create_story(news_items=[build_news_item_payload(title="Extra module announcement")])
    query = "/api/assess/stories?asset_tag="
    assert len(client.get(query + "site a", headers=auth_header).json["items"]) == 1
    assert not client.get(query + "site b", headers=auth_header).json["items"]
    choices = client.get("/api/assess/asset-filter-lists", headers=auth_header).json
    assert {"site a", "site b"}.issubset(choices["tags"])
    assert set(assets).issubset({asset["id"] for asset in choices["assets"]})

    document["components"][3]["version"] = "2.0"
    replacement = upload(client, auth_header, api_header, document, target=assets[0]).json
    body = {"import_id": replacement["id"], "expected_sha256": replacement["comparison"]["expected_sha256"]}
    monkeypatch.setattr(queue_manager.queue_manager, "enqueue_task", lambda *args, **kwargs: False)
    assert client.put(a + "/sbom", headers=auth_header, json=body).status_code == 200
    assert client.get(a + "/match-runs", headers=auth_header).json["run"]["status"] == "FAILED"
    rules = client.get(a + "/triggers?search=module", headers=auth_header).json["items"]
    assert [(r["phrase"], r["enabled"], r["versions"]) for r in rules] == [
        ("Extra module", True, ["2.0"]),
        ("Updated module", False, ["2.0"]),
    ]
    assert rules[1]["context"] == ["Advisory"] and "analyst" in rules[1]["sources"]
    assert not client.get(query + "site a", headers=auth_header).json["items"]


def test_historical_matching_batches_and_current_visibility(client, auth_header, auth_header_user_permissions, api_header, isolated_commits):
    preview = upload(client, auth_header, api_header).json
    asset_id = client.post(
        f"/api/assets/sbom-imports/{preview['id']}",
        headers=auth_header,
        json={"name": "Scoped intelligence", "asset_group_id": AssetGroup.get_default_group().id},
    ).json["id"]
    base = f"/api/assets/{asset_id}"
    triggers = client.get(base + "/triggers?search=openssl", headers=auth_header).json["items"]
    assert (
        client.post(
            base + "/triggers/selection", headers=auth_header, json={"trigger_ids": [t["id"] for t in triggers], "enabled": False}
        ).status_code
        == 200
    )
    trigger = triggers[0]
    assert (
        client.put(base + f"/triggers/{trigger['id']}", headers=auth_header, json={"phrase": "OpenSSL", "enabled": True}).status_code == 200
    )
    source = create_osint_source(rank=0)
    story = create_story(news_items=[build_news_item_payload(source.id, title=f"OpenSSL notice {i}") for i in range(201)])
    role = Role.filter_by_name("User")
    role.tlp_level = TLPLevel.CLEAR
    role.permissions.extend(p for p in Permission.get_bulk(["ASSETS_ACCESS", "ASSETS_CREATE"]) if p not in role.permissions)
    acl = grant_acl(role, ItemType.OSINT_SOURCE, source.id, read_only=True)
    scan = client.post(base + "/match-runs", headers=auth_header_user_permissions, json={"days": 30})
    assert scan.status_code == 202, scan.json
    batch_url = f"/api/worker/asset-match-runs/{scan.json['id']}/batch"
    first = client.post(batch_url, headers=api_header, json={}).json
    assert first["status"] == "RUNNING" and first["processed"] == 200
    final = client.post(batch_url, headers=api_header, json={}).json
    assert final["status"] == "COMPLETED" and final["processed"] == 201
    assert client.get(base + "/match-runs", headers=auth_header).json["run"]["id"] != scan.json["id"]
    evidence_url = f"/api/assess/stories/{story.id}/asset-matches"
    assert len(client.get(evidence_url, headers=auth_header_user_permissions).json["items"]) == 201
    assess_url = "/api/assess/stories?asset_match=true"
    assert client.get(assess_url, headers=auth_header_user_permissions).json["counts"]["total_count"] == 1
    acl.item_id = "unavailable"
    db.session.commit()
    assert client.get(evidence_url, headers=auth_header_user_permissions).status_code == 404
    assert client.get(assess_url, headers=auth_header_user_permissions).json["items"] == []
    acl.item_id = source.id
    story.upsert_attribute(NewsItemAttribute(key="TLP", value="red"))
    db.session.commit()
    assert client.get(evidence_url, headers=auth_header_user_permissions).status_code == 404
    assert client.get(assess_url, headers=auth_header_user_permissions).json["items"] == []
    story.upsert_attribute(NewsItemAttribute(key="TLP", value="clear"))
    story.news_items[0].upsert_attribute(NewsItemAttribute(key="TLP", value="red"))
    db.session.commit()
    assert client.get(evidence_url, headers=auth_header_user_permissions).status_code == 404
    # A scan must recheck permissions when the worker runs, not only when it was queued.
    scan = client.post(base + "/match-runs", headers=auth_header_user_permissions, json={"days": 0})
    role.permissions = [p for p in role.permissions if p.code != "ASSESS_ACCESS"]
    db.session.commit()
    batch_url = f"/api/worker/asset-match-runs/{scan.json['id']}/batch"
    assert client.post(batch_url, headers=api_header, json={}).json["status"] == "FAILED"
    assert db.session.get(AssetMatchRun, scan.json["id"]).processed == 0
    assert (
        client.get("/api/assess/stories", query_string={"asset_id": base.rsplit("/", 1)[1]}, headers=auth_header_user_permissions).status_code
        == 403
    )
    if Permission.get("ASSESS_ACCESS") not in role.permissions:
        role.permissions.append(Permission.get("ASSESS_ACCESS"))
    role.permissions = [permission for permission in role.permissions if permission.code != "ASSETS_ACCESS"]
    db.session.commit()
    assert client.get(assess_url, headers=auth_header_user_permissions).status_code == 403
    assert client.get("/api/assess/stories?asset_match=false", headers=auth_header_user_permissions).status_code == 200
