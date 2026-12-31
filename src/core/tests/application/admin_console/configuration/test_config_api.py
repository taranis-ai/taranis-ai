import base64
import copy
import json
import os
import uuid
from io import BytesIO
from unittest.mock import Mock, call

import pytest
from PIL import Image
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.datastructures import FileStorage

from core.config import Config
from tests.application.support.api_test_base import BaseTest
from tests.application.support.builders import (
    build_import_user_payload,
    build_news_item_payload,
    create_story,
    delete_user_by_username,
)


_INVALID_IMAGE_BYTES = b"not-an-image"
_INVALID_IMAGE_BASE64 = base64.b64encode(_INVALID_IMAGE_BYTES).decode("utf-8")


def _make_icon_bytes(size: tuple[int, int], image_format: str, mode: str = "RGBA", color=(80, 140, 220, 255)) -> bytes:
    image = Image.new(mode, size, color)
    if image_format == "JPEG" and image.mode != "RGB":
        image = image.convert("RGB")
    with BytesIO() as output:
        image.save(output, format=image_format)
        return output.getvalue()


def _make_icon_base64(size: tuple[int, int], image_format: str, mode: str = "RGBA", color=(80, 140, 220, 255)) -> str:
    return base64.b64encode(_make_icon_bytes(size, image_format, mode, color)).decode("utf-8")


_VALID_JPEG_ICON_BASE64 = _make_icon_base64((24, 12), "JPEG", mode="RGB", color=(80, 140, 220))
_VALID_WIDE_PNG_ICON_BASE64 = _make_icon_base64((Config.OSINT_SOURCE_ICON_PIXELS, Config.OSINT_SOURCE_ICON_PIXELS // 2), "PNG")
_VALID_GIF_ICON_BYTES = _make_icon_bytes((8, 8), "GIF", mode="P", color=1)


@pytest.mark.parametrize("namespace", ["config", "admin"])
@pytest.mark.parametrize(
    ("resource", "unique_field", "extra_fields"),
    [("roles", "name", {}), ("users", "username", {"name": "Duplicate user", "organization": None, "roles": []})],
)
def test_admin_duplicate_values_allow_retry(client, auth_header, namespace, resource, unique_field, extra_fields):
    url = f"/api/{namespace}/{resource}"
    original_value = f"duplicate-{uuid.uuid4().hex}"
    editable_value = f"editable-{uuid.uuid4().hex}"
    created_ids = []
    try:
        for value in (original_value, editable_value):
            response = client.post(url, json={**extra_fields, unique_field: value}, headers=auth_header)
            assert response.status_code == 201
            created_ids.append(response.json["id"])

        duplicate = {**extra_fields, unique_field: original_value}
        response = client.post(url, json=duplicate, headers=auth_header)
        assert response.status_code == 400
        assert response.json == {"error": "A record with these values already exists."}

        edit_url = f"{url}/{created_ids[1]}"
        response = client.put(edit_url, json=duplicate, headers=auth_header)
        assert response.status_code == 400
        assert response.json == {"error": "A record with these values already exists."}
        assert client.get(edit_url, headers=auth_header).json[unique_field] == editable_value

        retry_value = f"retry-{uuid.uuid4().hex}"
        response = client.put(edit_url, json={**extra_fields, unique_field: retry_value}, headers=auth_header)
        assert response.status_code in {200, 201}
        assert client.get(edit_url, headers=auth_header).json[unique_field] == retry_value
    finally:
        for object_id in reversed(created_ids):
            client.delete(f"{url}/{object_id}", headers=auth_header)


class TestSourcesConfigApi(BaseTest):
    base_uri = "/api/config"

    @pytest.mark.parametrize("collector_type", ["MANUAL_COLLECTOR", "SIMPLE_WEB_COLLECTOR"])
    @pytest.mark.parametrize("enabled", [True, False])
    def test_curated_lists_reject_conflicting_collector_types(self, client, auth_header, app, collector_type, enabled):
        from core.managers.db_manager import db
        from core.model.osint_source import OSINTSource, OSINTSourceGroup

        with app.app_context():
            catalog = OSINTSource.get_curated_catalog()
            curated_list = catalog.lists[0]
            source_name = curated_list.sources[0]

        response = self.assert_post_ok(
            client,
            uri="osint-sources",
            json_data={
                "name": source_name,
                "type": collector_type,
                "enabled": enabled,
                "parameters": {"WEB_URL": "https://example.com"} if collector_type == "SIMPLE_WEB_COLLECTOR" else {},
            },
            auth_header=auth_header,
        )
        source_id = response.json["id"]
        try:
            with app.app_context():
                sources_before = [source.to_dict() for source in db.session.execute(db.select(OSINTSource)).scalars()]
                groups_before = [group.to_dict() for group in db.session.execute(db.select(OSINTSourceGroup)).scalars()]

            response = client.post(
                self.concat_url("curated-osint-source-lists"),
                json={"list_names": [curated_list.name]},
                headers=auth_header,
            )
            assert response.status_code == 409
            assert response.json["error"] == (
                f'Cannot load curated lists: source "{source_name}" already exists with a different collector type. '
                "Rename the existing source and try again. No sources or groups were changed."
            )
            with app.app_context():
                assert [source.to_dict() for source in db.session.execute(db.select(OSINTSource)).scalars()] == sources_before
                assert [group.to_dict() for group in db.session.execute(db.select(OSINTSourceGroup)).scalars()] == groups_before
        finally:
            client.delete(self.concat_url(f"osint-sources/{source_id}"), headers=auth_header)

    @staticmethod
    def _assert_normalized_icon(icon_base64: str) -> None:
        icon_bytes = base64.b64decode(icon_base64)
        with Image.open(BytesIO(icon_bytes)) as image:
            assert image.format == "PNG"
            assert image.size == (Config.OSINT_SOURCE_ICON_PIXELS, Config.OSINT_SOURCE_ICON_PIXELS)

    def test_import_osint_sources(self, client, auth_header, cleanup_sources):
        dir_path = os.path.dirname(os.path.realpath(__file__))
        file_path = os.path.join(dir_path, "osint_sources_test_data_v1.json")
        with open(file_path, "rb") as f:
            file_storage = FileStorage(stream=f, filename="osint_sources_test_data_v1.json", content_type="application/json")
            data = {"file": file_storage}
            response = self.assert_post_data_ok(client, uri="import-osint-sources", data=data, auth_header=auth_header)
            assert response.json["count"] == 6
            assert response.json["message"] == "Successfully imported sources"

    def test_import_osint_sources_v3_defaults_rank_to_zero(self, client, auth_header):
        payload = {
            "version": 3,
            "sources": [
                {
                    "name": "V3 Import Source",
                    "description": "",
                    "type": "rss_collector",
                    "parameters": [{"FEED_URL": "https://example.com/v3.xml"}],
                }
            ],
        }

        response = self.assert_post_ok(client, uri="import-osint-sources", json_data=payload, auth_header=auth_header)
        source_id = response.json["sources"][0]

        try:
            source_response = self.assert_get_ok(client, uri=f"osint-sources/{source_id}", auth_header=auth_header)
            assert source_response.json["rank"] == 0
        finally:
            client.delete(self.concat_url(f"osint-sources/{source_id}"), headers=auth_header)

    def test_import_osint_sources_v4_keeps_rank(self, client, auth_header):
        payload = {
            "version": 4,
            "sources": [
                {
                    "name": "V4 Import Source",
                    "description": "",
                    "rank": 5,
                    "type": "rss_collector",
                    "parameters": {"FEED_URL": "https://example.com/v4.xml"},
                }
            ],
        }

        response = self.assert_post_ok(client, uri="import-osint-sources", json_data=payload, auth_header=auth_header)
        source_id = response.json["sources"][0]

        try:
            source_response = self.assert_get_ok(client, uri=f"osint-sources/{source_id}", auth_header=auth_header)
            assert source_response.json["rank"] == 5
        finally:
            client.delete(self.concat_url(f"osint-sources/{source_id}"), headers=auth_header)

    @staticmethod
    def _stored_use_feed_content(app, source_ids: list[str]) -> dict[str, bool | None]:
        from core.managers.db_manager import db
        from core.model.osint_source import OSINTSource

        with app.app_context():
            sources = [db.session.get(OSINTSource, source_id) for source_id in source_ids]
            return {source.name: source.parameters.get("USE_FEED_CONTENT") for source in sources}

    def test_import_osint_sources_v4_keeps_use_feed_content(self, client, auth_header, app):
        cases = [
            ({"USE_FEED_CONTENT": True}, True),
            ({"USE_FEED_CONTENT": False, "CONTENT_LOCATION": "content"}, False),
            ({"USE_FEED_CONTENT": "true"}, True),
            ({"USE_FEED_CONTENT": "false", "CONTENT_LOCATION": "content"}, False),
            ({"CONTENT_LOCATION": "content"}, True),
            ({"CONTENT_LOCATION": " "}, False),
            ({}, None),
        ]
        payload = {
            "version": 4,
            "sources": [
                {
                    "name": f"V4 Feed Content {idx}",
                    "description": "",
                    "type": "rss_collector",
                    "parameters": {"FEED_URL": f"https://example.com/v4-{idx}.xml", **parameters},
                }
                for idx, (parameters, _) in enumerate(cases)
            ],
        }
        expected = {f"V4 Feed Content {idx}": value for idx, (_, value) in enumerate(cases)}

        source_ids = self.assert_post_ok(client, uri="import-osint-sources", json_data=payload, auth_header=auth_header).json["sources"]
        reimported_ids: list[str] = []
        try:
            assert self._stored_use_feed_content(app, source_ids) == expected

            exported = client.get(self.concat_url("export-osint-sources"), query_string={"ids": source_ids}, headers=auth_header).json
            for source_id in source_ids:
                client.delete(self.concat_url(f"osint-sources/{source_id}"), headers=auth_header)
            source_ids = []
            reimported_ids = self.assert_post_ok(client, uri="import-osint-sources", json_data=exported, auth_header=auth_header).json[
                "sources"
            ]
            assert self._stored_use_feed_content(app, reimported_ids) == expected
        finally:
            for source_id in source_ids + reimported_ids:
                client.delete(self.concat_url(f"osint-sources/{source_id}"), headers=auth_header)

    def test_import_osint_sources_v3_keeps_use_feed_content(self, client, auth_header, app):
        cases = [
            ([{"USE_FEED_CONTENT": "true"}], True),
            ([{"USE_FEED_CONTENT": "false"}, {"CONTENT_LOCATION": "content"}], False),
            ([{"CONTENT_LOCATION": "content"}], True),
            ([{"CONTENT_LOCATION": ""}], False),
            ([], None),
        ]
        payload = {
            "version": 3,
            "sources": [
                {
                    "name": f"V3 Feed Content {idx}",
                    "description": "",
                    "type": "rss_collector",
                    "parameters": [{"FEED_URL": f"https://example.com/v3-{idx}.xml"}, *parameters],
                }
                for idx, (parameters, _) in enumerate(cases)
            ],
        }

        source_ids = self.assert_post_ok(client, uri="import-osint-sources", json_data=payload, auth_header=auth_header).json["sources"]
        try:
            assert self._stored_use_feed_content(app, source_ids) == {f"V3 Feed Content {idx}": value for idx, (_, value) in enumerate(cases)}
        finally:
            for source_id in source_ids:
                client.delete(self.concat_url(f"osint-sources/{source_id}"), headers=auth_header)

    def test_export_osint_sources(self, client, auth_header, cleanup_sources):
        response = self.assert_get_ok(client, uri="export-osint-sources", auth_header=auth_header)
        dir_path = os.path.dirname(os.path.realpath(__file__))
        file_path = os.path.join(dir_path, "osint_sources_test_data_v4.json")
        with open(file_path, "rb") as f:
            test_data = json.load(f)
            test_result = response.json
            assert test_result["version"] == 4
            for source in test_data["data"]:
                assert source in test_result["sources"]

    def test_create_source(self, client, auth_header, cleanup_sources):
        response = self.assert_post_ok(client, uri="osint-sources", json_data=cleanup_sources, auth_header=auth_header)
        assert response.json["message"] == "OSINT source created successfully"
        assert response.json["id"] == cleanup_sources["id"]

        source_response = self.assert_get_ok(client, uri=f"osint-sources/{cleanup_sources['id']}", auth_header=auth_header)
        assert source_response.json["rank"] == 0

    def test_create_and_modify_source_normalizes_icon(self, client, auth_header, cleanup_sources):
        source_payload = copy.deepcopy(cleanup_sources)
        source_id = uuid.uuid4().hex
        source_payload["id"] = source_id
        source_payload["name"] = f"Test Source {source_id}"
        source_payload["icon"] = _VALID_JPEG_ICON_BASE64

        create_response = client.post(self.concat_url("osint-sources"), json=source_payload, headers=auth_header)
        assert create_response.status_code == 201

        try:
            source_response = self.assert_get_ok(client, uri=f"osint-sources/{source_id}", auth_header=auth_header)
            self._assert_normalized_icon(source_response.json["icon"])

            update_response = self.assert_put_ok(
                client,
                uri=f"osint-sources/{source_id}",
                json_data={"icon": _VALID_WIDE_PNG_ICON_BASE64},
                auth_header=auth_header,
            )
            assert uuid.UUID(update_response.json["id"]).hex == source_id

            updated_source_response = self.assert_get_ok(client, uri=f"osint-sources/{source_id}", auth_header=auth_header)
            self._assert_normalized_icon(updated_source_response.json["icon"])
        finally:
            client.delete(self.concat_url(f"osint-sources/{source_id}"), headers=auth_header)

    def test_create_source_rejects_invalid_icon(self, client, auth_header, cleanup_sources):
        source_payload = copy.deepcopy(cleanup_sources)
        source_payload["id"] = uuid.uuid4().hex
        source_payload["icon"] = _INVALID_IMAGE_BASE64

        response = client.post(self.concat_url("osint-sources"), json=source_payload, headers=auth_header)

        assert response.status_code == 400
        assert response.json["error"] == "Icon payload is not a valid image file."

    def test_create_source_rejects_invalid_rank(self, client, auth_header, cleanup_sources):
        source_payload = copy.deepcopy(cleanup_sources)
        source_payload["id"] = uuid.uuid4().hex
        source_payload["rank"] = 6

        response = client.post(self.concat_url("osint-sources"), json=source_payload, headers=auth_header)

        assert response.status_code == 400
        assert "Validation failed for model 'OSINTSource':" in response.json["error"]
        assert "Field 'rank': Input should be less than or equal to 5" in response.json["error"]

    def test_modify_source(self, client, auth_header, cleanup_sources, monkeypatch):
        from core.managers.realtime_publisher import realtime_publisher
        from core.model.task import Task

        source_id = cleanup_sources["id"]
        preview_id = f"source_preview_{source_id}"
        queue = client.application.extensions["rq"].get_queue("collectors")
        queue.enqueue(
            "worker.collectors.collector_tasks.collector_preview",
            source_id,
            job_id=preview_id,
            meta={"user_id": "preview-owner"},
        )
        Task.add_or_update({"id": preview_id, "user_id": "preview-owner", "status": "PREVIEW", "result": {"message": "Ready"}})
        publication = Mock(return_value=True)
        monkeypatch.setattr(realtime_publisher, "publish", publication)
        source_data = {
            "description": "Sourcy McSourceFace",
            "rank": 5,
            "parameters": {"FEED_URL": "https://example.com/updated.xml"},
        }
        response = self.assert_put_ok(client, uri=f"osint-sources/{source_id}", json_data=source_data, auth_header=auth_header)
        assert response.json["id"] == f"{source_id}"

        source_response = self.assert_get_ok(client, uri=f"osint-sources/{source_id}", auth_header=auth_header)
        assert source_response.json["description"] == "Sourcy McSourceFace"
        assert source_response.json["rank"] == 5
        assert source_response.json["parameters"]["FEED_URL"] == "https://example.com/updated.xml"
        assert queue.fetch_job(preview_id) is None
        assert Task.get_by_job_id(preview_id) is None
        assert call(["user:#preview-owner"], "task.changed", "invalidated") in publication.call_args_list

    def test_modify_source_can_store_rank_zero(self, client, auth_header, cleanup_sources):
        source_id = cleanup_sources["id"]
        response = self.assert_put_ok(client, uri=f"osint-sources/{source_id}", json_data={"rank": 0}, auth_header=auth_header)
        assert response.json["id"] == f"{source_id}"

        source_response = self.assert_get_ok(client, uri=f"osint-sources/{source_id}", auth_header=auth_header)
        assert source_response.json["rank"] == 0

    def test_patch_source_rejects_unsupported_state(self, client, auth_header, cleanup_sources):
        source_id = cleanup_sources["id"]
        source_response = self.assert_get_ok(client, uri=f"osint-sources/{source_id}", auth_header=auth_header)

        response = client.patch(
            self.concat_url(f"osint-sources/{source_id}"),
            json={"state": "paused", "description": "must not be applied"},
            headers=auth_header,
        )

        assert response.status_code == 400
        assert response.json == {"error": "Invalid state"}
        unchanged = self.assert_get_ok(client, uri=f"osint-sources/{source_id}", auth_header=auth_header)
        assert unchanged.json["description"] == source_response.json["description"]

    def test_enabling_incomplete_source_returns_validation_error(self, client, auth_header):
        source_id = str(uuid.uuid7())
        payload = {
            "id": source_id,
            "name": "Incomplete disabled source",
            "description": "",
            "type": "rss_collector",
            "enabled": False,
            "parameters": {"USER_AGENT": "test"},
        }
        self.assert_post_ok(client, uri="osint-sources", json_data=payload, auth_header=auth_header)

        try:
            response = client.patch(
                self.concat_url(f"osint-sources/{source_id}"),
                json={"state": "enabled"},
                headers=auth_header,
            )

            assert response.status_code == 400
            assert response.json == {"error": "Invalid OSINT Source payload"}
        finally:
            client.delete(self.concat_url(f"osint-sources/{source_id}"), headers=auth_header)

    def test_modify_source_rejects_invalid_icon(self, client, auth_header, cleanup_sources):
        source_payload = copy.deepcopy(cleanup_sources)
        source_id = uuid.uuid4().hex
        source_payload["id"] = source_id
        source_payload["name"] = f"Test Source {source_id}"

        create_response = client.post(self.concat_url("osint-sources"), json=source_payload, headers=auth_header)
        assert create_response.status_code == 201

        try:
            response = client.put(
                self.concat_url(f"osint-sources/{source_id}"),
                json={"icon": _INVALID_IMAGE_BASE64},
                headers=auth_header,
            )

            assert response.status_code == 400
            assert response.json["error"] == "Icon payload is not a valid image file."
        finally:
            client.delete(self.concat_url(f"osint-sources/{source_id}"), headers=auth_header)

    def test_get_sources(self, client, auth_header, cleanup_sources):
        source_id = cleanup_sources["id"]
        response = self.assert_get_ok(client, uri=f"osint-sources?search={cleanup_sources['name']}", auth_header=auth_header)
        assert response.json["total_count"] == 1
        assert response.json["items"][0]["name"] == cleanup_sources["name"]
        assert response.json["items"][0]["description"] == "Sourcy McSourceFace"
        assert response.json["items"][0]["id"] == source_id
        assert response.json["items"][0]["rank"] == 0

    def test_get_sources_excludes_manual_collectors_by_default(self, client, auth_header, app):
        from core.model.osint_source import OSINTSource

        unique_suffix = uuid.uuid4().hex
        rss_source_id = str(uuid.uuid7())
        manual_source_id = str(uuid.uuid7())

        rss_source = {
            "id": rss_source_id,
            "name": f"Visible RSS Source {unique_suffix}",
            "description": "Collector that should remain visible",
            "parameters": {"FEED_URL": "https://example.invalid/feed.xml"},
            "type": "rss_collector",
        }
        manual_source = {
            "id": manual_source_id,
            "name": f"Visible Manual Source {unique_suffix}",
            "description": "Collector that should be hidden by default",
            "parameters": {},
            "type": "manual_collector",
        }

        with app.app_context():
            OSINTSource.add(rss_source)
            OSINTSource.add(manual_source)

        try:
            response = self.assert_get_ok(client, uri=f"osint-sources?search={unique_suffix}&fetch_all=true", auth_header=auth_header)
            payload = response.get_json()

            assert payload["total_count"] == 1
            assert [item["id"] for item in payload["items"]] == [rss_source_id]
        finally:
            with app.app_context():
                if OSINTSource.get(rss_source_id):
                    OSINTSource.delete(rss_source_id)
                if OSINTSource.get(manual_source_id):
                    OSINTSource.delete(manual_source_id)

    def test_get_sources_can_include_manual_collectors(self, client, auth_header, app):
        from core.model.osint_source import OSINTSource

        unique_suffix = uuid.uuid4().hex
        rss_source_id = str(uuid.uuid7())
        manual_source_id = str(uuid.uuid7())

        rss_source = {
            "id": rss_source_id,
            "name": f"Visible RSS Source {unique_suffix}",
            "description": "Collector that should remain visible",
            "parameters": {"FEED_URL": "https://example.invalid/feed.xml"},
            "type": "rss_collector",
        }
        manual_source = {
            "id": manual_source_id,
            "name": f"Visible Manual Source {unique_suffix}",
            "description": "Collector that should be shown when requested",
            "parameters": {},
            "type": "manual_collector",
        }

        with app.app_context():
            OSINTSource.add(rss_source)
            OSINTSource.add(manual_source)

        try:
            response = self.assert_get_ok(
                client,
                uri=f"osint-sources?search={unique_suffix}&fetch_all=true&filter_manual=false",
                auth_header=auth_header,
            )
            payload = response.get_json()

            assert payload["total_count"] == 2
            assert {item["id"] for item in payload["items"]} == {rss_source_id, manual_source_id}
        finally:
            with app.app_context():
                if OSINTSource.get(rss_source_id):
                    OSINTSource.delete(rss_source_id)
                if OSINTSource.get(manual_source_id):
                    OSINTSource.delete(manual_source_id)

    def test_get_sources_orders_by_status(self, client, auth_header, app):
        from core.model.osint_source import OSINTSource
        from core.model.task import Task

        unique_suffix = uuid.uuid4().hex
        source_ids = [str(uuid.uuid7()) for _ in range(4)]
        statuses = ["SUCCESS", "FAILURE", "SUCCESS", "FAILURE"]

        sources = [
            {
                "id": source_id,
                "name": f"Status Ordered Source {source_id} {unique_suffix}",
                "description": f"{status} source",
                "parameters": {"FEED_URL": f"https://example.invalid/{source_id}.xml"},
                "type": "rss_collector",
            }
            for source_id, status in zip(source_ids, statuses, strict=True)
        ]
        tasks = [
            {"id": f"collect_rss_collector_{source_id}", "task": "collector_task", "worker_id": source_id, "status": status}
            for source_id, status in zip(source_ids, statuses, strict=True)
        ]

        with app.app_context():
            for source in sources:
                OSINTSource.add(source)
            for task in tasks:
                Task.add(task)

        try:
            for order, expected_statuses in (("status_asc", ["FAILURE", "SUCCESS"]), ("status_desc", ["SUCCESS", "FAILURE"])):
                for page, expected_status in enumerate(expected_statuses, start=1):
                    response = self.assert_get_ok(
                        client,
                        uri=f"osint-sources?search={unique_suffix}&order={order}&page={page}&limit=2",
                        auth_header=auth_header,
                    )
                    payload = response.get_json()
                    assert payload["total_count"] == 4
                    assert [item["status"]["status"] for item in payload["items"]] == [expected_status] * 2
        finally:
            with app.app_context():
                for task in tasks:
                    if Task.get(task["id"]):
                        Task.delete(task["id"])
                for source in sources:
                    if OSINTSource.get(source["id"]):
                        OSINTSource.delete(source["id"])

    def test_get_source_uses_latest_cron_collector_status(self, client, auth_header, app):
        from core.model.osint_source import OSINTSource
        from core.model.task import Task

        source_id = str(uuid.uuid7())
        source = {
            "id": source_id,
            "name": f"Cron Status Source {source_id}",
            "description": "Cron status source",
            "parameters": {"FEED_URL": "https://example.invalid/cron-status.xml"},
            "type": "rss_collector",
        }
        cron_task_id = f"cron_osint_source_{source_id}_1777459628"
        task = {
            "id": cron_task_id,
            "task": "collector_task",
            "worker_id": source_id,
            "worker_type": "rss_collector",
            "result": {
                "message": "No changes: feed was not modified",
                "reason": "collector_not_modified",
                "retryable": False,
                "data": {"source_id": source_id},
            },
            "status": "NOT_MODIFIED",
        }

        with app.app_context():
            OSINTSource.add(source)
            Task.add(task)

        try:
            response = self.assert_get_ok(client, uri=f"osint-sources/{source_id}", auth_header=auth_header)
            payload = response.get_json()

            assert payload["id"] == source_id
            assert payload["status"]["status"] == "NOT_MODIFIED"
            assert payload["status"]["job_id"] == cron_task_id
            assert payload["status"]["worker_id"] == source_id
        finally:
            with app.app_context():
                if Task.get(cron_task_id):
                    Task.delete(cron_task_id)
                if OSINTSource.get(source_id):
                    OSINTSource.delete(source_id)

    def test_delete_source(self, client, auth_header, cleanup_sources):
        source_id = cleanup_sources["id"]
        response = self.assert_delete_ok(client, uri=f"osint-sources/{source_id.replace('-', '')}", auth_header=auth_header)
        assert response.json["message"] == "OSINT Source deleted"
        assert response.json["id"] == source_id

    @pytest.mark.usefixtures("session")
    def test_bulk_delete_sources_is_atomic_and_requires_explicit_force(self, app, client, auth_header, monkeypatch):
        from core.managers.realtime_publisher import realtime_publisher
        from core.model.news_item_conflict import NewsItemConflict
        from core.model.osint_source import OSINTSource
        from core.model.story_conflict import StoryConflict
        from core.service.story_import import import_story

        source_ids = [str(uuid.uuid7()), str(uuid.uuid7())]

        with app.app_context():
            for source_id in source_ids:
                OSINTSource.add(
                    {
                        "id": source_id,
                        "description": "Bulk deletion source",
                        "name": f"Bulk deletion source {source_id}",
                        "rank": 0,
                        "parameters": {"FEED_URL": "https://example.invalid/feed.xml"},
                        "type": "rss_collector",
                    }
                )
            shared = build_news_item_payload(source_id=source_ids[1])
            create_story(news_items=[shared])
            manual = build_news_item_payload()
            destination = create_story(news_items=[manual]).id
            incoming = build_news_item_payload(source_id=source_ids[0].replace("-", ""))
            assert import_story({"id": destination, "conflict": True, "news_items": [manual, incoming]})[1] == 409
            affected, unrelated = str(uuid.uuid7()), str(uuid.uuid7())
            assert import_story({"id": affected, "news_items": [shared]})[1] == 409
            assert import_story({"id": unrelated, "news_items": [manual]})[1] == 409

        try:
            invalid_force_response = client.delete(
                self.concat_url("osint-sources"), query_string={"ids": source_ids, "force": "yes"}, headers=auth_header
            )
            assert invalid_force_response.status_code == 400

            missing_source_response = client.delete(
                self.concat_url("osint-sources"),
                query_string={"ids": [source_ids[0], str(uuid.uuid7())], "force": "true"},
                headers=auth_header,
            )
            assert missing_source_response.status_code == 404

            response = client.delete(
                self.concat_url("osint-sources"), query_string={"ids": source_ids, "force": "false"}, headers=auth_header
            )

            assert response.status_code == 409
            assert response.json["error"] == (
                "The OSINT source could not be deleted because related news items exist. "
                "Enable force deletion to delete the source and its related data."
            )
            with app.app_context():
                assert all(OSINTSource.get(source_id) for source_id in source_ids)
                assert StoryConflict.get(destination) and NewsItemConflict.get(affected)

            publication = Mock(return_value=False)
            monkeypatch.setattr(realtime_publisher, "publish", publication)
            response = client.delete(self.concat_url("osint-sources"), query_string={"ids": source_ids, "force": "true"}, headers=auth_header)
            assert response.status_code == 200
            publication.assert_called_once_with("global:events", "scheduler.changed", "invalidated")
            with app.app_context():
                assert StoryConflict.get(destination) is None
                assert NewsItemConflict.get(affected) is None
                assert NewsItemConflict.get(unrelated)
        finally:
            with app.app_context():
                for source_id in source_ids:
                    if OSINTSource.get(source_id):
                        OSINTSource.delete(source_id, force=True)

    def test_create_source_group(self, client, auth_header, cleanup_source_groups):
        response = self.assert_post_ok(client, uri="osint-source-groups", json_data=cleanup_source_groups, auth_header=auth_header)
        assert response.json["message"] == "OSINT source group created successfully"
        assert response.json["id"] == cleanup_source_groups["id"]

    def test_source_group_options_only_load_names_and_ids(self, client, auth_header, session):
        from sqlalchemy import event

        from core.managers.db_manager import db
        from core.model.osint_source import OSINTSource
        from core.model.word_list import WordList

        source = OSINTSource.from_dict(
            {"name": "Options RSS", "type": "rss_collector", "parameters": {"FEED_URL": "https://example.invalid/feed"}}
        )
        session.add(source)
        manual = OSINTSource.get_manual()
        included = WordList.add(
            {"name": "Included words", "usage": ["COLLECTOR_INCLUDELIST", "TAGGING_BOT"], "entries": [{"value": "example"}]}
        )
        excluded = WordList.add({"name": "Tagging words", "usage": ["TAGGING_BOT"], "entries": [{"value": "example"}]})
        statements = []

        def record_query(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(db.engine, "before_cursor_execute", record_query)
        try:
            response = self.assert_get_ok(client, uri="osint-source-groups/options", auth_header=auth_header)
        finally:
            event.remove(db.engine, "before_cursor_execute", record_query)
        source_ids = {item["id"] for item in response.json["osint_sources"]}
        word_list_ids = {item["id"] for item in response.json["word_lists"]}
        assert source.id in source_ids
        assert manual.id not in source_ids
        assert included.id in word_list_ids
        assert excluded.id not in word_list_ids
        assert all(set(item) == {"id", "name"} for items in response.json.values() for item in items)
        assert not any("FROM task" in sql or "FROM word_list_entry" in sql or "osint_source.icon" in sql for sql in statements)

    @pytest.mark.parametrize(
        "missing_permission", ["CONFIG_OSINT_SOURCE_GROUP_ACCESS", "CONFIG_OSINT_SOURCE_ACCESS", "CONFIG_WORD_LIST_ACCESS"]
    )
    def test_source_group_options_require_each_permission(self, client, auth_header, monkeypatch, missing_permission):
        from core.model.user import User

        permissions = {"CONFIG_OSINT_SOURCE_GROUP_ACCESS", "CONFIG_OSINT_SOURCE_ACCESS", "CONFIG_WORD_LIST_ACCESS"} - {missing_permission}
        monkeypatch.setattr(User, "get_permissions", lambda self: permissions)
        response = client.get(self.concat_url("osint-source-groups/options"), headers=auth_header)
        assert response.status_code == 403

    def test_modify_source_group(self, client, auth_header, cleanup_source_groups):
        source_group_data = {
            "name": cleanup_source_groups["name"],
            "description": "Groupy McGroupFace",
        }
        source_group_id = cleanup_source_groups["id"]
        response = self.assert_put_ok(
            client, uri=f"osint-source-groups/{source_group_id}", json_data=source_group_data, auth_header=auth_header
        )
        assert response.json["id"] == f"{source_group_id}"

    def test_get_source_groups(self, client, auth_header, cleanup_source_groups):
        source_group_id = cleanup_source_groups["id"]
        response = self.assert_get_ok(client, uri=f"osint-source-groups?search={cleanup_source_groups['name']}", auth_header=auth_header)
        assert response.json["total_count"] == 1
        assert response.json["items"][0]["name"] == cleanup_source_groups["name"]
        assert response.json["items"][0]["description"] == "Groupy McGroupFace"
        assert response.json["items"][0]["id"] == source_group_id

    def test_delete_source_group(self, client, auth_header, cleanup_source_groups):
        source_group_id = cleanup_source_groups["id"]
        response = self.assert_delete_ok(client, uri=f"osint-source-groups/{source_group_id}", auth_header=auth_header)
        assert response.json["message"] == "OSINT source group deleted"


class TestWorkerSourceIcon(BaseTest):
    base_uri = "/api/worker"

    def test_worker_icon_upload_rejects_invalid_image(self, client, auth_header, api_header, cleanup_sources, monkeypatch):
        source_payload = copy.deepcopy(cleanup_sources)
        source_id = uuid.uuid4().hex
        source_payload["id"] = source_id
        source_payload["name"] = f"Test Source {source_id}"

        create_response = client.post("/api/config/osint-sources", json=source_payload, headers=auth_header)
        assert create_response.status_code == 201

        try:
            error_messages: list[str] = []
            warning_messages: list[str] = []
            monkeypatch.setattr("core.api.worker.logger.error", error_messages.append)
            monkeypatch.setattr("core.api.worker.logger.warning", warning_messages.append)

            upload_headers = dict(api_header)
            upload_headers.pop("Content-type", None)

            response = client.put(
                self.concat_url(f"osint-sources/{source_id}/icon"),
                data={"file": (BytesIO(_INVALID_IMAGE_BYTES), "icon.png")},
                headers=upload_headers,
                content_type="multipart/form-data",
            )

            assert response.status_code == 400
            assert response.json["error"] == "Icon payload is not a valid image file."
            assert f"Invalid icon upload for source {source_id}: Icon payload is not a valid image file." in warning_messages
            assert error_messages == []
        finally:
            client.delete(f"/api/config/osint-sources/{source_id}", headers=auth_header)

    def test_worker_icon_upload_normalizes_gif(self, client, auth_header, api_header, cleanup_sources):
        source_payload = copy.deepcopy(cleanup_sources)
        source_id = uuid.uuid4().hex
        source_payload["id"] = source_id
        source_payload["name"] = f"Test Source {source_id}"

        create_response = client.post("/api/config/osint-sources", json=source_payload, headers=auth_header)
        assert create_response.status_code == 201

        try:
            upload_headers = dict(api_header)
            upload_headers.pop("Content-type", None)

            response = client.put(
                self.concat_url(f"osint-sources/{source_id}/icon"),
                data={"file": (BytesIO(_VALID_GIF_ICON_BYTES), "icon.gif")},
                headers=upload_headers,
                content_type="multipart/form-data",
            )

            assert response.status_code == 200

            source_response = client.get(f"/api/config/osint-sources/{source_id}", headers=auth_header)
            assert source_response.status_code == 200
            TestSourcesConfigApi._assert_normalized_icon(source_response.json["icon"])
        finally:
            client.delete(f"/api/config/osint-sources/{source_id}", headers=auth_header)

    def test_worker_icon_upload_requires_api_key(self, client, auth_header, cleanup_sources):
        source_payload = copy.deepcopy(cleanup_sources)
        source_id = uuid.uuid4().hex
        source_payload["id"] = source_id
        source_payload["name"] = f"Test Source {source_id}"

        create_response = client.post("/api/config/osint-sources", json=source_payload, headers=auth_header)
        assert create_response.status_code == 201

        try:
            response = client.put(
                self.concat_url(f"osint-sources/{source_id}/icon"),
                data={"file": (BytesIO(_INVALID_IMAGE_BYTES), "icon.png")},
                content_type="multipart/form-data",
            )
            assert response.status_code == 401
            assert response.json["error"] == "not authorized"
        finally:
            client.delete(f"/api/config/osint-sources/{source_id}", headers=auth_header)


class TestWordListConfigApi(BaseTest):
    base_uri = "/api/config"

    def test_import_word_lists_json(self, client, auth_header, cleanup_word_lists):
        dir_path = os.path.dirname(os.path.realpath(__file__))
        file_path = os.path.join(dir_path, "word_list_test_data.json")
        with open(file_path, "rb") as f:
            file_storage = FileStorage(stream=f, filename="word_list_test_data.json", content_type="application/json")
            data = {"file": file_storage}
            response = self.assert_post_data_ok(client, "import-word-lists", data, auth_header)
            assert response.json["count"] == 1
            assert response.json["message"] == "Successfully imported word lists"

    def test_import_word_lists_csv(self, client, auth_header, cleanup_word_lists):
        dir_path = os.path.dirname(os.path.realpath(__file__))
        file_name = "word_list_test_data.csv"
        file_path = os.path.join(dir_path, file_name)
        with open(file_path, "rb") as f:
            file_storage = FileStorage(stream=f, filename=file_name, content_type="text/csv")
            data = {"file": file_storage}
            response = self.assert_post_data_ok(client, "import-word-lists", data, auth_header)
            assert response.json["count"] == 1
            assert response.json["message"] == "Successfully imported word lists"

    def test_export_word_lists(self, client, auth_header, cleanup_word_lists):
        response = self.assert_get_ok(client, "export-word-lists", auth_header)
        exported_word_lists = response.json
        assert "data" in exported_word_lists
        test_word_list = next((word_list for word_list in exported_word_lists["data"] if word_list["name"] == "Test wordlist"), None)
        assert test_word_list
        assert test_word_list["description"] == "Test wordlist."
        assert len(test_word_list["entries"]) == 17
        exported_values = [entry["value"] for entry in test_word_list["entries"]]
        assert exported_values == sorted(exported_values)

    def test_export_word_lists_orders_word_lists_by_name(self, client, auth_header, app):
        from core.model.word_list import WordList

        first_word_list = {
            "id": str(uuid.uuid7()),
            "name": "Zulu Wordlist",
            "description": "last",
            "usage": ["TAGGING_BOT"],
            "link": "",
            "entries": [],
        }
        second_word_list = {
            "id": str(uuid.uuid7()),
            "name": "Alpha Wordlist",
            "description": "first",
            "usage": ["TAGGING_BOT"],
            "link": "",
            "entries": [],
        }

        with app.app_context():
            WordList.add(first_word_list)
            WordList.add(second_word_list)

        try:
            response = self.assert_get_ok(client, "export-word-lists", auth_header)
            exported_word_lists = response.json["data"]
            exported_names = [
                word_list["name"] for word_list in exported_word_lists if word_list["name"] in {"Zulu Wordlist", "Alpha Wordlist"}
            ]
            assert exported_names == ["Alpha Wordlist", "Zulu Wordlist"]
        finally:
            with app.app_context():
                WordList.delete(first_word_list["id"])
                WordList.delete(second_word_list["id"])

    def test_create_word_lists(self, client, auth_header, cleanup_word_lists):
        response = self.assert_post_ok(client, uri="word-lists", json_data=cleanup_word_lists, auth_header=auth_header)
        assert response.json["message"] == "Word list created successfully"
        assert response.json["id"] == cleanup_word_lists["id"]

    def test_modify_word_list(self, client, auth_header, cleanup_word_lists):
        word_list_data = {
            "description": "Wordy McWordListyFace",
        }
        word_list_id = cleanup_word_lists["id"]
        response = self.assert_put_ok(client, uri=f"word-lists/{word_list_id}", json_data=word_list_data, auth_header=auth_header)
        assert response.json["id"] == f"{word_list_id}"

    def test_get_word_lists(self, client, auth_header, cleanup_word_lists):
        response = self.assert_get_ok(client, "word-lists", auth_header)
        count = response.get_json()["total_count"]
        word_lists = response.get_json()["items"]

        assert count > 0
        assert len(word_lists) > 0

        response = self.assert_get_ok(client, f"word-lists/{cleanup_word_lists['id']}", auth_header)
        assert response.json["id"] == cleanup_word_lists["id"]
        assert response.json["name"] == cleanup_word_lists["name"]
        assert response.json["description"] == "Wordy McWordListyFace"
        assert response.json["usage"] == cleanup_word_lists["usage"]
        assert response.json["link"] == cleanup_word_lists["link"]
        assert response.json["entries"] == cleanup_word_lists["entries"]

    def test_delete_word_list(self, client, auth_header, cleanup_word_lists):
        word_list_id = cleanup_word_lists["id"]
        response = self.assert_delete_ok(client, uri=f"word-lists/{word_list_id}", auth_header=auth_header)
        assert response.json["message"] == "WordList deleted"


class TestUserConfigApi(BaseTest):
    base_uri = "/api/config"

    def test_create_user(self, client, auth_header, cleanup_user):
        response = self.assert_post_ok(client, uri="users", json_data=cleanup_user, auth_header=auth_header)
        assert response.json["message"] == "User created"

    def test_modify_user(self, client, auth_header, cleanup_user):
        user_id = cleanup_user["id"]
        user_data = {
            "username": cleanup_user["username"],
            "name": "Testy McTestFace",
        }
        response = self.assert_put_ok(client, uri=f"users/{user_id}", json_data=user_data, auth_header=auth_header)
        assert response.json["message"] == "User updated"

    def test_get_user(self, client, auth_header, cleanup_user):
        user_id = cleanup_user["id"]
        response = self.assert_get_ok(client, f"users?search={cleanup_user['username']}", auth_header)
        assert response.json["total_count"] == 1
        assert response.json["items"][0]["username"] == cleanup_user["username"]
        assert response.json["items"][0]["name"] == "Testy McTestFace"
        assert response.json["items"][0]["id"] == user_id
        assert response.json["items"][0]["last_login"] is None
        assert len(response.json["items"][0]["permissions"]) == 14
        assert "password" not in response.json["items"][0]

    def test_delete_user(self, client, auth_header, cleanup_user):
        user_id = cleanup_user["id"]
        response = self.assert_delete_ok(client, uri=f"users/{user_id}", auth_header=auth_header)
        assert response.json["message"] == "User deleted"

    def test_import_user_without_password_creates_passwordless_user(self, app, client, auth_header):
        username = f"external-import-{uuid.uuid4().hex[:8]}"
        payload = build_import_user_payload(app, username, "External Import")

        try:
            response = self.assert_post_ok(client, uri="users-import", json_data=[payload], auth_header=auth_header)
            assert response.json["count"] == 1
            assert response.json["skipped_count"] == 0
            assert response.json["users"] == [{"username": username}]
            assert response.json["message"] == "Imported 1 user(s); skipped 0 user(s)"

            with app.app_context():
                from core.model.user import User

                imported_user = User.find_by_name(username)
                assert imported_user is not None
                assert imported_user.password is None
        finally:
            delete_user_by_username(app, username)

    def test_export_passwordless_user_omits_password(self, app, client, auth_header):
        username = f"external-export-{uuid.uuid4().hex[:8]}"
        name = "External Export"
        payload = build_import_user_payload(app, username, name)

        try:
            self.assert_post_ok(client, uri="users-import", json_data=[payload], auth_header=auth_header)
            with app.app_context():
                from core.model.user import User

                imported_user = User.find_by_name(username)
                assert imported_user is not None
                assert imported_user.password is None
                user_id = imported_user.id

            response = client.get(self.concat_url("users-export"), query_string={"ids": [user_id]}, headers=auth_header)

            assert response.status_code == 200
            assert response.mimetype == "application/json"
            export_data = json.loads(response.data)
            assert export_data == {
                "version": 1,
                "data": [
                    {
                        "name": name,
                        "username": username,
                    }
                ],
            }
            assert "password" not in export_data["data"][0]
        finally:
            delete_user_by_username(app, username)

    def test_import_existing_user_returns_skipped_response(self, app, client, auth_header):
        username = f"existing-import-{uuid.uuid4().hex[:8]}"
        payload = build_import_user_payload(app, username, "Existing Import")

        try:
            self.assert_post_ok(client, uri="users-import", json_data=[payload], auth_header=auth_header)
            response = self.assert_post_ok(client, uri="users-import", json_data=[payload], auth_header=auth_header)

            assert response.json["count"] == 0
            assert response.json["skipped_count"] == 1
            assert response.json["users"] == []
            assert response.json["skipped_users"] == [{"username": username, "reason": "user already exists"}]
            assert response.json["message"] == "Imported 0 user(s); skipped 1 user(s)"

            list_response = self.assert_get_ok(client, uri=f"users?search={username}", auth_header=auth_header)
            assert list_response.json["total_count"] == 1
        finally:
            delete_user_by_username(app, username)

    def test_import_mixed_new_and_existing_users_returns_created_and_skipped(self, app, client, auth_header):
        existing_username = f"mixed-existing-{uuid.uuid4().hex[:8]}"
        new_username = f"mixed-new-{uuid.uuid4().hex[:8]}"
        existing_payload = build_import_user_payload(app, existing_username, "Mixed Existing")
        new_payload = build_import_user_payload(app, new_username, "Mixed New")

        try:
            self.assert_post_ok(client, uri="users-import", json_data=[existing_payload], auth_header=auth_header)
            response = self.assert_post_ok(
                client,
                uri="users-import",
                json_data=[existing_payload, new_payload],
                auth_header=auth_header,
            )

            assert response.json["count"] == 1
            assert response.json["skipped_count"] == 1
            assert response.json["users"] == [{"username": new_username}]
            assert response.json["skipped_users"] == [{"username": existing_username, "reason": "user already exists"}]
            assert response.json["message"] == "Imported 1 user(s); skipped 1 user(s)"
        finally:
            delete_user_by_username(app, existing_username)
            delete_user_by_username(app, new_username)

    def test_import_skips_invalid_entries_and_continues(self, app, client, auth_header):
        username = f"valid-after-invalid-{uuid.uuid4().hex[:8]}"
        valid_payload = build_import_user_payload(app, username, "Valid After Invalid")

        try:
            response = self.assert_post_ok(
                client,
                uri="users-import",
                json_data=[
                    "not-a-user",
                    {"name": "Missing Username"},
                    {"username": "missing-name"},
                    valid_payload,
                ],
                auth_header=auth_header,
            )

            assert response.json["count"] == 1
            assert response.json["skipped_count"] == 3
            assert response.json["users"] == [{"username": username}]
            assert response.json["skipped_users"] == [
                {"username": "", "reason": "invalid item type"},
                {"username": "", "reason": "missing or invalid username"},
                {"username": "missing-name", "reason": "missing or invalid name"},
            ]
            assert response.json["message"] == "Imported 1 user(s); skipped 3 user(s)"

            with app.app_context():
                from core.model.user import User

                assert User.find_by_name(username) is not None
                assert User.find_by_name("missing-name") is None
        finally:
            delete_user_by_username(app, username)

    def test_import_rolls_back_staged_users_when_batch_commit_fails(self, app, client, auth_header, monkeypatch):
        first_username = f"rollback-first-{uuid.uuid4().hex[:8]}"
        second_username = f"rollback-second-{uuid.uuid4().hex[:8]}"
        first_payload = build_import_user_payload(app, first_username, "Rollback First")
        second_payload = build_import_user_payload(app, second_username, "Rollback Second")

        with app.app_context():
            from core.managers.db_manager import db

            def fail_commit():
                raise SQLAlchemyError("forced commit failure")

            monkeypatch.setattr(db.session, "commit", fail_commit)

        response = self.assert_post_ok(
            client,
            uri="users-import",
            json_data=[first_payload, second_payload],
            auth_header=auth_header,
        )

        assert response.json["count"] == 0
        assert response.json["skipped_count"] == 2
        assert response.json["users"] == []
        assert response.json["skipped_users"] == [
            {"username": first_username, "reason": "invalid user data"},
            {"username": second_username, "reason": "invalid user data"},
        ]
        assert response.json["message"] == "Imported 0 user(s); skipped 2 user(s)"

        with app.app_context():
            from core.model.user import User

            assert User.find_by_name(first_username) is None
            assert User.find_by_name(second_username) is None

    def test_import_users_rejects_invalid_payload(self, client, auth_header):
        response = client.post(self.concat_url("users-import"), json={"data": []}, headers=auth_header)

        assert response.status_code == 400
        assert response.json["error"] == "Invalid data format"


class TestRoleConfigApi(BaseTest):
    base_uri = "/api/config"

    def test_create_role(self, client, auth_header, cleanup_role):
        response = self.assert_post_ok(client, uri="roles", json_data=cleanup_role, auth_header=auth_header)
        assert response.json["message"] == "Role created"
        assert response.json["id"] == cleanup_role["id"]

    def test_modify_role(self, client, auth_header, cleanup_role):
        role_data = {
            "description": "Roly McRoleFace",
            "tlp_level": "clear",
        }
        role_id = cleanup_role["id"]
        response = self.assert_put_ok(client, uri=f"roles/{role_id}", json_data=role_data, auth_header=auth_header)
        assert response.json["id"] == f"{role_id}"

    def test_get_roles(self, client, auth_header, cleanup_role):
        role_id = cleanup_role["id"]
        response = self.assert_get_ok(client, uri=f"roles?search={cleanup_role['name']}", auth_header=auth_header)
        assert response.json["total_count"] == 1
        assert response.json["items"][0]["name"] == cleanup_role["name"]
        assert response.json["items"][0]["description"] == "Roly McRoleFace"
        assert response.json["items"][0]["tlp_level"] == "clear"
        assert response.json["items"][0]["id"] == role_id

    def test_delete_role(self, client, auth_header, cleanup_role):
        role_id = cleanup_role["id"]
        response = self.assert_delete_ok(client, uri=f"roles/{role_id}", auth_header=auth_header)
        assert response.json["message"] == "Role deleted"


class TestOrganizationConfigApi(BaseTest):
    base_uri = "/api/config"

    def test_create_organization(self, client, auth_header, cleanup_organization):
        response = self.assert_post_ok(client, uri="organizations", json_data=cleanup_organization, auth_header=auth_header)
        assert response.json["message"] == "Organization created"
        assert response.json["id"] == cleanup_organization["id"]

    def test_modify_organization(self, client, auth_header, cleanup_organization):
        organization_data = {
            "name": cleanup_organization["name"],
            "description": "Orgy McOrgFace",
        }
        organization_id = cleanup_organization["id"]
        response = self.assert_put_ok(client, uri=f"organizations/{organization_id}", json_data=organization_data, auth_header=auth_header)
        assert response.json["id"] == f"{organization_id}"

    def test_get_organizations(self, client, auth_header, cleanup_organization):
        organization_id = cleanup_organization["id"]
        response = self.assert_get_ok(client, uri=f"organizations?search={cleanup_organization['name']}", auth_header=auth_header)
        assert response.json["total_count"] == 1
        assert response.json["items"][0]["name"] == cleanup_organization["name"]
        assert response.json["items"][0]["description"] == "Orgy McOrgFace"
        assert response.json["items"][0]["id"] == organization_id

    def test_delete_organization(self, client, auth_header, cleanup_organization):
        organization_id = cleanup_organization["id"]
        response = self.assert_delete_ok(client, uri=f"organizations/{organization_id}", auth_header=auth_header)
        assert response.json["message"] == "Organization deleted"


class TestBotConfigApi(BaseTest):
    base_uri = "/api/config"

    @pytest.mark.parametrize("index", [0, "0", None, ""])
    def test_create_bot(self, client, auth_header, cleanup_bot, app, index):
        from core.model.bot import Bot

        with app.app_context():
            if Bot.get(cleanup_bot["id"]):
                Bot.delete(cleanup_bot["id"])
            expected_index = Bot.get_highest_index() + 1 if index in (None, "") else 0
        payload = {**cleanup_bot, "index": index}
        response = self.assert_post_ok(client, uri="bots", json_data=payload, auth_header=auth_header)
        assert response.json["message"] == "Bot created"
        assert response.json["id"] == cleanup_bot["id"]
        stored = self.assert_get_ok(client, uri=f"bots/{cleanup_bot['id']}", auth_header=auth_header)
        assert stored.json["index"] == expected_index

    def test_create_bot_rejects_invalid_payload_without_leaking_details(self, client, auth_header, cleanup_bot):
        payload = copy.deepcopy(cleanup_bot)
        payload["id"] = str(uuid.uuid7())
        payload["type"] = "SECRET_BOT_TYPE"

        response = client.post(self.concat_url("bots"), json=payload, headers=auth_header)

        assert response.status_code == 400
        assert response.json["error"] == "Invalid bot create payload"
        assert "SECRET_BOT_TYPE" not in response.text

        payload["type"] = cleanup_bot["type"]
        for invalid_payload in ([payload], *({**payload, "index": value} for value in (False, True, 0.0, "not-an-index"))):
            response = client.post(self.concat_url("bots"), json=invalid_payload, headers=auth_header)
            assert response.status_code == 400
            assert response.json == {"error": "Invalid bot create payload"}

        payload.pop("name")
        payload.pop("index", None)
        response = client.post(self.concat_url("bots"), json=payload, headers=auth_header)
        assert response.status_code == 400
        assert response.json == {"error": "Invalid bot create payload"}

    def test_create_bot_rejects_duplicate_index_with_clear_error(self, client, auth_header, cleanup_bot, app):
        from core.model.bot import Bot

        with app.app_context():
            duplicate_index = Bot._get_all_ordered()[0].index

        payload = copy.deepcopy(cleanup_bot)
        payload["id"] = str(uuid.uuid7())
        payload["index"] = duplicate_index

        response = client.post(self.concat_url("bots"), json=payload, headers=auth_header)

        assert response.status_code == 400
        assert response.json == {"error": "A bot with this index already exists."}

    def test_bot_dag_preview_rejects_invalid_payload_without_leaking_details(self, client, auth_header):
        response = client.post(
            self.concat_url("bots/dag-preview"),
            json={"type": "SECRET_BOT_TYPE", "index": "not-an-index"},
            headers=auth_header,
        )

        assert response.status_code == 400
        assert response.json["error"] == "Invalid bot DAG preview payload"
        assert "SECRET_BOT_TYPE" not in response.text

    def test_bot_dag_preview_rejects_non_object_parameters(self, client, auth_header):
        response = client.post(
            self.concat_url("bots/dag-preview"),
            json={"type": "WORDLIST_BOT", "parameters": []},
            headers=auth_header,
        )

        assert response.status_code == 400
        assert response.json["error"] == "Invalid bot DAG preview payload"

    @pytest.mark.parametrize("method", ["put", "patch"])
    @pytest.mark.parametrize("index", [0, "0"])
    def test_modify_bot(self, client, auth_header, cleanup_bot, app, method, index):
        from core.model.bot import Bot

        with app.app_context():
            if Bot.get(cleanup_bot["id"]):
                Bot.delete(cleanup_bot["id"])

        self.assert_post_ok(client, uri="bots", json_data=cleanup_bot, auth_header=auth_header)

        bot_data = {
            "name": cleanup_bot["name"],
            "type": cleanup_bot["type"],
            "description": "Boty McBotFace",
            "parameters": {"REGULAR_EXPRESSION": r"\btest\b", "REFRESH_INTERVAL": "0 */8 * * *"},
        }
        bot_id = cleanup_bot["id"]
        bot_data["index"] = index
        response = getattr(client, method)(self.concat_url(f"bots/{bot_id}"), json=bot_data, headers=auth_header)
        assert response.status_code == 200
        assert response.json["id"] == f"{bot_id}"
        for payload in ({}, {"index": None}, {"index": ""}):
            response = getattr(client, method)(
                self.concat_url(f"bots/{bot_id}"), json={"name": bot_data["name"], **payload}, headers=auth_header
            )
            assert response.status_code == 200
            stored = self.assert_get_ok(client, uri=f"bots/{bot_id}", auth_header=auth_header)
            assert stored.json["index"] == 0
        for invalid_index in (False, True, 0.0, "not-an-index"):
            response = getattr(client, method)(self.concat_url(f"bots/{bot_id}"), json={"index": invalid_index}, headers=auth_header)
            assert response.status_code == 400
            assert response.json == {"error": "Invalid bot update payload"}
        stored = self.assert_get_ok(client, uri=f"bots/{bot_id}", auth_header=auth_header)
        assert stored.json["index"] == 0

    def test_modify_bot_rejects_invalid_payload_without_leaking_details(self, client, auth_header, cleanup_bot, app):
        from core.model.bot import Bot

        bot_id = cleanup_bot["id"]
        with app.app_context():
            if Bot.get(bot_id):
                Bot.delete(bot_id)

        self.assert_post_ok(client, uri="bots", json_data=cleanup_bot, auth_header=auth_header)
        bot_data = {
            "name": cleanup_bot["name"],
            "type": "SECRET_BOT_TYPE",
            "description": "Boty McBotFace",
        }

        response = client.put(self.concat_url(f"bots/{bot_id}"), json=bot_data, headers=auth_header)

        assert response.status_code == 400
        assert response.json["error"] == "Invalid bot update payload"
        assert "SECRET_BOT_TYPE" not in response.text

    def test_modify_bot_rejects_null_enabled(self, client, auth_header, cleanup_bot, app):
        from core.model.bot import Bot

        bot_id = cleanup_bot["id"]
        with app.app_context():
            if Bot.get(bot_id):
                Bot.delete(bot_id)
        self.assert_post_ok(client, uri="bots", json_data=cleanup_bot, auth_header=auth_header)

        response = client.patch(self.concat_url(f"bots/{bot_id}"), json={"enabled": None}, headers=auth_header)

        assert response.status_code == 400
        assert response.json == {"error": "Invalid bot update payload"}
        with app.app_context():
            assert Bot.get(bot_id).enabled is True

    def test_modify_bot_can_disable_and_clear_schedule(self, client, auth_header, cleanup_bot, app):
        from core.model.bot import Bot

        bot_id = cleanup_bot["id"]
        with app.app_context():
            if Bot.get(bot_id):
                Bot.delete(bot_id)

        self.assert_post_ok(client, uri="bots", json_data=cleanup_bot, auth_header=auth_header)

        self.assert_put_ok(
            client,
            uri=f"bots/{bot_id}",
            json_data={
                "name": cleanup_bot["name"],
                "type": cleanup_bot["type"],
                "enabled": True,
                "parameters": {
                    "REGULAR_EXPRESSION": r"\btest\b",
                    "RUN_AFTER_COLLECTOR": "true",
                    "REFRESH_INTERVAL": "0 */8 * * *",
                },
            },
            auth_header=auth_header,
        )

        response = self.assert_put_ok(
            client,
            uri=f"bots/{bot_id}",
            json_data={
                "name": cleanup_bot["name"],
                "type": cleanup_bot["type"],
                "enabled": False,
                "parameters": {
                    "RUN_AFTER_COLLECTOR": "true",
                    "REFRESH_INTERVAL": "",
                },
            },
            auth_header=auth_header,
        )

        assert response.json["id"] == f"{bot_id}"

        with app.app_context():
            updated_bot = Bot.get(bot_id)
            assert updated_bot is not None
            assert updated_bot.enabled is False
            assert updated_bot.get_schedule() == ""
            assert bot_id not in Bot.get_post_collection()

    def test_get_bots(self, client, auth_header, cleanup_bot, app):
        from core.model.bot import Bot

        bot_id = cleanup_bot["id"]
        with app.app_context():
            if Bot.get(bot_id):
                Bot.delete(bot_id)

        self.assert_post_ok(client, uri="bots", json_data=cleanup_bot, auth_header=auth_header)
        self.assert_put_ok(
            client,
            uri=f"bots/{bot_id}",
            json_data={
                "name": cleanup_bot["name"],
                "type": cleanup_bot["type"],
                "description": "Boty McBotFace",
                "parameters": {"REGULAR_EXPRESSION": r"\btest\b", "REFRESH_INTERVAL": "0 */8 * * *"},
            },
            auth_header=auth_header,
        )

        response = self.assert_get_ok(client, uri=f"bots?search={cleanup_bot['name']}", auth_header=auth_header)
        assert response.json["total_count"] == 1
        assert response.json["items"][0]["name"] == cleanup_bot["name"]
        assert response.json["items"][0]["description"] == "Boty McBotFace"
        assert response.json["items"][0]["id"] == bot_id

    def test_get_bot_uses_latest_cron_bot_status(self, client, auth_header, cleanup_bot, app):
        from core.model.bot import Bot
        from core.model.task import Task

        bot_id = cleanup_bot["id"]
        cron_task_id = f"cron_bot_{bot_id}_1777459628"
        task = {
            "id": cron_task_id,
            "task": f"bot_{bot_id}",
            "worker_id": bot_id,
            "worker_type": cleanup_bot["type"].upper(),
            "result": {
                "message": "Bot completed",
                "retryable": False,
                "data": {"bot_id": bot_id, "result": {}},
            },
            "status": "SUCCESS",
        }

        with app.app_context():
            if Bot.get(bot_id):
                Bot.delete(bot_id)
            Bot.add(cleanup_bot)
            Task.add(task)

        try:
            response = self.assert_get_ok(client, uri=f"bots/{bot_id}", auth_header=auth_header)
            payload = response.get_json()

            assert payload["id"] == bot_id
            assert payload["status"]["status"] == "SUCCESS"
            assert payload["status"]["job_id"] == cron_task_id
            assert payload["status"]["worker_id"] == bot_id
        finally:
            with app.app_context():
                if Task.get(cron_task_id):
                    Task.delete(cron_task_id)
                if Bot.get(bot_id):
                    Bot.delete(bot_id)

    def test_delete_bot(self, client, auth_header, cleanup_bot, app):
        from core.model.bot import Bot

        bot_id = cleanup_bot["id"]
        with app.app_context():
            if Bot.get(bot_id):
                Bot.delete(bot_id)

        self.assert_post_ok(client, uri="bots", json_data=cleanup_bot, auth_header=auth_header)

        response = self.assert_delete_ok(client, uri=f"bots/{bot_id}", auth_header=auth_header)
        assert response.json["message"] == "Bot deleted"


class TestAdminMenuBadgesConfigApi(BaseTest):
    base_uri = "/api/config"

    def test_get_admin_menu_badges(self, client, auth_header, app, cleanup_sources, cleanup_bot):
        from core.model.bot import Bot
        from core.model.osint_source import OSINTSource
        from core.model.task import Task

        source_id = cleanup_sources["id"]
        bot_id = cleanup_bot["id"]
        task_ids = [
            f"manual-source-run-{source_id}",
            f"manual-bot-run-{bot_id}",
            f"cron_osint_source_{source_id}_success",
            f"cron_bot_{bot_id}_success",
            f"cron_osint_source_{source_id}_missing_worker",
            f"one-off-fetch-{source_id}",
        ]

        with app.app_context():
            if OSINTSource.get(source_id):
                OSINTSource.delete(source_id)
            if Bot.get(bot_id):
                Bot.delete(bot_id)
            OSINTSource.add(cleanup_sources)
            Bot.add(cleanup_bot)
            Task.add(
                {
                    "id": task_ids[0],
                    "task": "collector_task",
                    "worker_id": source_id,
                    "worker_type": "rss_collector",
                    "status": "FAILURE",
                    "result": {"message": "boom", "reason": "collection_failed", "retryable": False, "data": {"source_id": source_id}},
                }
            )
            Task.add(
                {
                    "id": task_ids[1],
                    "task": f"bot_{bot_id}",
                    "worker_id": bot_id,
                    "worker_type": cleanup_bot["type"].upper(),
                    "status": "FAILURE",
                    "result": {"message": "boom", "reason": "bot_execution_failed", "retryable": False, "data": {"bot_id": bot_id}},
                }
            )
        try:
            response = self.assert_get_ok(client, uri="admin-menu-badges", auth_header=auth_header)
            assert response.json == {"osint_source": 1, "bot": 1}
            cache_control = response.headers["Cache-Control"].lower()
            assert "private" in cache_control
            assert "max-age=300" in cache_control

            failed_sources = self.assert_get_ok(client, uri="osint-sources?state=failure", auth_header=auth_header)
            failed_bots = self.assert_get_ok(client, uri="bots?state=failure", auth_header=auth_header)
            assert [item["id"] for item in failed_sources.json["items"]] == [source_id]
            assert [item["id"] for item in failed_bots.json["items"]] == [bot_id]

            with app.app_context():
                Task.add(
                    {
                        "id": task_ids[2],
                        "task": "collector_task",
                        "worker_id": source_id,
                        "worker_type": "rss_collector",
                        "status": "SUCCESS",
                        "result": {"message": "ok", "retryable": False, "data": {"source_id": source_id}},
                    }
                )
                Task.add(
                    {
                        "id": task_ids[3],
                        "task": f"bot_{bot_id}",
                        "worker_id": bot_id,
                        "worker_type": cleanup_bot["type"].upper(),
                        "status": "SUCCESS",
                        "result": {"message": "ok", "retryable": False, "data": {"bot_id": bot_id, "result": {}}},
                    }
                )

            resolved_response = self.assert_get_ok(client, uri="admin-menu-badges", auth_header=auth_header)
            assert resolved_response.json == {"osint_source": 0, "bot": 0}
            with app.app_context():
                Task.add({"id": task_ids[4], "task": "collector_task", "status": "FAILURE", "result": {"message": "No worker association"}})
                Task.add(
                    {
                        "id": task_ids[5],
                        "task": "simple_web_collector",
                        "worker_id": source_id,
                        "status": "FAILURE",
                        "result": {"message": "One-off fetch"},
                    }
                )
            assert self.assert_get_ok(client, uri="admin-menu-badges", auth_header=auth_header).json == {"osint_source": 0, "bot": 0}
            assert self.assert_get_ok(client, uri=f"osint-sources/{source_id}", auth_header=auth_header).json["status"]["status"] == "SUCCESS"
            assert self.assert_get_ok(client, uri="osint-sources?state=failure", auth_header=auth_header).json["items"] == []
            assert self.assert_get_ok(client, uri="bots?state=failure", auth_header=auth_header).json["items"] == []
        finally:
            with app.app_context():
                for task_id in task_ids:
                    if Task.get(task_id):
                        Task.delete(task_id)
                if OSINTSource.get(source_id):
                    OSINTSource.delete(source_id)
                if Bot.get(bot_id):
                    Bot.delete(bot_id)


class TestConnectorConfigApi(BaseTest):
    base_uri = "/api/config"

    def test_patch_connector_state_and_pull(self, client, auth_header, cleanup_connector):
        connector_id = cleanup_connector["id"]
        invalid = client.patch(self.concat_url(f"connectors/{connector_id}"), json={"parameters": {"DISTRIBUTION": "9"}}, headers=auth_header)
        assert invalid.status_code == 400
        assert "DISTRIBUTION" in invalid.json["error"]

        response = self.assert_patch_ok(client, uri=f"connectors/{connector_id}", json_data={"state": 1}, auth_header=auth_header)
        assert response.json["id"] == connector_id

        connector_response = self.assert_get_ok(client, uri=f"connectors/{connector_id}", auth_header=auth_header)
        assert connector_response.json["state"] == 1

        response = self.assert_post_ok(client, uri=f"connectors/{connector_id}/pull", json_data={}, auth_header=auth_header)
        assert response.json == {"message": "Connector scheduled"}

        response = client.post(self.concat_url("connectors/missing/pull"), headers=auth_header)
        assert response.status_code == 404
        assert response.json == {"error": "Connector not found"}


class TestReportTypeConfigApi(BaseTest):
    base_uri = "/api/config"

    def test_create_report_item_type(self, client, auth_header, cleanup_report_item_type):
        response = self.assert_post_ok(client, uri="report-item-types", json_data=cleanup_report_item_type, auth_header=auth_header)
        assert response.json["message"] == "Report item type added"
        assert response.json["id"] == cleanup_report_item_type["id"]

    def test_modify_report_item_type(self, client, auth_header, cleanup_report_item_type):
        report_item_type_data = {
            "description": "Reporty McReportFace",
        }
        report_item_type_id = cleanup_report_item_type["id"]
        response = self.assert_put_ok(
            client, uri=f"report-item-types/{report_item_type_id}", json_data=report_item_type_data, auth_header=auth_header
        )
        assert response.json["id"] == f"{report_item_type_id}"

    def test_get_report_item_types(self, client, auth_header, cleanup_report_item_type):
        report_item_type_id = cleanup_report_item_type["id"]
        response = self.assert_get_ok(client, uri=f"report-item-types?search={cleanup_report_item_type['title']}", auth_header=auth_header)
        assert response.json["total_count"] == 1
        assert response.json["items"][0]["title"] == cleanup_report_item_type["title"]
        assert response.json["items"][0]["description"] == "Reporty McReportFace"
        assert response.json["items"][0]["id"] == report_item_type_id

    def test_delete_report_item_type(self, client, auth_header, cleanup_report_item_type):
        report_item_type_id = cleanup_report_item_type["id"]
        response = self.assert_delete_ok(client, uri=f"report-item-types/{report_item_type_id}", auth_header=auth_header)
        assert response.json["message"] == "ReportItemType deleted"


class TestProductTypes(BaseTest):
    base_uri = "/api/config"

    def test_create_product_type(self, client, auth_header, cleanup_product_types):
        response = self.assert_post_ok(client, uri="product-types", json_data=cleanup_product_types, auth_header=auth_header)
        assert response.json["message"] == "Product type created"
        assert response.json["id"] == cleanup_product_types["id"]

    def test_create_product_type_rejects_invalid_template_path(self, client, auth_header):
        response = client.post(
            self.concat_url("product-types"),
            json={
                "title": f"invalid-template-{uuid.uuid4().hex[:8]}",
                "type": "pdf_presenter",
                "description": "Product type desc",
                "parameters": {"TEMPLATE_PATH": "/etc/passwd"},
            },
            headers=auth_header,
        )

        assert response.status_code == 400
        assert response.json["error"] == "Invalid presenter template path"

    def test_modify_product_type(self, client, auth_header, cleanup_product_types):
        product_type_data = {"title": "Producty McProductFace"}
        product_type_id = cleanup_product_types["id"]
        response = self.assert_put_ok(client, uri=f"product-types/{product_type_id}", json_data=product_type_data, auth_header=auth_header)
        assert response.json["message"] == "Product type updated"

    def test_modify_product_type_rejects_invalid_template_path(self, client, auth_header):
        payload = {
            "title": f"update-template-{uuid.uuid4().hex[:8]}",
            "type": "pdf_presenter",
            "description": "Product type desc",
            "parameters": {"TEMPLATE_PATH": "pdf_template.html"},
        }
        create_response = client.post(self.concat_url("product-types"), json=payload, headers=auth_header)
        assert create_response.status_code == 201

        product_type_id = create_response.json["id"]
        try:
            response = client.put(
                self.concat_url(f"product-types/{product_type_id}"),
                json={
                    "type": "pdf_presenter",
                    "description": "Product type desc",
                    "parameters": {"TEMPLATE_PATH": "/etc/passwd"},
                },
                headers=auth_header,
            )

            assert response.status_code == 400
            assert response.json["error"] == "Invalid presenter template path"
        finally:
            client.delete(self.concat_url(f"product-types/{product_type_id}"), headers=auth_header)

    def test_product_type_saves_report_template_compatibility_warnings(self, app, client, auth_header):
        from core.model.report_item_type import ReportItemType

        with app.app_context():
            osint_report_type = ReportItemType.get_by_title("OSINT Report")
            cert_report_type = ReportItemType.get_by_title("CERT Report")
            assert osint_report_type is not None
            assert cert_report_type is not None
            osint_report_type_id, cert_report_type_id = osint_report_type.id, cert_report_type.id

        incompatible_warning = "The template uses a value that is not available for report type 'OSINT Report'."
        payload = {
            "title": f"template-compatibility-{uuid.uuid4().hex[:8]}",
            "type": "html_presenter",
            "parameters": {"TEMPLATE_PATH": "cert_at_daily_report.html"},
            "report_types": [osint_report_type_id],
        }
        response = client.post(self.concat_url("product-types"), json=payload, headers=auth_header)
        assert response.status_code == 201
        assert response.json["warnings"] == [incompatible_warning]

        product_type_id = response.json["id"]
        try:
            response = client.patch(
                self.concat_url(f"product-types/{product_type_id}"), json={"title": f"{payload['title']}-renamed"}, headers=auth_header
            )
            assert response.status_code == 200
            assert response.json["warnings"] == [incompatible_warning]

            response = client.put(
                self.concat_url(f"product-types/{product_type_id}"),
                json=payload | {"report_types": [cert_report_type_id]},
                headers=auth_header,
            )
            assert response.status_code == 200
            assert response.json["warnings"] == []

            response = client.put(self.concat_url(f"product-types/{product_type_id}"), json=payload, headers=auth_header)
            assert response.status_code == 200
            assert response.json["warnings"] == [incompatible_warning]
        finally:
            client.delete(self.concat_url(f"product-types/{product_type_id}"), headers=auth_header)

    def test_product_type_warnings_hide_report_type_titles_without_report_type_access(self, app, client, auth_header, monkeypatch):
        from core.model.report_item_type import ReportItemType
        from core.model.user import User

        report_type_titles = ["OSINT Report", "CERT Report"]
        with app.app_context():
            report_types = [ReportItemType.get_by_title(title) for title in report_type_titles]
            report_type_ids = [report_type.id for report_type in report_types if report_type is not None]
        assert len(report_type_ids) == len(report_type_titles)

        payload = {
            "title": f"template-compatibility-{uuid.uuid4().hex[:8]}",
            "type": "html_presenter",
            "parameters": {"TEMPLATE_PATH": "cert_at_daily_report.html"},
            "report_types": report_type_ids,
        }
        get_permissions = User.get_permissions
        monkeypatch.setattr(User, "get_permissions", lambda user: [p for p in get_permissions(user) if p != "CONFIG_REPORT_TYPE_ACCESS"])

        response = client.post(self.concat_url("product-types"), json=payload, headers=auth_header)
        try:
            assert response.status_code == 201
            assert response.json["warnings"] == ["The template may not work with one or more of the selected report types."]
            assert not any(title in warning for warning in response.json["warnings"] for title in report_type_titles)
        finally:
            client.delete(self.concat_url(f"product-types/{response.json['id']}"), headers=auth_header)

    def test_product_type_save_succeeds_when_warning_lookup_fails(self, app, client, auth_header, monkeypatch):
        from core.model.product_type import ProductType

        def failing_get(cls, item_id):
            raise RuntimeError("lookup failed")

        title = f"template-compatibility-{uuid.uuid4().hex[:8]}"
        payload = {"title": title, "type": "html_presenter", "parameters": {"TEMPLATE_PATH": "cert_at_daily_report.html"}}
        monkeypatch.setattr(ProductType, "get", classmethod(failing_get))

        response = client.post(self.concat_url("product-types"), json=payload, headers=auth_header)
        monkeypatch.undo()
        try:
            assert response.status_code == 201
            assert response.json["warnings"] == ["Template compatibility could not be checked."]
            with app.app_context():
                assert ProductType.filter_by_title(title) is not None
        finally:
            with app.app_context():
                saved = ProductType.filter_by_title(title)
                saved_id = saved.id if saved else None
            if saved_id:
                client.delete(self.concat_url(f"product-types/{saved_id}"), headers=auth_header)

    def test_get_product_types(self, client, auth_header, cleanup_product_types):
        product_type_type = cleanup_product_types["type"]
        response = self.assert_get_ok(client, uri=f"product-types?search={product_type_type}", auth_header=auth_header)
        assert response.json["items"][0]["type"] == product_type_type
        assert response.json["total_count"] == 2

    def test_delete_product_type(self, client, auth_header, cleanup_product_types):
        product_type_id = cleanup_product_types["id"]
        response = self.assert_delete_ok(client, uri=f"product-types/{product_type_id}", auth_header=auth_header)
        assert response.json["message"] == "Product type deleted"


class TestPermissions(BaseTest):
    base_uri = "/api/config"

    def test_get_permission(self, client, auth_header):
        from core.managers.pre_seed_data import permissions

        response = self.assert_get_ok(client, uri="permissions", auth_header=auth_header)
        assert response.json["total_count"] == len(permissions)


class TestAcls(BaseTest):
    base_uri = "/api/config"

    def test_create_acl(self, client, auth_header, cleanup_acls):
        response = self.assert_post_ok(client, uri="acls", json_data=cleanup_acls, auth_header=auth_header)
        assert response.json["message"] == "ACL created"
        assert response.json["id"] == cleanup_acls["id"]

    def test_modify_acl(self, client, auth_header, cleanup_acls):
        acl_id = cleanup_acls["id"]
        acl_data = {"description": "new description"}
        response = self.assert_put_ok(client, uri=f"acls/{acl_id}", json_data=acl_data, auth_header=auth_header)
        assert response.json["id"] == acl_id

    def test_get_acl(self, client, auth_header, cleanup_acls):
        response = self.assert_get_ok(client, uri=f"acls?search={cleanup_acls['name']}", auth_header=auth_header)
        assert response.json["items"][0]["name"] == cleanup_acls["name"]
        assert response.json["items"][0]["description"] == "new description"
        assert response.json["items"][0]["item_type"] == cleanup_acls["item_type"]
        assert response.json["items"][0]["item_id"] == cleanup_acls["item_id"]
        assert response.json["items"][0]["roles"] == cleanup_acls["roles"]

    def test_delete_acl(self, client, auth_header, cleanup_acls):
        acl_id = cleanup_acls["id"]
        response = self.assert_delete_ok(client, uri=f"acls/{acl_id}", auth_header=auth_header)
        assert response.json["message"] == "RoleBasedAccess deleted"


class TestPublisherPreset(BaseTest):
    base_uri = "/api/config"

    def test_webhook_preset_transport_and_secrets(self, client, auth_header, api_header):
        url = self.concat_url("publisher-presets")
        parameters = {"WEBHOOK_URL": "HTTP://RECEIVER.TEST:80/hooks/private-path%2Freport?key=a%2Bb", "BEARER_TOKEN": "private-token"}
        preset = {"name": "Webhook delivery", "type": "webhook_publisher", "parameters": parameters}
        rejected = client.post(url, json=preset, headers=auth_header)
        assert rejected.status_code == 400
        assert "Use HTTPS" in rejected.json["error"]
        assert "private-" not in rejected.get_data(as_text=True)

        parameters["ALLOW_INSECURE_HTTP"] = True
        created = client.post(url, json=preset, headers=auth_header)
        assert created.status_code == 200
        preset_id = created.json["id"]
        detail_url = f"{url}/{preset_id}"
        try:
            saved = client.get(detail_url, headers=auth_header).json["parameters"]
            assert saved == {"WEBHOOK_URL": "********", "BEARER_TOKEN": "********", "ALLOW_INSECURE_HTTP": True}
            saved.pop("BEARER_TOKEN")
            saved["PAYLOAD_FORMAT"] = "raw"
            assert client.put(detail_url, json={"parameters": saved}, headers=auth_header).status_code == 200
            effective = client.get(f"/api/worker/publishers/{preset_id}", headers=api_header).json["parameters"]
            assert effective == parameters | {
                "WEBHOOK_URL": "http://receiver.test/hooks/private-path%2Freport?key=a%2Bb",
                "PAYLOAD_FORMAT": "raw",
                "NETWORK_TIMEOUT": 30,
            }
        finally:
            client.delete(detail_url, headers=auth_header)

    def test_create_publisher_preset(self, client, auth_header, cleanup_publisher_preset, monkeypatch):
        monkeypatch.setattr(Config, "RQ_DEFAULT_JOB_TIMEOUT", 180)
        invalid = cleanup_publisher_preset | {"parameters": cleanup_publisher_preset["parameters"] | {"NETWORK_TIMEOUT": 91}}
        response = client.post(self.concat_url("publishers-presets"), json=invalid, headers=auth_header)
        assert response.status_code == 400
        assert "Network timeout must not exceed 90 seconds" in response.json["error"]

        response = self.assert_post_ok(client, uri="publishers-presets", json_data=cleanup_publisher_preset, auth_header=auth_header)
        assert response.json["message"] == "Publisher preset created successfully"
        assert response.json["id"] == cleanup_publisher_preset["id"]

    def test_modify_publisher_preset(self, client, auth_header, cleanup_publisher_preset, monkeypatch):
        monkeypatch.setattr(Config, "RQ_DEFAULT_JOB_TIMEOUT", 180)
        publisher_data = {"description": "new description"}
        publisher_preset_id = cleanup_publisher_preset["id"]
        response = client.patch(
            self.concat_url(f"publishers-presets/{publisher_preset_id}"),
            json={"parameters": {"NETWORK_TIMEOUT": 91}},
            headers=auth_header,
        )
        assert response.status_code == 400
        assert "Network timeout must not exceed 90 seconds" in response.json["error"]
        response = self.assert_put_ok(
            client, uri=f"publishers-presets/{publisher_preset_id}", json_data=publisher_data, auth_header=auth_header
        )
        assert response.json["id"] == publisher_preset_id

    def test_get_publisher_preset(self, client, auth_header, cleanup_publisher_preset):
        response = self.assert_get_ok(client, uri=f"publishers-presets?search={cleanup_publisher_preset['name']}", auth_header=auth_header)
        assert response.json["items"][0]["name"] == cleanup_publisher_preset["name"]
        assert response.json["items"][0]["id"] == cleanup_publisher_preset["id"]
        assert response.json["items"][0]["description"] == "new description"
        assert response.json["items"][0]["type"] == cleanup_publisher_preset["type"]
        assert response.json["items"][0]["parameters"]["FTP_URL"] == cleanup_publisher_preset["parameters"]["FTP_URL"]
        assert response.json["items"][0]["parameters"]["NETWORK_TIMEOUT"] == 17

    def test_delete_publisher_preset(self, client, auth_header, cleanup_publisher_preset, app):
        from core.model.publisher_preset import PublisherPreset

        publisher_preset_id = cleanup_publisher_preset["id"]
        with app.app_context():
            if not PublisherPreset.get(publisher_preset_id):
                PublisherPreset.add(cleanup_publisher_preset)
        response = self.assert_delete_ok(client, uri=f"publishers-presets/{publisher_preset_id}", auth_header=auth_header)
        assert response.json["message"] == "PublisherPreset deleted"


class TestAttributes(BaseTest):
    base_uri = "/api/config"

    def test_get_attributes_is_forbidden_for_non_admin_user(self, client, auth_header_user_permissions):
        response = client.get(self.concat_url("attributes"), headers=auth_header_user_permissions)
        assert response.status_code == 403
        assert response.get_json() == {"error": "forbidden"}

    def test_create_attribute(self, client, auth_header, cleanup_attribute):
        response = self.assert_post_ok(client, uri="attributes", json_data=cleanup_attribute, auth_header=auth_header)
        assert response.json["id"] == cleanup_attribute["id"]
        assert response.json["message"] == "Attribute added"

    def test_modify_attribute(self, client, auth_header, cleanup_attribute):
        attribute_data = {"name": "Attributify McAttributeFace"}
        attribute_id = cleanup_attribute["id"]
        response = self.assert_put_ok(client, uri=f"attributes/{attribute_id}", json_data=attribute_data, auth_header=auth_header)
        assert response.json["id"] == attribute_id

    def test_get_attribute(self, client, auth_header, cleanup_attribute):
        attribute_id = cleanup_attribute["id"]
        response = self.assert_get_ok(client, uri=f"attributes/{attribute_id}", auth_header=auth_header)
        assert response.json["id"] == attribute_id

    def test_delete_attribute(self, client, auth_header, cleanup_attribute, app):
        from core.model.attribute import Attribute

        attribute_id = cleanup_attribute["id"]
        with app.app_context():
            if not Attribute.get(attribute_id):
                Attribute.add(cleanup_attribute.copy())
        response = self.assert_delete_ok(client, uri=f"attributes/{attribute_id}", auth_header=auth_header)
        assert response.json["message"] == "Attribute deleted"

    @pytest.mark.parametrize("method", ["put", "post"])
    def test_rejects_option_of_other_attribute(self, client, auth_header, isolated_commits, method):
        option = {"value": "high", "description": "", "index": 0}
        data = {"description": "", "type": "ENUM", "attribute_enums": [option]}

        a = self.assert_post_ok(client, "attributes", {**data, "name": "A"}, auth_header).json["id"]
        b = self.assert_post_ok(client, "attributes", {**data, "name": "B"}, auth_header).json["id"]

        a_before = self.assert_get_ok(client, f"attributes/{a}", auth_header).json
        b_before = self.assert_get_ok(client, f"attributes/{b}", auth_header).json

        stolen = {**a_before["attribute_enums"][0], "attribute_id": b}
        payload = {**data, "name": "refused", "attribute_enums": [option, stolen]}

        if method == "put":
            response = client.put(self.concat_url(f"attributes/{b}"), json=payload, headers=auth_header)
        else:
            response = client.post(self.concat_url("attributes"), json=payload, headers=auth_header)

        assert response.status_code == 400
        assert response.json == {"error": "An option with this ID already belongs to another attribute."}
        assert self.assert_get_ok(client, f"attributes/{a}", auth_header).json == a_before
        assert self.assert_get_ok(client, f"attributes/{b}", auth_header).json == b_before
        assert self.assert_get_ok(client, "attributes?search=refused", auth_header).json["items"] == []

        # B can still edit its own option, and a foreign attribute_id in the request is ignored
        own = {**b_before["attribute_enums"][0], "value": "low"}
        self.assert_put_ok(client, f"attributes/{b}", {"attribute_enums": [{**own, "attribute_id": a}]}, auth_header)
        assert self.assert_get_ok(client, f"attributes/{b}", auth_header).json["attribute_enums"] == [own]


class TestTokenUsageConfigApi(BaseTest):
    base_uri = "/api/config"

    def test_token_usage_sums_daily_buckets(self, app, client, auth_header, auth_header_user_permissions):
        from datetime import datetime
        from decimal import Decimal

        from core.managers.db_manager import db
        from core.model.token_usage import TokenUsage

        common = {"llm_endpoint_id": "endpoint-1", "endpoint_name": "Provider", "model": "model-a"}
        with app.app_context():
            db.session.add_all(
                [
                    TokenUsage(
                        created=datetime(2020, 1, 1, 8),
                        feature="chat",
                        input_tokens=100,
                        cached_input_tokens=40,
                        output_tokens=20,
                        provider_cost=Decimal("0.0000058"),
                        **common,
                    ),
                    TokenUsage(created=datetime(2020, 1, 1, 23, 59), feature="chat", input_tokens=50, output_tokens=5, **common),
                    TokenUsage(created=datetime(2020, 1, 1, 12), feature="chat", **common),
                    TokenUsage(created=datetime(2020, 1, 2, 9), feature="clustering", input_tokens=7, output_tokens=1, **common),
                    TokenUsage(created=datetime(2020, 1, 3), feature="chat", input_tokens=1, output_tokens=1, **common),
                    TokenUsage(
                        created=datetime(2020, 1, 3, 12),
                        feature="chat",
                        input_tokens=1,
                        output_tokens=1,
                        **{**common, "endpoint_name": "Provider renamed"},
                    ),
                ]
            )
            db.session.commit()
        try:
            response = self.assert_get_ok(client, uri="token-usage?from=2020-01-01&to=2020-01-02", auth_header=auth_header)
            assert response.json["buckets"] == [
                {
                    "day": "2020-01-01",
                    "key": "chat",
                    "llm_endpoint_id": None,
                    "input_tokens": 150,
                    "cached_input_tokens": 40,
                    "output_tokens": 25,
                    "reasoning_tokens": None,
                    "provider_cost": 0.0000058,
                    "calls": 3,
                    "calls_without_usage": 1,
                },
                {
                    "day": "2020-01-02",
                    "key": "clustering",
                    "llm_endpoint_id": None,
                    "input_tokens": 7,
                    "cached_input_tokens": None,
                    "output_tokens": 1,
                    "reasoning_tokens": None,
                    "provider_cost": None,
                    "calls": 1,
                    "calls_without_usage": 0,
                },
            ]
            by_endpoint = self.assert_get_ok(
                client, uri="token-usage?from=2020-01-01&to=2020-01-03&group_by=endpoint", auth_header=auth_header
            )
            assert [(bucket["key"], bucket["llm_endpoint_id"], bucket["calls"]) for bucket in by_endpoint.json["buckets"]] == [
                ("Provider", "endpoint-1", 3),
                ("Provider", "endpoint-1", 1),
                # A rename on the same day stays in one bucket.
                ("Provider renamed", "endpoint-1", 2),
            ]
            assert client.get(self.concat_url("token-usage?group_by=user"), headers=auth_header).status_code == 400
            earliest = self.assert_get_ok(client, uri="token-usage?to=2000-01-01", auth_header=auth_header)
            assert (earliest.json["start"], earliest.json["buckets"]) == ("2000-01-01", [])
            for edge_day in ("9999-12-31", "0001-01-01"):
                assert client.get(self.concat_url(f"token-usage?to={edge_day}"), headers=auth_header).status_code == 400
            assert client.get(self.concat_url("token-usage"), headers=auth_header_user_permissions).status_code == 403
        finally:
            with app.app_context():
                db.session.execute(db.delete(TokenUsage))
                db.session.commit()
