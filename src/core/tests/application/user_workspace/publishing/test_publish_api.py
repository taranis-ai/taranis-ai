import base64
from datetime import UTC, datetime
from unittest.mock import Mock
from urllib.parse import quote
from uuid import uuid4

import pytest

from tests.application.support.api_test_base import BaseTest


@pytest.fixture
def product_type_change_resources(app):
    from core.managers.db_manager import db
    from core.model.product import Product
    from core.model.product_type import ProductType
    from core.model.report_item import ReportItem
    from core.model.report_item_type import ReportItemType

    with app.app_context():
        report_type = ReportItemType.get_by_title("Disinformation")
        initial_type = ProductType.filter_by_title("Default html tailwindcss Presenter")
        compatible_type = ProductType.filter_by_title("Default TEXT Presenter")
        incompatible_type = ProductType.filter_by_title("CERT Daily Report")
        assert report_type and initial_type and compatible_type and incompatible_type

        report = ReportItem(title="Product type change report", report_item_type_id=report_type.id)
        untyped_report = ReportItem(title="Legacy untyped product report", report_item_type_id=None)
        db.session.add_all([report, untyped_report])
        db.session.flush()
        product = Product(
            title="Product type change product",
            product_type_id=initial_type.id,
            report_items=[report.id],
        )
        product.render_result = base64.b64encode(b"Old product render").decode()
        product.last_rendered = datetime.now(UTC).replace(tzinfo=None)
        product.last_published_url = f"/reports/{product.id}"
        db.session.add(product)
        db.session.commit()

        yield {
            "product_id": product.id,
            "product_title": product.title,
            "initial_type_id": initial_type.id,
            "report_id": report.id,
            "untyped_report_id": untyped_report.id,
            "compatible_type_id": compatible_type.id,
            "incompatible_type_id": incompatible_type.id,
        }

        Product.delete(product.id)
        ReportItem.delete(report.id)
        ReportItem.delete(untyped_report.id)


class TestPublishApi(BaseTest):
    base_uri = "/api/publish"

    @pytest.mark.parametrize("column", ["title", "created", "type", "report_items"])
    @pytest.mark.parametrize("direction", ["asc", "desc"])
    def test_product_search_and_sorts_apply_before_pagination(self, client, session, auth_header, column, direction):
        from core.model.product import Product
        from core.model.product_type import ProductType
        from core.model.report_item import ReportItem

        prefix = uuid4().hex
        originals = [ProductType.filter_by_title("Default PDF Presenter"), ProductType.filter_by_title("CERT Daily Report")]
        types = [
            ProductType(f"{prefix} Type {index}", original.type, parameters=original.parameters) for index, original in enumerate(originals)
        ]
        session.add_all(types)
        session.flush()
        reports = [ReportItem(f"{prefix} Report {index}", None) for index in range(2)]
        session.add_all(reports)
        session.flush()
        products = [Product(f"{prefix} {title}", types[index % 2].id, description=prefix) for index, title in enumerate(["z", "a", "a", "m"])]
        for product, count in zip(products, [0, 2, 1, 0], strict=True):
            product.report_items = reports[:count]
            product.created = datetime(2026, 1, 1)
        session.add_all(products)
        session.flush()
        sort_key = {
            "title": lambda item: item.title,
            "created": lambda item: item.created,
            "type": lambda item: item.product_type.type,
            "report_items": lambda item: len(item.report_items),
        }[column]
        expected = sorted(products, key=lambda item: (sort_key(item), item.id), reverse=direction == "desc")
        data = self.assert_get_ok(client, f"products?search={prefix}&order={column}_{direction}&limit=2&page=2", auth_header).get_json()
        assert data["total_count"] == 4
        assert [item["id"] for item in data["items"]] == [item.id for item in expected[2:]]
        data = self.assert_get_ok(client, f"products?search={quote(types[0].title)}", auth_header).get_json()
        assert data["total_count"] == 2
        assert {item["id"] for item in data["items"]} == {item.id for item in products if item.product_type_id == types[0].id}

    def test_product_copy_metadata_omits_render_and_preserves_reports(self, client, auth_header, product_type_change_resources):
        product_id = product_type_change_resources["product_id"]
        full = self.assert_get_ok(client, f"products/{product_id}", auth_header).get_json()
        metadata = self.assert_get_ok(client, f"product-metadata/{product_id}", auth_header).get_json()
        assert full.pop("render_result") == base64.b64encode(b"Old product render").decode()
        assert full.pop("render_access_warning") is None
        assert full.pop("render_error") is None
        assert metadata == full

    def test_product_type_choices_filter_by_all_selected_reports(self, client, session, auth_header):
        from core.model.product import Product
        from core.model.product_type import ProductType
        from core.model.report_item import ReportItem
        from core.model.report_item_type import ReportItemType

        prefix = uuid4().hex
        report_types = [ReportItemType(f"{prefix} {index}") for index in range(2)]
        session.add_all(report_types)
        session.flush()
        reports = [ReportItem(f"{prefix} {index}", report_type.id) for index, report_type in enumerate(report_types)]
        untyped = ReportItem(f"{prefix} untyped", None)
        session.add_all([*reports, untyped])
        original = ProductType.filter_by_title("Default TEXT Presenter")
        types = [ProductType(f"{prefix} {index}", original.type, parameters=original.parameters) for index in range(4)]
        for item, supported in zip(types, [report_types[:1], report_types[1:], report_types, []], strict=True):
            item.report_types = supported
        session.add_all(types)
        session.flush()

        choices = self.assert_get_ok(client, "product-type-choices", auth_header).get_json()["items"]
        full = self.assert_get_ok(client, "product-types", auth_header).get_json()["items"]
        assert choices == sorted([{"id": item["id"], "title": item["title"]} for item in full], key=lambda item: (item["title"], item["id"]))
        type_ids = {item.id for item in types}
        response = client.get(
            self.concat_url("product-type-choices"),
            headers=auth_header,
            query_string={"report_ids": [reports[0].id, reports[1].id, reports[0].id, untyped.id]},
        )
        assert response.status_code == 200
        assert {item["id"] for item in response.json["items"]} & type_ids == {types[2].id}

        response = client.get(
            self.concat_url("product-type-choices"), headers=auth_header, query_string={"report_ids": [reports[0].id, str(uuid4())]}
        )
        assert response.status_code == 404
        assert response.json == {"error": "Selected reports not found or not accessible"}

        creation_id = str(uuid4())
        payload = {"id": creation_id, "title": "Selected reports product", "report_items": [reports[0].id, untyped.id]}
        missing = client.post(self.concat_url("products"), headers=auth_header, json={**payload, "product_type_id": str(uuid4())})
        assert missing.status_code == 404
        assert missing.json == {"error": "Product type not found"}
        incompatible = client.post(self.concat_url("products"), headers=auth_header, json={**payload, "product_type_id": types[1].id})
        assert incompatible.status_code == 400
        assert incompatible.json == {"error": "Selected product type does not support the selected reports"}
        assert Product.get(creation_id) is None

        created = self.assert_post_ok(client, "products", auth_header=auth_header, json_data={**payload, "product_type_id": types[2].id})
        assert created.json["id"] == creation_id
        assert set(created.json["product"]["report_items"]) == set(payload["report_items"])

    def test_post_Product(self, client, auth_header, cleanup_product):
        """
        This test queries the /api/publish/products endpoint with a POST request.
        It expects a valid data and a valid status-code
        """
        response = self.assert_post_ok(client, "products", auth_header=auth_header, json_data=cleanup_product)
        assert response.get_json()["id"] == cleanup_product["id"]

    def test_get_Products(self, client, auth_header, cleanup_product, app):
        """
        This test queries the /api/publish/products endpoint.
        It expects a valid data and a valid status-code
        """
        response = self.assert_get_ok(client, "products", auth_header)
        assert response.get_json()["total_count"] == 1
        assert response.get_json()["items"][0]["title"] == cleanup_product["title"]

        from sqlalchemy import inspect

        from core.managers.db_manager import db
        from core.model.product import Product

        with app.app_context():
            db.session.remove()
            product = Product.get(cleanup_product["id"])
            assert product is not None
            assert "render_result" not in product.to_dict()
            assert "render_result" in inspect(product).unloaded
            assert "render_result" in product.to_detail_dict()

    def test_product_type_change_respects_selected_report_types(
        self, client, auth_header, product_type_change_resources, publish_publisher_preset
    ):
        update_payload = {
            "title": product_type_change_resources["product_title"],
            "product_type_id": product_type_change_resources["compatible_type_id"],
            "report_items": [
                product_type_change_resources["report_id"],
                product_type_change_resources["untyped_report_id"],
            ],
        }

        product_url = self.concat_url(f"products/{product_type_change_resources['product_id']}")
        same_type_response = client.put(
            product_url,
            headers=auth_header,
            json={**update_payload, "product_type_id": product_type_change_resources["initial_type_id"]},
        )
        assert same_type_response.status_code == 200
        saved_product = same_type_response.get_json()["product"]
        assert saved_product["render_result"] is None
        assert saved_product["last_rendered"] is None
        assert saved_product["last_published_url"] == f"/reports/{product_type_change_resources['product_id']}"
        premature_publish = client.post(f"{product_url}/publishers/{publish_publisher_preset['id']}", headers=auth_header)
        assert premature_publish.status_code == 409
        assert premature_publish.json == {"error": "Product has no current render. Wait for rendering to finish, then try publishing again."}

        compatible_response = client.put(product_url, headers=auth_header, json=update_payload)
        assert compatible_response.status_code == 200
        compatible_product = compatible_response.get_json()["product"]
        assert compatible_product["product_type_id"] == product_type_change_resources["compatible_type_id"]
        assert compatible_product["render_result"] is None
        assert compatible_product["last_rendered"] is None
        assert compatible_product["last_published_url"] is None

        update_payload["product_type_id"] = product_type_change_resources["incompatible_type_id"]
        incompatible_response = client.put(product_url, headers=auth_header, json=update_payload)
        assert incompatible_response.status_code == 400
        assert incompatible_response.get_json() == {"error": "Selected product type does not support the selected reports"}

        update_payload["report_items"] = []
        no_report_response = client.put(product_url, headers=auth_header, json=update_payload)
        assert no_report_response.status_code == 200
        assert no_report_response.get_json()["product"]["product_type_id"] == product_type_change_resources["incompatible_type_id"]

    def test_product_type_change_rejects_type_hidden_by_acl(self, app, client, auth_header_user_permissions, product_type_change_resources):
        from core.managers.db_manager import db
        from core.model.product import Product
        from core.model.role import Role
        from core.model.role_based_access import ItemType, RoleBasedAccess
        from tests.application.support.rbac import grant_acl

        with app.app_context():
            current_type_acl = grant_acl(Role.filter_by_name("User"), ItemType.PRODUCT_TYPE, product_type_change_resources["initial_type_id"])
            current_type_acl_id = current_type_acl.id
            admin_role = Role.filter_by_name("Admin")
            assert admin_role is not None
            acl = RoleBasedAccess(
                name=f"product-type-acl-{uuid4()}",
                description="Restrict product type to administrators",
                item_type=ItemType.PRODUCT_TYPE,
                item_id=product_type_change_resources["compatible_type_id"],
                roles=[admin_role.id],
                read_only=True,
                enabled=True,
            )
            db.session.add(acl)
            db.session.commit()
            acl_id = acl.id

        try:
            creation_id = str(uuid4())
            created = client.post(
                self.concat_url("products"),
                headers=auth_header_user_permissions,
                json={
                    "id": creation_id,
                    "title": "Forbidden product",
                    "product_type_id": product_type_change_resources["compatible_type_id"],
                    "report_items": [],
                },
            )
            assert created.status_code == 403
            assert created.json == {"error": "User does not have access to this product type"}
            with app.app_context():
                assert Product.get(creation_id) is None

            response = client.put(
                self.concat_url(f"products/{product_type_change_resources['product_id']}"),
                headers=auth_header_user_permissions,
                json={
                    "title": product_type_change_resources["product_title"],
                    "product_type_id": product_type_change_resources["compatible_type_id"],
                    "report_items": [],
                },
            )

            assert response.status_code == 403
            assert response.get_json() == {"error": "User does not have access to this product type"}
            with app.app_context():
                product = Product.get(product_type_change_resources["product_id"])
                assert product is not None
                assert product.product_type_id == product_type_change_resources["initial_type_id"]
        finally:
            with app.app_context():
                RoleBasedAccess.delete(current_type_acl_id)
                if RoleBasedAccess.get(acl_id):
                    RoleBasedAccess.delete(acl_id)

    def test_rendered_product_download_returns_attachment(self, app, client, auth_header, pdf_product):
        from core.model.task import Task

        file_bytes = b"This is a pdf"
        pdf_product.update_render(base64.b64encode(file_bytes).decode())
        expected_filename = f"Test Product_{datetime.now(UTC).strftime('%d-%m-%Y_%H-%M')}.pdf"

        task = Task.add({"id": f"presenter_task_{pdf_product.id}", "task": "presenter_task", "status": "FAILURE", "result": {}})
        try:
            response = client.get(self.concat_url(f"products/{pdf_product.id}/render"), headers=auth_header)
        finally:
            Task.delete(task.id)
        assert response.status_code == 200
        assert response.data == file_bytes
        assert response.mimetype == "application/pdf"
        assert response.headers.get("Content-Disposition") == f'attachment; filename="{expected_filename}"'

    def test_taranis_publish_stores_and_serves_report_without_authentication(
        self, app, client, auth_header, api_header, monkeypatch, pdf_product, tmp_path
    ):
        invalidations = []

        def capture_invalidation(status, **kwargs):
            invalidations.append((status, kwargs))

        file_bytes = b"Public report"
        pdf_product.last_published_url = "https://previous.example/report.pdf"
        pdf_product.update_render(base64.b64encode(file_bytes).decode())
        monkeypatch.chdir(tmp_path)
        monkeypatch.setitem(app.config, "DATA_FOLDER", "taranis_data")
        monkeypatch.setattr("core.api.worker.invalidate_frontend_cache_on_success", capture_invalidation)

        unauthorized_response = client.post(f"/api/worker/products/{pdf_product.id}/publish")
        assert unauthorized_response.status_code == 401

        publish_response = client.post(f"/api/worker/products/{pdf_product.id}/publish", headers=api_header)
        assert publish_response.status_code == 200
        assert publish_response.get_json()["url"] == f"/reports/{pdf_product.id}"
        assert (tmp_path / "taranis_data" / "published-reports" / pdf_product.id).read_bytes() == file_bytes
        assert pdf_product.last_published_url == f"/reports/{pdf_product.id}"
        assert invalidations == [
            (
                200,
                {
                    "scopes": ("publish_views",),
                    "object_ids": {"product": pdf_product.id},
                },
            )
        ]

        from core.managers.db_manager import db

        db.session.expire_all()
        detail_response = client.get(self.concat_url(f"products/{pdf_product.id}"), headers=auth_header)
        assert detail_response.status_code == 200
        assert detail_response.get_json()["last_published_url"] == f"/reports/{pdf_product.id}"

        public_response = client.get(f"/reports/{pdf_product.id}")
        assert public_response.status_code == 200
        assert public_response.data == file_bytes
        assert public_response.mimetype == "application/pdf"
        assert public_response.headers["Content-Security-Policy"] == "sandbox allow-scripts allow-downloads"
        assert public_response.headers["X-Content-Type-Options"] == "nosniff"

    def test_product_list_contains_distinct_story_count(self, client, session, auth_header):
        """Product lists count each story once and sort by that count."""
        from core.model.product import Product
        from core.model.product_type import ProductType
        from core.model.report_item import ReportItem
        from core.model.story import Story

        prefix = uuid4().hex
        product_type = ProductType.filter_by_title("Default PDF Presenter")
        stories = [Story(title=f"{prefix} Story {i}") for i in range(3)]
        session.add_all(stories)
        session.flush()

        report_a = ReportItem(f"{prefix} Report A", None)
        report_b = ReportItem(f"{prefix} Report B", None)
        report_a.stories = [stories[0], stories[1]]
        report_b.stories = [stories[1], stories[2]]  # stories[1] is shared
        session.add_all([report_a, report_b])
        session.flush()

        with_stories = Product(f"{prefix} with", product_type.id)
        with_stories.report_items = [report_a, report_b]
        without_stories = Product(f"{prefix} without", product_type.id)
        session.add_all([with_stories, without_stories])
        session.flush()

        data = self.assert_get_ok(client, f"products?search={prefix}&order=story_count_desc", auth_header).get_json()
        counts = {item["id"]: item["story_count"] for item in data["items"]}
        assert counts == {with_stories.id: 3, without_stories.id: 0}
        assert data["items"][0]["id"] == with_stories.id

    def test_product_story_counts_exclude_inaccessible_reports(self, app):
        """Stories only linked through reports hidden by report type ACL are not counted for that user."""
        from core.managers.db_manager import db
        from core.model.product import Product
        from core.model.product_type import ProductType
        from core.model.report_item import ReportItem
        from core.model.report_item_type import ReportItemType
        from core.model.role import Role, TLPLevel
        from core.model.role_based_access import ItemType, RoleBasedAccess
        from core.model.story import Story
        from tests.application.support.rbac import grant_acl

        with app.app_context():
            prefix = uuid4().hex
            visible_type = ReportItemType.get_by_title("OSINT Report")
            hidden_type = ReportItemType.get_by_title("CERT Report")
            product_type = ProductType.filter_by_title("Default PDF Presenter")
            user_role = Role.filter_by_name("User")
            assert visible_type and hidden_type and product_type and user_role

            stories = [Story(title=f"{prefix} Story {i}") for i in range(3)]
            db.session.add_all(stories)
            db.session.flush()
            visible_report = ReportItem(f"{prefix} visible", visible_type.id)
            visible_report.stories = stories[:2]
            hidden_report = ReportItem(f"{prefix} hidden", hidden_type.id)
            hidden_report.stories = stories[1:]
            db.session.add_all([visible_report, hidden_report])
            db.session.flush()
            product = Product(f"{prefix} product", product_type.id)
            product.report_items = [visible_report, hidden_report]
            db.session.add(product)
            db.session.commit()
            product_id, report_ids, story_ids = product.id, [visible_report.id, hidden_report.id], [story.id for story in stories]
            acl_id = grant_acl(user_role, ItemType.REPORT_ITEM_TYPE, visible_type.id).id

            user = Mock(roles=[user_role])
            user.get_permissions.return_value = []
            user.get_highest_tlp.return_value = TLPLevel.RED
            try:
                assert Product.get_story_counts([product_id]) == {product_id: 3}
                assert Product.get_story_counts([product_id], user) == {product_id: 2}
            finally:
                RoleBasedAccess.delete(acl_id)
                Product.delete(product_id)
                for report_id in report_ids:
                    ReportItem.delete(report_id)
                for story_id in story_ids:
                    if story := Story.get(story_id):
                        db.session.delete(story)
                db.session.commit()

    def test_failed_taranis_publish_keeps_previous_url(self, app, monkeypatch, pdf_product, tmp_path):
        from core.managers.db_manager import db
        from core.service.product import ProductService

        previous_url = "https://previous.example/report.pdf"
        pdf_product.last_published_url = previous_url
        pdf_product.update_render(base64.b64encode(b"Public report").decode())
        monkeypatch.setitem(app.config, "DATA_FOLDER", str(tmp_path))

        def fail_replace(self, target):
            raise OSError("storage unavailable")

        monkeypatch.setattr("core.service.product.Path.replace", fail_replace)

        with pytest.raises(OSError, match="storage unavailable"):
            ProductService.publish_to_taranis(pdf_product.id)

        db.session.refresh(pdf_product)
        assert pdf_product.last_published_url == previous_url

    def test_unknown_public_report_returns_not_found(self, client):
        response = client.get("/reports/00000000-0000-0000-0000-000000000000")
        assert response.status_code == 404

    @pytest.mark.parametrize("product_id", ["..", "<script>alert(1)</script>"])
    def test_untrusted_product_ids_are_not_used_in_paths_or_responses(self, app, client, api_header, monkeypatch, product_id, tmp_path):
        monkeypatch.setitem(app.config, "DATA_FOLDER", str(tmp_path))
        encoded_product_id = quote(product_id, safe="")

        publish_response = client.post(f"/api/worker/products/{encoded_product_id}/publish", headers=api_header)
        public_response = client.get(f"/reports/{encoded_product_id}")

        assert publish_response.status_code == 404
        assert public_response.status_code == 404
        assert product_id not in publish_response.get_data(as_text=True)
        assert product_id not in public_response.get_data(as_text=True)
        assert not (tmp_path / "published-reports").exists()

    def test_get_publisher_presets(self, client, auth_header, publish_publisher_preset):
        response = self.assert_get_ok(client, f"publisher-presets?search={publish_publisher_preset['name']}", auth_header)

        assert response.get_json()["items"][0]["id"] == publish_publisher_preset["id"]
        assert response.get_json()["items"][0]["name"] == publish_publisher_preset["name"]
        assert response.get_json()["items"][0]["type"] == publish_publisher_preset["type"]
        assert response.get_json()["items"][0]["description"] == publish_publisher_preset["description"]
        assert "parameters" not in response.get_json()["items"][0]

    def test_default_taranis_publisher_is_always_available(self, client, auth_header):
        from core.model.publisher_preset import PublisherPreset

        response = self.assert_get_ok(client, "publisher-presets?search=Taranis+Publisher", auth_header)

        assert response.get_json()["items"] == [
            {
                "id": PublisherPreset.DEFAULT_TARANIS_ID,
                "name": "Taranis Publisher",
                "description": "Publisher for making products publicly available in Taranis",
                "type": "taranis_publisher",
            }
        ]

    def test_default_taranis_publisher_cannot_be_deleted(self, client, auth_header):
        from core.model.publisher_preset import PublisherPreset

        response = client.delete(f"/api/config/publishers-presets/{PublisherPreset.DEFAULT_TARANIS_ID}", headers=auth_header)

        assert response.status_code == 400
        assert response.get_json() == {"error": "The default Taranis publisher cannot be deleted"}

    def test_get_publisher_preset_detail(self, client, auth_header, publish_publisher_preset):
        response = self.assert_get_ok(client, f"publisher-presets/{publish_publisher_preset['id']}", auth_header)

        assert response.get_json()["id"] == publish_publisher_preset["id"]
        assert response.get_json()["name"] == publish_publisher_preset["name"]
        assert response.get_json()["type"] == publish_publisher_preset["type"]
        assert response.get_json()["description"] == publish_publisher_preset["description"]
        assert "parameters" not in response.get_json()


def test_default_taranis_publisher_is_restored_when_missing(session):
    from core.managers.db_manager import db
    from core.managers.db_seed_manager import pre_seed_update
    from core.model.publisher_preset import PublisherPreset

    db.session.execute(db.delete(PublisherPreset).where(PublisherPreset.id == PublisherPreset.DEFAULT_TARANIS_ID))
    db.session.commit()

    pre_seed_update(db.engine)
    pre_seed_update(db.engine)

    restored = PublisherPreset.get(PublisherPreset.DEFAULT_TARANIS_ID)
    count = db.session.scalar(
        db.select(db.func.count()).select_from(PublisherPreset).where(PublisherPreset.id == PublisherPreset.DEFAULT_TARANIS_ID)
    )
    assert restored is not None
    assert restored.id == PublisherPreset.DEFAULT_TARANIS_ID
    assert count == 1


def test_default_taranis_publisher_recovers_from_concurrent_insert(session, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    from core.managers.db_manager import db
    from core.model.publisher_preset import PublisherPreset

    db.session.execute(db.delete(PublisherPreset).where(PublisherPreset.id == PublisherPreset.DEFAULT_TARANIS_ID))
    db.session.commit()
    add = PublisherPreset.add

    def add_then_conflict(data):
        add(data)
        raise IntegrityError("insert", {}, Exception("duplicate key"))

    monkeypatch.setattr(PublisherPreset, "add", staticmethod(add_then_conflict))

    preset = PublisherPreset.ensure_default_taranis()

    assert preset.id == PublisherPreset.DEFAULT_TARANIS_ID
