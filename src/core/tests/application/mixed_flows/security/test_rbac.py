import uuid
from unittest.mock import Mock

import pytest

from core.managers.db_manager import db
from core.model.role import TLPLevel
from tests.application.support.rbac import (
    admin_ops_user,
    create_rbac_report_item,
    create_rbac_source_group,
    create_rbac_source_story,
    grant_acl,
    visible_story_ids,
)


class TestRBAC:
    def test_tag_filter_candidates_require_visible_non_report_tags_before_limit(
        self, client, session, auth_header_user_permissions, monkeypatch
    ):
        from core.model.filter_data import FilterData
        from core.model.news_item_attribute import NewsItemAttribute
        from core.model.role import Role
        from core.model.role_based_access import ItemType

        visible_source, _, visible_item = create_rbac_source_story("filter-visible")
        _, _, acl_hidden_item = create_rbac_source_story("filter-acl-hidden")
        tlp_source, tlp_story, tlp_hidden_item = create_rbac_source_story("filter-tlp-hidden")
        role = Role.filter_by_name("User")
        role.tlp_level = TLPLevel.CLEAR
        grant_acl(role, ItemType.OSINT_SOURCE, visible_source.id)
        grant_acl(role, ItemType.OSINT_SOURCE, tlp_source.id)
        tlp_story.upsert_attribute(NewsItemAttribute("tlp_override", "red"))
        tlp_story.refresh_tlp()
        visible_item.set_tags([{"name": "10-public"}, {"name": "11-shared"}, {"name": "02-report-collision", "tag_type": "report_auto"}])
        acl_hidden_item.set_tags([{"name": "00-acl-hidden"}, {"name": "02-report-collision"}, {"name": "11-shared"}])
        tlp_hidden_item.set_tags([{"name": "01-tlp-hidden"}, {"name": "11-shared", "tag_type": "actor"}])
        db.session.commit()
        monkeypatch.setattr(FilterData, "LIST_LIMIT", 2)

        response = client.get("/api/assess/filter-lists", headers=auth_header_user_permissions)
        assert response.status_code == 200
        assert response.json["tags"] == ["10-public", "11-shared"]

        response = client.get("/api/assess/taglist", headers=auth_header_user_permissions, query_string={"limit": 2})
        assert response.status_code == 200
        assert response.json == [{"name": "10-public", "story_count": 1}, {"name": "11-shared", "story_count": 1}]

    def test_hrag_assertions_require_live_acl_item_tlp_and_every_path_support(self, session):
        from models.hrag import EvidenceReference

        from core.model.hrag import HragGeneration, HragIndex
        from core.model.news_item_attribute import NewsItemAttribute
        from core.model.role import Role
        from core.model.role_based_access import ItemType
        from core.model.user import User
        from core.service.hrag.indexing import fingerprint
        from core.service.hrag.retrieval import authorized_indexes, evidence_from_reference

        source, _story, item = create_rbac_source_story("hrag-visible")
        hidden_source, _hidden_story, hidden_item = create_rbac_source_story("hrag-hidden")
        role = Role.filter_by_name("User")
        role.tlp_level = TLPLevel.CLEAR
        user = User.find_by_name("user")
        grant_acl(role, ItemType.OSINT_SOURCE, source.id)
        generation = HragGeneration.from_dict(
            {
                "id": "security-embedding",
                "pipeline": "embedding",
                "config": {"limit": 10000, "chunking": {"enabled": True, "size": 2000, "overlap": 200}},
                "active": True,
                "cursor": "",
                "scanned": True,
            }
        )
        db.session.add(generation)
        indexes = []
        for news_item in (item, hidden_item):
            index_record = HragIndex.from_dict(
                {
                    "news_item_id": news_item.id,
                    "generation_id": generation.id,
                    "fingerprint": fingerprint(news_item, generation),
                    "status": "ready",
                    "result": None,
                    "revision": f"revision-{news_item.id}",
                }
            )
            db.session.add(index_record)
            indexes.append(index_record)
        db.session.commit()
        reference = EvidenceReference(
            citation="V1", index_id=indexes[0].id, fingerprint=indexes[0].fingerprint, support_ids=[indexes[1].graph_key], chunk_index=0
        )
        allowed = authorized_indexes(user)
        assert indexes[0].id in allowed and indexes[1].id not in allowed
        assert evidence_from_reference(reference, allowed) is None
        acl = grant_acl(role, ItemType.OSINT_SOURCE, hidden_source.id)
        db.session.commit()
        assert evidence_from_reference(reference, authorized_indexes(user)) is not None
        hidden_item.story_id = item.story_id
        item.language, hidden_item.language = "en", "de"
        group = create_rbac_source_group("hrag-source-filter", [hidden_source])
        assert set(authorized_indexes(user, filters={"source": [source.id]})) == {indexes[0].id}
        assert set(authorized_indexes(user, filters={"source": [source.id], "group": [group.id], "language": ["DE"]})) == {indexes[1].id}
        hidden_item.upsert_attribute(NewsItemAttribute("TLP", "red"))
        db.session.commit()
        assert evidence_from_reference(reference, authorized_indexes(user)) is None
        hidden_item.find_attribute_by_key("TLP").value = "clear"
        acl.item_id = "revoked"
        db.session.commit()
        assert evidence_from_reference(reference, authorized_indexes(user)) is None

    def test_export_and_conflicts_require_read_access_to_every_item(self, client, session, auth_header_user_permissions, api_header):
        from core.model.news_item_attribute import NewsItemAttribute
        from core.model.role import Role
        from core.model.role_based_access import ItemType
        from core.model.story import Story
        from core.model.story_conflict import StoryConflict

        source, story, _ = create_rbac_source_story("export-allowed")
        other_source, other_story, other_item = create_rbac_source_story("export-other")
        role = Role.filter_by_name("User")
        role.tlp_level = TLPLevel.CLEAR
        grant_acl(role, ItemType.OSINT_SOURCE, source.id, read_only=True)
        incoming = {"id": story.id, "conflict": True, "news_items": [other_item.to_dict()]}
        assert client.post("/api/worker/stories", headers=api_header, json=incoming).status_code == 409
        conflicts = "/api/connectors/conflicts/stories"
        detail = f"{conflicts}/{story.id}"
        assert client.get(detail, headers=auth_header_user_permissions).status_code == 404
        assert not client.get(conflicts, headers=auth_header_user_permissions).json["conflicts"]
        assert client.get("/api/dashboard", headers=auth_header_user_permissions).json["items"][0]["story_conflict_count"] == 0
        endpoint = "/api/assess/stories/export"

        for ids in ([story.id, "missing"], [story.id, other_story.id]):
            response = client.get(endpoint, headers=auth_header_user_permissions, query_string={"story_ids": ids})
            assert response.status_code == 404
            assert response.json == {"error": "One or more selected stories are unavailable"}
            assert "Content-Disposition" not in response.headers

        other_acl = grant_acl(role, ItemType.OSINT_SOURCE, other_source.id, read_only=True)
        form = client.get(detail, headers=auth_header_user_permissions)
        assert form.status_code == 200
        assert client.get("/api/dashboard", headers=auth_header_user_permissions).json["items"][0]["story_conflict_count"] == 1
        decision = {"version": form.json["version"], "resolution": {"title": "Denied"}}
        assert client.put(detail, headers=auth_header_user_permissions, json=decision).status_code == 403
        StoryConflict.delete(story.id)
        response = client.get(
            endpoint, headers=auth_header_user_permissions, query_string={"story_ids": [other_story.id, story.id, other_story.id]}
        )
        assert response.status_code == 200
        assert response.json["total_count"] == 2
        assert [exported["id"] for exported in response.json["items"]] == [other_story.id, story.id]

        Story.group_stories([story.id, other_story.id])
        other_acl.item_id = "unrelated-source"
        db.session.commit()
        response = client.get(endpoint, headers=auth_header_user_permissions, query_string={"story_ids": story.id})
        assert response.status_code == 404
        assert response.json == {"error": "One or more selected stories are unavailable"}
        other_acl.item_id = other_source.id
        for target in (story, other_item):
            target.upsert_attribute(NewsItemAttribute(key="TLP", value="red"))
            db.session.commit()
            response = client.get(endpoint, headers=auth_header_user_permissions, query_string={"story_ids": story.id})
            assert response.status_code == 404
            assert response.json == {"error": "One or more selected stories are unavailable"}
            target.upsert_attribute(NewsItemAttribute(key="TLP", value="clear"))
            db.session.commit()

        assert client.get(endpoint, headers=auth_header_user_permissions, query_string={"story_ids": story.id}).status_code == 200

    @pytest.mark.parametrize("resource", ["report", "product"])
    def test_delete_requires_object_write_access(self, client, session, auth_header_user_permissions, resource):
        from core.model.permission import Permission
        from core.model.product import Product
        from core.model.product_type import ProductType
        from core.model.role import Role
        from core.model.role_based_access import ItemType

        role = Role.filter_by_name("User")
        assert role is not None
        role.tlp_level = TLPLevel.RED
        for permission in Permission.get_bulk(["ANALYZE_DELETE", "PUBLISH_DELETE"]):
            if permission not in role.permissions:
                role.permissions.append(permission)
        if resource == "report":
            item = create_rbac_report_item("delete-access", TLPLevel.AMBER)
            item_type = ItemType.REPORT_ITEM_TYPE
            type_id = item.report_item_type_id
            url = f"/api/analyze/report-items/{item.id}"
        else:
            product_type = ProductType.filter_by_title("Default TEXT Presenter")
            assert product_type is not None
            item = Product(title="Delete access", product_type_id=product_type.id)
            db.session.add(item)
            db.session.commit()
            item_type = ItemType.PRODUCT_TYPE
            type_id = product_type.id
            url = f"/api/publish/products/{item.id}"

        acl = grant_acl(role, item_type, "unrelated-type")
        item_id = item.id
        for allowed_type in ["unrelated-type", type_id]:
            acl.item_id = allowed_type
            db.session.commit()
            response = client.delete(url, headers=auth_header_user_permissions)
            assert response.status_code == 403
            assert response.json == {"error": f"User is not allowed to delete {resource}"}
            assert type(item).get(item_id) is not None

        acl.read_only = False
        db.session.commit()
        if resource == "report":
            role.tlp_level = TLPLevel.CLEAR
            db.session.commit()
            assert client.delete(url, headers=auth_header_user_permissions).status_code == 403
            assert type(item).get(item_id) is not None
            role.tlp_level = TLPLevel.RED
            db.session.commit()

        assert client.delete(url, headers=auth_header_user_permissions).status_code == 200
        assert type(item).get(item_id) is None
        assert client.delete(url, headers=auth_header_user_permissions).status_code == 404

    def test_news_item_without_source_uses_default_tlp_setting(self, app):
        from core.model.news_item import NewsItem
        from core.model.settings import Settings

        with app.app_context():
            settings = Settings.get_settings_entry()
            assert settings is not None
            original_settings = dict(settings.settings or {})

            try:
                settings.settings = Settings.with_defaults(original_settings | {"default_tlp_level": TLPLevel.RED.value})
                db.session.commit()

                news_item = NewsItem(title="No source", content="content", osint_source_id="missing-source", hash="no-source-hash")
                news_item.osint_source = None

                assert news_item.tlp_level == TLPLevel.RED
            finally:
                settings.settings = original_settings
                db.session.commit()

    def test_report_item_tlp_gate_blocks_read_and_update_below_required_level(self, report_items):
        from core.model.report_item import AttributeType, ReportItem, ReportItemAttribute

        _, report_item_amber, _, _ = report_items

        clear_user = Mock()
        clear_user.id = "clear-user"
        clear_user.get_highest_tlp.return_value = TLPLevel.CLEAR

        amber_user = Mock()
        amber_user.id = "amber-user"
        amber_user.get_highest_tlp.return_value = TLPLevel.AMBER

        read_error, read_status = ReportItem.get_for_api(report_item_amber.id, clear_user)
        assert read_status == 403
        assert read_error == {"error": "User is not allowed to read report"}
        editor_error, editor_status = ReportItem.get_editor_for_api(report_item_amber.id, clear_user)
        assert editor_status == 403
        assert editor_error == read_error

        blocked_report, update_error, update_status = ReportItem.get_for_write(report_item_amber.id, clear_user)
        assert blocked_report is None
        assert update_status == 403
        assert update_error == {"error": "User is not allowed to update report"}

        read_data, read_status = ReportItem.get_for_api(report_item_amber.id, amber_user)
        assert read_status == 200
        assert read_data["id"] == report_item_amber.id
        editor_data, editor_status = ReportItem.get_editor_for_api(report_item_amber.id, amber_user)
        assert editor_status == 200
        assert editor_data["id"] == report_item_amber.id

        allowed_report, update_error, update_status = ReportItem.get_for_write(report_item_amber.id, amber_user)
        assert allowed_report is not None
        assert allowed_report.id == report_item_amber.id
        assert update_status == 200
        assert update_error == {}

        # Write permission must use the current classification, even in a session with older attributes.
        tlp = next(attr for attr in allowed_report.attributes if attr.attribute_type == AttributeType.TLP)
        try:
            db.session.connection().execute(db.update(ReportItemAttribute).where(ReportItemAttribute.id == tlp.id).values(value="red"))
            assert tlp.value == "amber"
            _, _, update_status = ReportItem.get_for_write(allowed_report.id, amber_user)
            assert update_status == 403
        finally:
            db.session.rollback()

    @pytest.mark.parametrize(
        ("level", "visible_indices"),
        [(TLPLevel.CLEAR, (0, 3)), (TLPLevel.GREEN, (0, 3)), (TLPLevel.AMBER, (0, 1, 3)), (TLPLevel.RED, (0, 1, 2, 3))],
    )
    def test_filter_report_query_with_tlp(self, report_items, level, visible_indices):
        from core.model.report_item import AttributeType, ReportItem, ReportItemAttribute
        from core.service.role_based_access import RoleBasedAccessService

        clear_report, _, red_report, _ = report_items
        clear_report.attributes.append(ReportItemAttribute(attribute_type=AttributeType.TLP, value="clear"))
        red_report.attributes.append(ReportItemAttribute(attribute_type=AttributeType.TLP, value="clear"))
        db.session.commit()
        user = Mock()
        user.get_highest_tlp.return_value = level

        results = ReportItem.get_filtered(RoleBasedAccessService.filter_report_query_with_tlp(db.select(ReportItem), user))
        assert {report.id for report in results} == {report_items[index].id for index in visible_indices}
        assert len(results) == len(visible_indices)

    def test_filter_query_with_tlp(self, stories_with_tlp):
        from core.model.story import Story
        from core.service.role_based_access import RoleBasedAccessService

        mock_user = Mock()
        query = db.select(Story).where(Story.id.in_(stories_with_tlp["story_ids"]))

        # User has only TLP level Clear -> should see only the TLP Clear story
        mock_user.get_highest_tlp.return_value = TLPLevel.CLEAR
        filter_query = RoleBasedAccessService.filter_query_with_tlp(query, mock_user)
        results = Story.get_filtered(filter_query)
        assert results
        result_titles = {n.title for story in results for n in story.news_items}
        assert result_titles == {"Plain News Item"}

        # User has TLP level Green -> should see the TLP Green and Clear story
        mock_user.get_highest_tlp.return_value = TLPLevel.GREEN
        filter_query = RoleBasedAccessService.filter_query_with_tlp(query, mock_user)
        results = Story.get_filtered(filter_query)
        assert results
        result_titles = {n.title for story in results for n in story.news_items}
        assert result_titles == {"TLP News Item", "Plain News Item"}

        # User has TLP level Red -> should see all stories
        mock_user.get_highest_tlp.return_value = TLPLevel.RED
        filter_query = RoleBasedAccessService.filter_query_with_tlp(query, mock_user)
        results = Story.get_filtered(filter_query)
        assert results
        result_titles = {n.title for story in results for n in story.news_items}
        assert result_titles == {"TLP News Item", "Plain News Item", "Another TLP News Item"}

        from core.model.news_item_attribute import NewsItemAttribute
        from core.service.story_operations import StoryOperationsService

        source, target = results[:2]
        source.upsert_attribute(NewsItemAttribute("tlp_override", "clear"))
        source.find_attribute_by_key("tlp_override").value = "invalid"
        item = source.news_items[0]
        item.upsert_attribute(NewsItemAttribute("TLP", "clear"))
        item.find_attribute_by_key("TLP").value = "invalid"
        db.session.commit()
        db.session.expire_all()
        assert item.tlp_level == TLPLevel.RED
        source.refresh_tlp()
        assert source.tlp_level == TLPLevel.RED
        StoryOperationsService.transfer_news_items_to_story(target, [item], {source.id: source, target.id: target})
        target.refresh_tlp()
        assert target.tlp_level == TLPLevel.RED
        db.session.commit()
        target.find_attribute_by_key("tlp_override").value = "invalid"
        split_id = Story.create_from_item(item)
        assert Story.get(split_id).tlp_level == TLPLevel.RED

        db.session.remove()

    def test_global_tag_deletion_requires_admin_operations(self, client, session, auth_header, auth_header_user_permissions):
        from core.model.news_item_tag import NewsItemTag

        url = "/api/dashboard/delete-tag/rbac-global-tag"
        response = client.delete(url, headers=auth_header_user_permissions)
        assert response.status_code == 403

        _, _, item = create_rbac_source_story("delete-tag")
        assert item.set_tags([{"name": "rbac-global-tag"}])[1] == 200
        tag_query = db.select(NewsItemTag.id).where(NewsItemTag.name == "rbac-global-tag")
        assert db.session.execute(tag_query).first() is not None

        response = client.delete(url, headers=auth_header)
        assert response.status_code == 200
        assert db.session.execute(tag_query).first() is None


class TestRBACAclBehavior:
    @pytest.mark.parametrize("restriction", ["acl", "tlp"])
    @pytest.mark.parametrize(
        "locked_change", [{"report_items": []}, {"product_type_id": "another-type"}, {"auto_publish": False}, {"default_publisher": None}]
    )
    def test_product_with_restricted_reports_allows_only_metadata_edits(
        self, app, client, session, auth_header_user_permissions, restriction, locked_change, monkeypatch, tmp_path
    ):
        from core.managers import queue_manager
        from core.model.product import Product
        from core.model.product_type import ProductType
        from core.model.publisher_preset import PublisherPreset
        from core.model.report_item import AttributeType, ReportItem, ReportItemAttribute
        from core.model.report_item_type import ReportItemType
        from core.model.role import Role
        from core.model.role_based_access import ItemType
        from core.service.product import ProductService

        report = create_rbac_report_item(f"product-choice-{restriction}", TLPLevel.RED if restriction == "tlp" else TLPLevel.CLEAR)
        if restriction == "tlp":
            report.attributes.append(ReportItemAttribute(title="Additional TLP", attribute_type=AttributeType.TLP, value="clear"))
        role = Role.filter_by_name("User")
        role.tlp_level = TLPLevel.CLEAR
        grant_acl(role if restriction == "tlp" else Role.filter_by_name("Admin"), ItemType.REPORT_ITEM_TYPE, report.report_item_type_id)

        visible_type = ReportItemType(f"Visible report type {restriction}")
        session.add(visible_type)
        session.flush()
        # A TLP restriction can lock the editor even when a linked legacy report without a type is readable.
        grant_acl(role, ItemType.REPORT_ITEM_TYPE, "*" if restriction == "tlp" else visible_type.id)
        visible_report = ReportItem("Visible report", None if restriction == "tlp" else visible_type.id)
        session.add(visible_report)
        session.flush()
        product_type = ProductType.filter_by_title("Default TEXT Presenter")
        product_type.report_types = [visible_type, ReportItemType.get(report.report_item_type_id)]
        publisher = PublisherPreset.get_first(db.select(PublisherPreset))
        product = Product(
            "Restricted product",
            product_type.id,
            description="Original description",
            report_items=[report.id, visible_report.id],
            auto_publish=True,
            default_publisher=publisher.id,
        )
        product.render_result = "ZXhpc3RpbmcgcmVuZGVy"
        product.last_published_url = f"/reports/{product.id}"
        session.add(product)
        session.commit()
        original_report_ids = {report.id, visible_report.id}
        enqueue = Mock()
        monkeypatch.setattr(queue_manager.queue_manager, "enqueue_task", enqueue)
        monkeypatch.setattr(queue_manager.queue_manager, "enqueue_at", enqueue)

        response = client.get(
            "/api/publish/product-type-choices", headers=auth_header_user_permissions, query_string={"report_ids": [report.id]}
        )
        assert response.status_code == 404
        assert response.json == {"error": "Selected reports not found or not accessible"}

        detail = client.get(f"/api/publish/product-metadata/{product.id}", headers=auth_header_user_permissions)
        assert detail.status_code == 200
        assert detail.json["report_access_warning"] == Product.RESTRICTED_REPORTS_MESSAGE
        assert set(detail.json["report_items"]) == original_report_ids
        assert report.title not in str(detail.json["supported_reports"])
        assert {item["id"]: item["title"] for item in detail.json["supported_reports"]}[visible_report.id] == visible_report.title
        full_detail = client.get(f"/api/publish/products/{product.id}", headers=auth_header_user_permissions)
        assert full_detail.json["render_result"] is None
        assert full_detail.json["render_access_warning"] == Product.RESTRICTED_RENDER_MESSAGE
        download = client.get(f"/api/publish/products/{product.id}/render", headers=auth_header_user_permissions)
        assert download.status_code == 403
        assert download.json == {"error": Product.RESTRICTED_RENDER_MESSAGE}
        # Publications are public by design: `/reports/<product-id>` is unauthenticated, so anyone, including users
        # restricted from the render, can open what an authorized user published. Restricting users from publishing keeps
        # them from making restricted content public.
        monkeypatch.setitem(app.config, "DATA_FOLDER", str(tmp_path))
        ProductService.publish_to_taranis(product.id)
        public_report = client.get(f"/reports/{product.id}")
        assert public_report.status_code == 200
        assert public_report.data == b"existing render"
        products_url = "/api/publish/products?search=Restricted product"
        assert [item["story_count"] for item in client.get(products_url, headers=auth_header_user_permissions).json["items"]] == [None]

        payload = {
            "title": "Updated metadata",
            "description": "Updated description",
            "product_type_id": product_type.id,
            "report_items": list(original_report_ids),
            "auto_publish": True,
            "default_publisher": publisher.id,
        }
        updated = client.put(f"/api/publish/products/{product.id}", headers=auth_header_user_permissions, json=payload)
        assert updated.status_code == 200
        assert updated.json["product"]["title"] == "Updated metadata"
        assert updated.json["product"]["description"] == "Updated description"
        assert updated.json["product"]["report_access_warning"] == Product.RESTRICTED_REPORTS_MESSAGE
        assert report.title not in str(updated.json["product"]["supported_reports"])
        rejected = client.put(f"/api/publish/products/{product.id}", headers=auth_header_user_permissions, json={**payload, **locked_change})
        assert rejected.status_code == 403
        assert rejected.json == {"error": Product.RESTRICTED_REPORTS_MESSAGE}
        if locked_change == {"default_publisher": None}:
            # The editor submits "" for no publisher; that matches a stored None, while a real change is rejected above.
            product.auto_publish, product.default_publisher = False, None
            session.commit()
            unchanged = {**payload, "auto_publish": False, "default_publisher": ""}
            assert client.put(f"/api/publish/products/{product.id}", headers=auth_header_user_permissions, json=unchanged).status_code == 200
            product.auto_publish, product.default_publisher = True, publisher.id
            session.commit()

        rendered = client.post(f"/api/publish/products/{product.id}/render", headers=auth_header_user_permissions)
        assert rendered.status_code == 403
        assert rendered.json == {"error": Product.RESTRICTED_REPORTS_MESSAGE}
        published = client.post(f"/api/publish/products/{product.id}/publishers/{publisher.id}", headers=auth_header_user_permissions)
        assert published.status_code == 403
        assert published.json == {"error": Product.RESTRICTED_REPORTS_MESSAGE}
        copied = client.post("/api/publish/products", headers=auth_header_user_permissions, json={**payload, "title": "Forbidden copy"})
        assert copied.status_code == 404
        assert Product.get_first(db.select(Product).where(Product.title == "Forbidden copy")) is None
        empty_product = Product("Empty product", product_type.id)
        session.add(empty_product)
        session.commit()
        attached = client.put(f"/api/publish/products/{empty_product.id}", headers=auth_header_user_permissions, json=payload)
        assert attached.status_code == 404
        assert empty_product.report_items == []
        session.expire_all()
        assert {item.id for item in product.report_items} == original_report_ids
        assert product.render_result == "ZXhpc3RpbmcgcmVuZGVy"
        assert product.last_published_url == f"/reports/{product.id}"
        assert product.auto_publish is True
        assert product.default_publisher == publisher.id
        enqueue.assert_not_called()

        if restriction == "tlp":
            role.tlp_level = TLPLevel.RED
        else:
            grant_acl(role, ItemType.REPORT_ITEM_TYPE, report.report_item_type_id)
        session.commit()
        accessible = client.get(f"/api/publish/products/{product.id}", headers=auth_header_user_permissions)
        assert accessible.status_code == 200
        assert accessible.json["report_access_warning"] is None
        assert accessible.json["render_result"] == "ZXhpc3RpbmcgcmVuZGVy"
        assert accessible.json["render_access_warning"] is None
        listed = client.get("/api/publish/products?search=Updated metadata", headers=auth_header_user_permissions)
        assert [item["story_count"] for item in listed.json["items"]] == [0]
        assert original_report_ids <= {item["id"] for item in accessible.json["supported_reports"]}
        assert client.put(f"/api/publish/products/{product.id}", headers=auth_header_user_permissions, json=payload).status_code == 200
        enqueue.assert_called_once()

    def test_product_choices_include_all_visible_products_without_render_data(self, client, session, auth_header_user_permissions):
        from core.model.product import Product
        from core.model.product_type import ProductType
        from core.model.role import Role
        from core.model.role_based_access import ItemType

        visible_type = ProductType.filter_by_title("Default TEXT Presenter")
        hidden_type = ProductType.filter_by_title("CERT Daily Report")
        grant_acl(Role.filter_by_name("User"), ItemType.PRODUCT_TYPE, visible_type.id)
        grant_acl(Role.filter_by_name("Admin"), ItemType.PRODUCT_TYPE, hidden_type.id)
        products = [Product(f"Choice {index:02}", visible_type.id) for index in range(21)]
        hidden = Product("Hidden choice", hidden_type.id)
        session.add_all([*products, hidden])
        session.flush()

        response = client.get("/api/publish/product-choices", headers=auth_header_user_permissions)
        assert response.status_code == 200
        items = response.get_json()["items"]
        assert {product.id for product in products} <= {item["id"] for item in items}
        assert hidden.id not in {item["id"] for item in items}
        assert all(set(item) == {"id", "title", "product_type_title"} for item in items)
        assert [item["title"] for item in items] == sorted(item["title"] for item in items)

        listed = client.get("/api/publish/products?search=Choice&fetch_all=true", headers=auth_header_user_permissions)
        assert listed.status_code == 200
        assert listed.json["total_count"] == 21
        assert {item["id"] for item in listed.json["items"]} == {item.id for item in products}
        types = client.get("/api/publish/product-type-choices", headers=auth_header_user_permissions)
        assert types.status_code == 200
        assert visible_type.id in {item["id"] for item in types.json["items"]}
        assert hidden_type.id not in {item["id"] for item in types.json["items"]}
        for path in [f"products/{hidden.id}", f"product-metadata/{hidden.id}", f"products/{hidden.id}/render"]:
            assert client.get(f"/api/publish/{path}", headers=auth_header_user_permissions).status_code == 403
        assert client.get(f"/api/publish/product-metadata/{products[0].id}", headers=auth_header_user_permissions).status_code == 200

    def test_admin_operations_bypasses_acl_filtering_but_not_tlp(self, session):
        from core.model.report_item import ReportItem
        from core.model.role import Role
        from core.model.role_based_access import ItemType
        from core.model.user import User

        _, story_a, _ = create_rbac_source_story("admin-allowed")
        source_b, story_b, _ = create_rbac_source_story("admin-denied-without-bypass")
        user_role = Role.filter_by_name("User")
        assert user_role is not None
        grant_acl(user_role, ItemType.OSINT_SOURCE, source_b.id)

        admin = User.find_by_name("admin")
        assert admin is not None
        assert visible_story_ids([story_a.id, story_b.id], admin) == {story_a.id, story_b.id}

        report_item_clear = create_rbac_report_item("Clear")
        report_item_amber = create_rbac_report_item("Amber", TLPLevel.AMBER)
        admin_ops_clear_user = admin_ops_user(TLPLevel.CLEAR)
        grant_acl(user_role, ItemType.REPORT_ITEM_TYPE, "unrelated-report-type")

        read_data, read_status = ReportItem.get_for_api(report_item_clear.id, admin_ops_clear_user)
        assert read_status == 200
        assert read_data["id"] == report_item_clear.id

        read_error, read_status = ReportItem.get_for_api(report_item_amber.id, admin_ops_clear_user)
        assert read_status == 403
        assert read_error == {"error": "User is not allowed to read report"}

    def test_config_endpoints_ignore_content_acls(self, client, session, auth_header_user_permissions):
        from core.model.permission import Permission
        from core.model.role import Role
        from core.model.role_based_access import ItemType

        source, _, _ = create_rbac_source_story("config-visible")
        group = create_rbac_source_group("RBAC Config Visible Group", [source])
        user_role = Role.filter_by_name("User")
        assert user_role is not None
        grant_acl(user_role, ItemType.OSINT_SOURCE, str(uuid.uuid4()))
        grant_acl(user_role, ItemType.OSINT_SOURCE_GROUP, "unrelated-group")
        user_role.permissions = [
            *user_role.permissions,
            *Permission.get_bulk(["CONFIG_OSINT_SOURCE_ACCESS", "CONFIG_OSINT_SOURCE_GROUP_UPDATE"]),
        ]
        db.session.flush()

        response = client.get(f"/api/config/osint-sources?search={source.name}", headers=auth_header_user_permissions)
        assert response.status_code == 200
        assert {item["id"] for item in response.json["items"]} == {source.id}

        response = client.put(
            f"/api/config/osint-source-groups/{group.id}",
            json={"name": "RBAC Config Updated Group", "osint_sources": [source.id], "word_lists": []},
            headers=auth_header_user_permissions,
        )
        assert response.status_code == 201
        assert response.json["id"] == group.id

    def test_direct_source_acl_filters_assess_stories_and_news_items(self, session):
        from core.model.news_item import NewsItem
        from core.model.role import Role
        from core.model.role_based_access import ItemType
        from core.model.user import User

        source_a, story_a, item_a = create_rbac_source_story("direct-allowed")
        _, story_b, item_b = create_rbac_source_story("direct-denied")
        user = User.find_by_name("user")
        user_role = Role.filter_by_name("User")
        assert user is not None
        assert user_role is not None
        grant_acl(user_role, ItemType.OSINT_SOURCE, source_a.id)

        assert visible_story_ids([story_a.id, story_b.id], user) == {story_a.id}

        payload, status = NewsItem.get_all_for_api({"search": "RBAC direct", "limit": 20, "offset": 0}, user=user)
        assert status == 200
        assert {item["id"] for item in payload["items"]} == {item_a.id}

        detail_error, detail_status = NewsItem.get_for_api(item_b.id, user)
        assert detail_status == 403
        assert detail_error == {"error": "User does not have access to this news item"}

    def test_story_summary_hides_inaccessible_stories(self, client, session, auth_header_user_permissions):
        from core.model.news_item_attribute import NewsItemAttribute
        from core.model.role import Role
        from core.model.role_based_access import ItemType
        from core.model.story import Story

        visible_source, visible_story, visible_item = create_rbac_source_story("summary-visible")
        _, acl_hidden_story, _ = create_rbac_source_story("summary-acl-hidden")
        tlp_source, tlp_story, _ = create_rbac_source_story("summary-tlp-hidden")
        mixed_source, mixed_story, _ = create_rbac_source_story("summary-mixed")
        hidden_member_source, hidden_member, _ = create_rbac_source_story("summary-mixed-hidden")
        role = Role.filter_by_name("User")
        assert role is not None
        role.tlp_level = TLPLevel.CLEAR
        for source in (visible_source, tlp_source, mixed_source):
            grant_acl(role, ItemType.OSINT_SOURCE, source.id)
        tlp_story.upsert_attribute(NewsItemAttribute("tlp_override", "red"))
        tlp_story.refresh_tlp()
        Story.group_stories([mixed_story.id, hidden_member.id])
        db.session.commit()

        def summary(story_id):
            return client.get(f"/api/connectors/story-summary/{story_id}", headers=auth_header_user_permissions)

        response = summary(visible_story.id)
        assert response.status_code == 200
        assert response.json == {
            "id": visible_story.id,
            "title": visible_story.title,
            "is_misp_story": False,
            "news_item_count": 1,
            "relevance": visible_story.relevance,
            "news_item_data": [{"title": visible_item.title, "id": visible_item.id}],
        }

        # ACL-hidden, TLP-hidden, partially hidden (grouped with an inaccessible source) and missing stories are indistinguishable.
        for story_id in (acl_hidden_story.id, tlp_story.id, mixed_story.id, "does-not-exist"):
            response = summary(story_id)
            assert response.status_code == 404
            assert response.json == {"error": "Story not found"}

        # Once access is granted, the same stories become available.
        role.tlp_level = TLPLevel.RED
        grant_acl(role, ItemType.OSINT_SOURCE, hidden_member_source.id)
        assert summary(tlp_story.id).status_code == 200
        response = summary(mixed_story.id)
        assert response.status_code == 200
        assert response.json["news_item_count"] == 2

    def test_source_group_acl_inherits_to_assess_content_and_filter_lists(self, session):
        from core.model.osint_source import OSINTSource, OSINTSourceGroup
        from core.model.role import Role
        from core.model.role_based_access import ItemType
        from core.model.user import User

        source_a, story_a, _ = create_rbac_source_story("group-allowed")
        _, story_b, _ = create_rbac_source_story("group-denied")
        group = create_rbac_source_group("RBAC Group Allowed", [source_a])
        user = User.find_by_name("user")
        user_role = Role.filter_by_name("User")
        assert user is not None
        assert user_role is not None
        grant_acl(user_role, ItemType.OSINT_SOURCE_GROUP, group.id)

        assert visible_story_ids([story_a.id, story_b.id], user) == {story_a.id}

        source_payload, source_status = OSINTSource.get_all_for_assess_api(user=user)
        assert source_status == 200
        assert {item["id"] for item in source_payload["items"]} == {source_a.id}

        group_payload, group_status = OSINTSourceGroup.get_all_for_assess_api(user=user)
        assert group_status == 200
        assert {item["id"] for item in group_payload["items"]} == {group.id}

    def test_source_group_wildcard_acl_inherits_to_all_sources(self, session):
        from core.model.osint_source import OSINTSource
        from core.model.role import Role
        from core.model.role_based_access import ItemType
        from core.model.user import User

        source_a, story_a, _ = create_rbac_source_story("wildcard-grouped")
        source_b, story_b, _ = create_rbac_source_story("wildcard-ungrouped")
        create_rbac_source_group("RBAC Wildcard Group", [source_a])
        user = User.find_by_name("user")
        user_role = Role.filter_by_name("User")
        assert user is not None
        assert user_role is not None
        grant_acl(user_role, ItemType.OSINT_SOURCE_GROUP, "*")

        assert visible_story_ids([story_a.id, story_b.id], user) == {story_a.id, story_b.id}

        source_payload, source_status = OSINTSource.get_all_for_assess_api(user=user)
        assert source_status == 200
        assert {source_a.id, source_b.id}.issubset({item["id"] for item in source_payload["items"]})

    def test_grouping_requires_source_write_access_and_current_tlp(self, client, isolated_commits, auth_header_user_permissions):
        from core.model.role import Role
        from core.model.role_based_access import ItemType
        from core.model.story import Story
        from core.model.user import User
        from tests.application.support.builders import reviewed_stories

        source, original, item = create_rbac_source_story("group-write")
        target_source, target, _ = create_rbac_source_story("group-target")
        group = create_rbac_source_group("RBAC Group Write", [source])
        user = User.find_by_name("user")
        user_role = Role.filter_by_name("User")
        assert user is not None
        assert user_role is not None
        acl = grant_acl(user_role, ItemType.OSINT_SOURCE_GROUP, group.id, read_only=True)
        grant_acl(user_role, ItemType.OSINT_SOURCE, target_source.id, read_only=False)

        assert item.allowed_with_acl(user, require_write_access=False)
        assert not item.allowed_with_acl(user, require_write_access=True)
        assert (
            Story.move_items_to_story(
                target.id, {item.id: original.id}, {target.id: target.revision, original.id: original.revision}, user=user
            )[1]
            == 403
        )
        assert item.story_id == original.id

        acl.read_only = False
        source.parameters = source.parameters | {"TLP_LEVEL": "red"}
        user_role.tlp_level = TLPLevel.RED
        db.session.commit()
        assert item.allowed_with_acl(user, require_write_access=True)
        selection = reviewed_stories(client, auth_header_user_permissions, target.id, original.id)
        user_role.tlp_level = TLPLevel.GREEN
        db.session.commit()
        assert client.put("/api/assess/stories/group", json=selection, headers=auth_header_user_permissions).status_code == 403
        assert item.story_id == original.id

        user_role.tlp_level = TLPLevel.RED
        db.session.commit()
        assert (
            Story.move_items_to_story(
                target.id, {item.id: original.id}, {target.id: target.revision, original.id: original.revision}, user=user
            )[1]
            == 200
        )
        assert item.story_id == target.id

    @pytest.mark.parametrize("operation", ["put", "patch", "reorder"])
    def test_story_updates_require_write_access_and_tlp(self, client, session, auth_header_user_permissions, operation):
        from core.model.role import Role
        from core.model.role_based_access import ItemType
        from core.model.story import Story
        from tests.application.support.builders import build_news_item_payload, create_story

        source, story, _ = create_rbac_source_story("order-write")
        other_source, other, _ = create_rbac_source_story("order-other")
        Story.group_stories([story.id, other.id])
        user_role = Role.filter_by_name("User")
        grant_acl(user_role, ItemType.OSINT_SOURCE, source.id, read_only=False)
        other_acl = grant_acl(user_role, ItemType.OSINT_SOURCE, other_source.id, read_only=True)
        suffix = "/news-item-order" if operation == "reorder" else ""
        endpoint = f"/api/assess/stories/{story.id}{suffix}"
        send = client.patch if operation == "patch" else client.put
        ids = [item.id for item in story.ordered_news_items]
        payload = {"news_item_ids": list(reversed(ids)), "expected_news_item_ids": ids, "revision": story.revision}

        if operation != "reorder":
            payload = {"title": "Updated story"}
        original_title = story.title
        detail_url = f"/api/assess/stories/{story.id}"
        assert client.get(detail_url, headers=auth_header_user_permissions).json["can_edit"] is False
        listed = client.get("/api/assess/stories", headers=auth_header_user_permissions, query_string={"story_ids": [story.id]}).json["items"]
        assert len(listed) == 1 and listed[0]["can_edit"] is False
        assert send(endpoint, headers=auth_header_user_permissions, json=payload).status_code == 403
        db.session.refresh(story)
        assert story.title == original_title
        assert [item.id for item in story.ordered_news_items] == ids
        attributes_url = f"/api/assess/news-items/{story.news_items[0].id}/attributes"
        assert client.put(attributes_url, headers=auth_header_user_permissions, json=[{"key": "test", "value": "blocked"}]).status_code == 403
        other_acl.read_only = False
        db.session.commit()
        permissions = list(user_role.permissions)
        user_role.permissions = [permission for permission in permissions if permission.code != "ASSESS_UPDATE"]
        db.session.commit()
        assert client.get(detail_url, headers=auth_header_user_permissions).json["can_edit"] is False
        user_role.permissions = permissions
        db.session.commit()
        assert client.get(detail_url, headers=auth_header_user_permissions).json["can_edit"] is True
        listed = client.get("/api/assess/stories", headers=auth_header_user_permissions, query_string={"story_ids": [story.id]}).json["items"]
        assert len(listed) == 1 and listed[0]["can_edit"] is True
        assert send(endpoint, headers=auth_header_user_permissions, json=payload).status_code == 200

        from core.model.news_item_attribute import NewsItemAttribute

        story.upsert_attribute(NewsItemAttribute(key="rt_id", value="123"))
        db.session.commit()
        assert client.get(detail_url, headers=auth_header_user_permissions).json["can_edit"] is False
        assert send(endpoint, headers=auth_header_user_permissions, json=payload).status_code == 403
        item_url = f"/api/assess/news-items/{story.news_items[0].id}"
        assert client.put(item_url, headers=auth_header_user_permissions, json={"title": "Blocked"}).status_code == 403
        assert client.put(f"{item_url}/tags", headers=auth_header_user_permissions, json=[]).status_code == 403
        assert client.put(f"{item_url}/attributes", headers=auth_header_user_permissions, json=[]).status_code == 403

        restricted = create_story(news_items=[build_news_item_payload(source.id)], attributes=[{"key": "TLP", "value": "red"}])
        from core.model.news_item_attribute import NewsItemAttribute

        restricted.upsert_attribute(NewsItemAttribute(key="TLP", value="red"))
        db.session.commit()
        restricted_ids = [item.id for item in restricted.news_items]
        restricted_payload = (
            {"news_item_ids": restricted_ids, "expected_news_item_ids": restricted_ids, "revision": restricted.revision}
            if operation == "reorder"
            else {"title": "Blocked"}
        )
        response = send(
            f"/api/assess/stories/{restricted.id}{suffix}",
            headers=auth_header_user_permissions,
            json=restricted_payload,
        )
        assert response.status_code == 403
        assert (
            client.put(
                f"/api/assess/news-items/{restricted_ids[0]}/attributes",
                headers=auth_header_user_permissions,
                json=[{"key": "test", "value": "blocked"}],
            ).status_code
            == 403
        )

    @pytest.mark.parametrize("rt_managed", [False, True])
    def test_story_bot_action_rejects_read_only_source_access(self, client, session, auth_header_user_permissions, monkeypatch, rt_managed):
        from core.model.permission import Permission
        from core.model.role import Role
        from core.model.role_based_access import ItemType

        source, story, _ = create_rbac_source_story("bot-action-read-only")
        user_role = Role.filter_by_name("User")
        assert user_role is not None
        grant_acl(user_role, ItemType.OSINT_SOURCE, source.id, read_only=not rt_managed)
        if rt_managed:
            from core.model.news_item_attribute import NewsItemAttribute

            story.upsert_attribute(NewsItemAttribute(key="rt_id", value="123"))
        for permission in Permission.get_bulk(["ASSESS_UPDATE"]):
            if permission not in user_role.permissions:
                user_role.permissions.append(permission)
        db.session.flush()
        blocked_enqueue = Mock(side_effect=AssertionError("should not enqueue"))
        monkeypatch.setattr("core.api.assess.queue_manager.queue_manager.execute_bot_task", blocked_enqueue)

        response = client.post(
            "/api/assess/stories/botactions",
            headers=auth_header_user_permissions,
            json={"bot_id": "summary_bot", "story_ids": [story.id]},
        )

        assert response.status_code == 403
        assert response.json == {"error": "User does not have write access to all requested stories"}
        blocked_enqueue.assert_not_called()

    def test_report_bot_action_rejects_read_only_report_access(self, client, session, auth_header_user_permissions, monkeypatch):
        from core.model.permission import Permission
        from core.model.role import Role
        from core.model.role_based_access import ItemType

        report = create_rbac_report_item("bot-action-read-only")
        user_role = Role.filter_by_name("User")
        assert user_role is not None
        acl = grant_acl(user_role, ItemType.REPORT_ITEM_TYPE, report.report_item_type_id, read_only=True)
        for permission in Permission.get_bulk(["ANALYZE_UPDATE"]):
            if permission not in user_role.permissions:
                user_role.permissions.append(permission)
        db.session.flush()
        blocked_enqueue = Mock(side_effect=AssertionError("should not enqueue"))
        monkeypatch.setattr("core.api.analyze.queue_manager.queue_manager.execute_bot_task", blocked_enqueue)

        response = client.post(
            "/api/analyze/report-items/botactions",
            headers=auth_header_user_permissions,
            json={"bot_id": "summary_bot", "report_ids": [report.id]},
        )

        assert response.status_code == 403
        assert response.json == {"error": "User does not have write access to all requested reports"}
        blocked_enqueue.assert_not_called()

        # A writable first entry must not authorize the rest of the batch.
        restricted = create_rbac_report_item("bot-action-above-clearance", TLPLevel.AMBER)
        user_role.tlp_level = TLPLevel.CLEAR
        acl.read_only = False
        db.session.commit()
        response = client.post(
            "/api/analyze/report-items/botactions",
            headers=auth_header_user_permissions,
            json={"bot_id": "summary_bot", "report_ids": [report.id, restricted.id]},
        )
        assert response.status_code == 403
        assert response.json == {"error": "User does not have write access to all requested reports"}
        blocked_enqueue.assert_not_called()

    def test_report_stories_respect_story_acl(self, client, session, auth_header, auth_header_user_permissions, monkeypatch):
        from core.managers import queue_manager
        from core.model.asset import Asset, AssetVulnerability
        from core.model.news_item_tag import NewsItemTag
        from core.model.permission import Permission
        from core.model.product import Product
        from core.model.product_type import ProductType
        from core.model.publisher_preset import PublisherPreset
        from core.model.report_item import AttributeType, ReportItem, ReportItemAttribute
        from core.model.revision import ReportRevision
        from core.model.role import Role
        from core.model.role_based_access import ItemType
        from core.model.story import Story
        from core.model.user import User
        from core.service.cti import CTIService

        allowed_source, allowed_story, _ = create_rbac_source_story("report-stories-allowed")
        _, hidden_story, _ = create_rbac_source_story("report-stories-hidden")
        user_role = Role.filter_by_name("User")
        assert user_role is not None
        grant_acl(user_role, ItemType.OSINT_SOURCE, allowed_source.id)
        for permission in Permission.get_bulk(["ANALYZE_ACCESS", "ANALYZE_CREATE", "ANALYZE_UPDATE"]):
            if permission not in user_role.permissions:
                user_role.permissions.append(permission)
        db.session.commit()

        # A report that (legitimately) already contains a story the user can't see.
        shared_report = create_rbac_report_item("report-stories-shared")
        ReportItem.add_stories(shared_report.id, [allowed_story.id, hidden_story.id], None)
        stories_url = f"/api/analyze/report-items/{shared_report.id}/stories"

        # GET lists every linked story: Story IDs are never hidden.
        response = client.get(stories_url, headers=auth_header_user_permissions)
        assert response.status_code == 200
        assert set(response.json["report"]["story_ids"]) == {allowed_story.id, hidden_story.id}

        story_attribute = ReportItemAttribute(
            title="Referenced stories",
            attribute_type=AttributeType.STORY,
            group_title="Summary",
            value=f"{hidden_story.id},{allowed_story.id}",
        )
        shared_report.attributes.append(story_attribute)
        db.session.commit()

        all_story_ids = [allowed_story.id, hidden_story.id]
        report_url = f"/api/analyze/report-items/{shared_report.id}"
        detail = client.get(report_url, headers=auth_header_user_permissions)
        assert detail.status_code == 200
        assert set(detail.json["stories"]) == set(all_story_ids)
        assert detail.json["used_story_ids"] == [hidden_story.id, allowed_story.id]
        attributes = [attribute for group in detail.json["grouped_attributes"] for attribute in group["attributes"]]
        story_attr = next(attribute for attribute in attributes if attribute["type"] == "STORY")
        assert {choice["id"] for choice in story_attr["render_data"]["story_choices"]} == set(all_story_ids)
        assert "report-stories-hidden" not in str(detail.json)

        editor = client.get(f"/api/analyze/report-editors/{shared_report.id}", headers=auth_header_user_permissions)
        assert editor.status_code == 200
        assert editor.json == {**detail.json, "story_context": {allowed_story.id: allowed_story.to_report_dict()}}

        revision_url = f"{report_url}/revisions/{shared_report.revision}"
        revision = client.get(revision_url, headers=auth_header_user_permissions)
        assert revision.status_code == 200
        assert set(revision.json["data"]["stories"]) == set(all_story_ids)
        assert "story_context" not in revision.json["data"]

        # A retained SQLite snapshot can still contain the old Story and choice objects.
        legacy_story = {"id": hidden_story.id, "title": hidden_story.title, "links": hidden_story.links}
        stored_revision = session.get(ReportRevision, revision.json["id"])
        stored_revision.data = {
            "stories": [allowed_story.id, legacy_story, {"title": "Broken legacy story"}],
            "grouped_attributes": [{"attributes": [{"render_data": {"story_choices": [legacy_story, {"title": "Broken legacy choice"}]}}]}],
        }
        session.commit()
        legacy = client.get(revision_url, headers=auth_header_user_permissions)
        assert legacy.status_code == 200
        assert legacy.json["data"] == {
            "stories": all_story_ids,
            "grouped_attributes": [{"attributes": [{"render_data": {"story_choices": [{"id": hidden_story.id}]}}]}],
        }
        session.refresh(stored_revision)
        assert stored_revision.data["stories"][1] == legacy_story

        # Report and asset CTI only include indicators from readable stories.
        for story, ip in ((allowed_story, "192.0.2.1"), (hidden_story, "192.0.2.2")):
            story.news_items[0].tags.append(NewsItemTag(ip, "ip"))
        asset = Asset("RBAC asset", "serial", "Asset linked to the shared report")
        second_report = ReportItem("Another asset report", shared_report.report_item_type_id)
        second_report.stories = [allowed_story]
        session.add_all([asset, second_report])
        session.flush()
        asset.vulnerabilities.extend(AssetVulnerability(asset.id, report.id) for report in (shared_report, second_report))
        db.session.commit()
        report_cti = client.get(f"/api/analyze/report-items/{shared_report.id}/cti", headers=auth_header_user_permissions)
        with monkeypatch.context() as lookup:
            visible_stories = Mock(wraps=Story.get_visible_bulk)
            lookup.setattr(Story, "get_visible_bulk", visible_stories)
            asset_cti = CTIService._asset_response(asset.id, [asset], User.find_by_name("user"))
            visible_stories.assert_called_once()
        for cti in (report_cti.json, asset_cti):
            assert [ioc["value"] for ioc in cti["iocs"]] == ["192.0.2.1"]

        # Report lists keep counting hidden stories by ID.
        listed = client.get("/api/analyze/report-items", headers=auth_header_user_permissions, query_string={"search": shared_report.title})
        assert [set(item["stories"]) for item in listed.json["items"]] == [{allowed_story.id, hidden_story.id}]

        # Products of such a report can't be read, downloaded, rendered, or published, allow only metadata edits, and
        # list no story count; products without hidden stories still can.
        enqueue = Mock()
        monkeypatch.setattr(queue_manager.queue_manager, "enqueue_task", enqueue)
        monkeypatch.setattr(queue_manager.queue_manager, "enqueue_at", enqueue)
        product_type = ProductType.filter_by_title("Default TEXT Presenter")
        publisher = PublisherPreset.get_first(db.select(PublisherPreset))
        hidden_product = Product(
            "Hidden story product", product_type.id, report_items=[shared_report.id], auto_publish=True, default_publisher=publisher.id
        )
        hidden_product.render_result = "ZXhpc3RpbmcgcmVuZGVy"
        session.add(hidden_product)
        session.commit()
        new_product_id = str(uuid.uuid4())
        create = client.post(
            "/api/publish/products",
            headers=auth_header_user_permissions,
            json={
                "id": new_product_id,
                "title": "Restricted report selection",
                "product_type_id": product_type.id,
                "report_items": [shared_report.id],
                "auto_publish": True,
                "default_publisher": publisher.id,
            },
        )
        assert create.status_code == 403
        assert create.json == {"error": "Selected reports contain stories you are not allowed to read"}
        assert Product.get(new_product_id) is None
        # If the selection becomes restricted after that check, the initial render is skipped.
        raced = Product.add(
            {
                "title": "Raced selection",
                "product_type_id": product_type.id,
                "report_items": [shared_report.id],
                "auto_publish": True,
                "default_publisher": publisher.id,
            },
            user_id=User.find_by_name("user").id,
        )
        assert raced.auto_publish is True
        enqueue.assert_not_called()
        session.delete(raced)
        session.commit()
        product_url = f"/api/publish/products/{hidden_product.id}"
        product_detail = client.get(product_url, headers=auth_header_user_permissions)
        assert product_detail.status_code == 200
        assert product_detail.json["render_result"] is None
        assert product_detail.json["render_access_warning"] == Product.RESTRICTED_RENDER_MESSAGE
        assert product_detail.json["report_access_warning"] == Product.RESTRICTED_STORIES_MESSAGE
        products = client.get("/api/publish/products", headers=auth_header_user_permissions, query_string={"search": hidden_product.title})
        assert [item["story_count"] for item in products.json["items"]] == [None]
        download = client.get(f"{product_url}/render", headers=auth_header_user_permissions)
        assert download.status_code == 403
        assert download.json == {"error": Product.RESTRICTED_RENDER_MESSAGE}
        for blocked in (
            client.post(f"{product_url}/render", headers=auth_header_user_permissions),
            client.post(f"{product_url}/publishers/{publisher.id}", headers=auth_header_user_permissions),
            client.put(product_url, headers=auth_header_user_permissions, json={"title": "Changed", "report_items": []}),
            client.put(product_url, headers=auth_header_user_permissions, json={"title": "Changed", "auto_publish": False}),
        ):
            assert blocked.status_code == 403
            assert blocked.json == {"error": Product.RESTRICTED_STORIES_MESSAGE}
        renamed = client.put(product_url, headers=auth_header_user_permissions, json={"title": "Renamed", "report_items": [shared_report.id]})
        assert renamed.json["product"]["auto_publish"] is True
        assert renamed.status_code == 200
        session.expire_all()
        assert hidden_product.title == "Renamed"
        assert [report.id for report in hidden_product.report_items] == [shared_report.id]
        assert hidden_product.render_result == "ZXhpc3RpbmcgcmVuZGVy"
        enqueue.assert_not_called()

        # The editor submits every story ID. A restricted save keeps those links and skips publishing.
        saved = client.put(
            report_url,
            headers=auth_header_user_permissions,
            json={"stories": all_story_ids, "attributes": {story_attribute.id: story_attribute.value}},
        )
        assert saved.status_code == 200
        assert "Automatic publishing was skipped" in saved.json["warning"]
        assert set(saved.json["report"]["stories"]) == set(all_story_ids)
        assert saved.json["report"]["used_story_ids"] == [hidden_story.id, allowed_story.id]
        assert "report-stories-hidden" not in str(saved.json["report"])
        enqueue.assert_not_called()
        db.session.refresh(hidden_product)
        assert hidden_product.auto_publish is True
        assert hidden_product.render_result == "ZXhpc3RpbmcgcmVuZGVy"
        # The explicit auto-render endpoint applies the same rule.
        auto_render_url = f"/api/publish/products/auto-render/{shared_report.id}"
        denied = client.get(auto_render_url, headers=auth_header_user_permissions)
        assert denied.status_code == 403
        assert denied.json == {"error": Product.RESTRICTED_STORIES_MESSAGE}
        enqueue.assert_not_called()

        authorized = client.put(report_url, headers=auth_header, json={"stories": all_story_ids})
        assert authorized.status_code == 200
        assert "warning" not in authorized.json
        assert [call.args[1] for call in enqueue.call_args_list] == ["presenter_task", "publisher_task"]

        # Analysts may deselect and remove stories they can't read, so such a story can't lock them out of a report.
        with monkeypatch.context() as scheduling_failure:
            scheduling_failure.setattr(enqueue, "return_value", None)
            removed = client.put(
                report_url, headers=auth_header_user_permissions, json={"stories": [allowed_story.id], "attributes": {story_attribute.id: ""}}
            )
        assert removed.status_code == 200
        assert "Automatic publishing could not be scheduled" in removed.json["warning"]
        assert removed.json["report"]["stories"] == [allowed_story.id]
        db.session.refresh(shared_report)
        db.session.refresh(story_attribute)
        assert [story.id for story in shared_report.stories] == [allowed_story.id]
        assert story_attribute.value == ""
        # The product's stored render still contains the removed story, so it is cleared until the product is rendered again.
        db.session.refresh(hidden_product)
        assert hidden_product.render_result is None
        assert hidden_product.last_rendered is None
        queued = client.get(auto_render_url, headers=auth_header_user_permissions)
        assert queued.status_code == 200
        assert [product["id"] for product in queued.json["products"]] == [hidden_product.id]
        # A report save warns about a visible auto-publishing product without a default publisher; explicit auto-render skips it.
        publisher_id, hidden_product.default_publisher = hidden_product.default_publisher, None
        session.commit()
        unpublished = client.put(report_url, headers=auth_header_user_permissions, json={"completed": False})
        assert "Automatic publishing could not be scheduled" in unpublished.json["warning"]
        assert client.get(auto_render_url, headers=auth_header_user_permissions).status_code == 200
        hidden_product.default_publisher = publisher_id
        session.commit()
        # Attaching a story also clears the stored render, which lacks it.
        hidden_product.render_result = "ZXhpc3RpbmcgcmVuZGVy"
        session.commit()
        ReportItem.add_stories(shared_report.id, [hidden_story.id], None)
        db.session.refresh(hidden_product)
        assert hidden_product.render_result is None
        # A linked story the user can't read can still be selected by ID.
        response = client.put(report_url, headers=auth_header_user_permissions, json={"attributes": {story_attribute.id: hidden_story.id}})
        assert response.status_code == 200
        db.session.refresh(story_attribute)
        assert story_attribute.value == hidden_story.id

        # Re-saving the report with its existing (partly hidden) stories still works.
        response = client.put(stories_url, headers=auth_header_user_permissions, json=[allowed_story.id, hidden_story.id])
        assert response.status_code == 200

        # A hidden story can't be attached to a report via POST/PUT .../stories or PUT report-items/<id>.
        own_report = create_rbac_report_item("report-stories-own")
        own_stories_url = f"/api/analyze/report-items/{own_report.id}/stories"
        for send, url, payload in [
            (client.post, own_stories_url, [hidden_story.id]),
            (client.put, own_stories_url, [allowed_story.id, hidden_story.id]),
            (client.put, f"/api/analyze/report-items/{own_report.id}", {"stories": [hidden_story.id]}),
        ]:
            response = send(url, headers=auth_header_user_permissions, json=payload)
            assert response.status_code == 404
            assert response.json == {"error": "One or more stories were not found", "story_ids": [hidden_story.id]}
            db.session.refresh(own_report)
            assert own_report.stories == []

        # Hidden and nonexistent stories are indistinguishable.
        response = client.post(own_stories_url, headers=auth_header_user_permissions, json=["does-not-exist"])
        assert response.status_code == 404

        # Visible stories can still be attached.
        response = client.post(own_stories_url, headers=auth_header_user_permissions, json=[allowed_story.id])
        assert response.status_code == 200
        db.session.refresh(own_report)
        assert [story.id for story in own_report.stories] == [allowed_story.id]
        visible_product = Product("Visible story product", product_type.id, report_items=[own_report.id])
        visible_product.render_result = "ZXhpc3RpbmcgcmVuZGVy"
        session.add(visible_product)
        session.commit()
        assert client.get(f"/api/publish/products/{visible_product.id}/render", headers=auth_header_user_permissions).status_code == 200
        # Sorting by story count puts restricted products last instead of revealing their hidden count.
        for order in ("story_count_desc", "story_count_asc"):
            listed = client.get(
                "/api/publish/products", headers=auth_header_user_permissions, query_string={"order": order, "fetch_all": "true"}
            )
            ids = [item["id"] for item in listed.json["items"]]
            assert ids.index(visible_product.id) < ids.index(hidden_product.id)

        grant_acl(Role.filter_by_name("Admin"), ItemType.PRODUCT_TYPE, product_type.id)
        saved = client.put(report_url, headers=auth_header_user_permissions, json={"completed": True})
        assert saved.status_code == 200
        assert "warning" not in saved.json

        # A hidden story can't be smuggled in when creating a report either.
        new_report_id = str(uuid.uuid4())
        response = client.post(
            "/api/analyze/report-items",
            headers=auth_header_user_permissions,
            json={
                "id": new_report_id,
                "title": "Smuggled story",
                "report_item_type_id": own_report.report_item_type_id,
                "stories": [hidden_story.id],
            },
        )
        assert response.status_code == 404
        assert ReportItem.get(new_report_id) is None

    def test_analyze_scopes_pages_details_and_worker_reads(self, app, session, auth_header_user_permissions, api_header):
        from core.model.permission import Permission
        from core.model.report_item import AttributeType, ReportItem, ReportItemAttribute
        from core.model.report_item_type import ReportItemType
        from core.model.role import Role
        from core.model.role_based_access import ItemType

        client = app.test_client(use_cookies=False)
        headers = auth_header_user_permissions
        role = Role.filter_by_name("User")
        role.permissions = Permission.get_bulk(["ANALYZE_ACCESS"])
        role.tlp_level = TLPLevel.CLEAR
        visible = create_rbac_report_item("scope1284 C")
        second = create_rbac_report_item("scope1284 D")
        high = create_rbac_report_item("scope1284 A")
        high.attributes.append(ReportItemAttribute(attribute_type=AttributeType.TLP, value="red"))
        other_type = ReportItemType(title="Restricted report type")
        hidden = ReportItem(title="RBAC scope1284 B Report", report_item_type_id=other_type.id)
        session.add_all([other_type, hidden])
        session.commit()
        grant_acl(role, ItemType.REPORT_ITEM_TYPE, visible.report_item_type_id, read_only=True)

        for collection, detail in [("report-items", "report-items"), ("reports", "report")]:
            params = {"search": "scope1284", "limit": 1, "order": "title_asc", "fetch_all": "true"}
            for page, item in enumerate([visible, second], start=1):
                response = client.get(f"/api/analyze/{collection}", query_string=params | {"page": page}, headers=headers)
                assert response.status_code == 200
                assert response.json["total_count"] == 2
                assert [row["id"] for row in response.json["items"]] == [item.id]
            assert client.get(f"/api/analyze/{detail}/{visible.id}", headers=headers).status_code == 200
            for denied in [high, hidden]:
                assert client.get(f"/api/analyze/{detail}/{denied.id}", headers=headers).status_code == 403

        for suffix in ["revisions", "revisions/1"]:
            assert client.get(f"/api/analyze/report-items/{high.id}/{suffix}", headers=headers).status_code == 403
        worker_url = f"/api/worker/report-items/{high.id}"
        assert client.get(worker_url, headers=headers).status_code == 401
        worker_response = client.get(worker_url, headers=api_header)
        assert worker_response.status_code == 200
        assert worker_response.json["id"] == high.id
        assert client.get(f"/api/analyze/report-items/{high.id}", headers=api_header).status_code == 401
        assert client.get("/api/isalive").status_code == 200

    def test_report_stories_require_report_read_access(self, client, session, auth_header_user_permissions):
        from core.model.role import Role
        from core.model.role_based_access import ItemType

        report = create_rbac_report_item("report-stories-restricted-type")
        admin_role = Role.filter_by_name("Admin")
        assert admin_role is not None
        grant_acl(admin_role, ItemType.REPORT_ITEM_TYPE, report.report_item_type_id)

        response = client.get(f"/api/analyze/report-items/{report.id}/stories", headers=auth_header_user_permissions)
        assert response.status_code == 403
        assert "report" not in response.json
