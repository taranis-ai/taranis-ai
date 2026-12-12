import uuid
from datetime import timedelta

import pytest

from core.model.news_item import NewsItem
from core.model.news_item_conflict import NewsItemConflict
from core.model.news_item_tag import NewsItemTagCluster
from core.model.story import Story
from core.model.user import User
from core.service.story_import import import_story
from tests.application.support.builders import build_news_item_payload, create_story


@pytest.fixture
def conflict_store():
    NewsItemConflict.delete_all()
    yield
    NewsItemConflict.delete_all()


@pytest.mark.usefixtures("session")
def test_add_selected_items_clears_resolved_conflict_and_reevaluates_the_rest(client, auth_header, conflict_store):
    shared, fresh = build_news_item_payload(), build_news_item_payload()
    local = create_story(news_items=[shared])
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    for story_id in (first, second):
        assert import_story({"id": story_id, "news_items": [{**shared, "id": str(uuid.uuid4())}, fresh]})[1] == 409
    endpoint = "/api/connectors/conflicts/news-items"
    form = client.get(endpoint, headers=auth_header).json["items"][0]
    response = client.post(endpoint, json={"incoming_story_id": first, "version": form["version"]}, headers=auth_header)

    assert response.status_code == 200
    assert response.json["added_ids"] == [fresh["id"]]
    assert NewsItem.get(shared["id"]).story_id == local.id
    remaining = client.get(endpoint, headers=auth_header).json["items"]
    assert {row["incoming_story_id"] for row in remaining} == {second}
    assert {match["news_item_id"] for match in remaining[0]["matches"]} == {shared["id"], fresh["id"]}
    decision = {"incoming_story_id": second, "version": remaining[0]["version"], "action": "discard"}
    assert client.post(endpoint, json=decision, headers=auth_header).status_code == 200
    assert not client.get(endpoint, headers=auth_header).json["items"]
    assert NewsItem.get(shared["id"]).story_id == local.id


@pytest.mark.usefixtures("session")
def test_inbound_resolution_only_cancels_deleted_candidates(client, auth_header, conflict_store, monkeypatch, session):
    item = build_news_item_payload()
    siblings = [{**build_news_item_payload(), "tags": [{"name": "retained", "tag_type": "misc"}]} for _ in range(2)]
    replaced = {**item, "id": str(uuid.uuid4()), "title": "Old headline at the same link", "tags": [{"name": "obsolete", "tag_type": "misc"}]}
    local_id = create_story(news_items=[replaced, *siblings]).id
    retained = build_news_item_payload()
    destination_id = create_story(news_items=[retained]).id
    incoming = {"id": destination_id, "title": "Incoming", "news_items": [item]}
    assert import_story({**incoming, "conflict": True})[1] == 409
    story_endpoint = f"/api/connectors/conflicts/stories/{destination_id}"
    version = client.get(story_endpoint, headers=auth_header).json["version"]
    resolution = {"version": version, "resolution": {"title": "Incoming"}}
    transfer = client.put(story_endpoint, headers=auth_header, json=resolution)
    assert transfer.status_code == 202
    assert transfer.json["incoming_story_id"] == destination_id
    assert client.get(story_endpoint, headers=auth_header).status_code == 404
    assert client.get("/api/dashboard", headers=auth_header).json["items"][0]["news_item_conflict_count"] == 1
    cancelled = []
    refreshed = []
    monkeypatch.setattr("core.service.news_item_conflict.cancel_misp_auto_update_jobs", cancelled.extend)
    monkeypatch.setattr("core.service.story.refresh_misp_auto_update_jobs", refreshed.extend)
    endpoint = "/api/connectors/conflicts/news-items"
    decision = {"incoming_story_id": incoming["id"], "version": client.get(endpoint, headers=auth_header).json["items"][0]["version"]}
    local_item = NewsItem.get(replaced["id"])
    local_item.published += timedelta(hours=1)
    session.commit()
    assert client.put(endpoint, headers=auth_header, json=decision).status_code == 409
    decision["version"] = client.get(endpoint, headers=auth_header).json["items"][0]["version"]
    assert Story.update(local_id, {"title": "Analyst edit"})[1] == 200
    assert client.put(endpoint, headers=auth_header, json=decision).status_code == 409
    assert NewsItem.get(replaced["id"]).story_id == local_id
    decision["version"] = client.get(endpoint, headers=auth_header).json["items"][0]["version"]
    response = client.put(endpoint, headers=auth_header, json=decision)
    assert response.status_code == 200
    assert NewsItem.get(item["id"]).story_id == incoming["id"]
    assert NewsItem.get(retained["id"]).story_id == destination_id
    assert Story.get(destination_id).title == "Incoming"
    assert session.get(NewsItemTagCluster, ("obsolete", "misc")) is None
    assert session.get(NewsItemTagCluster, ("retained", "misc")).story_count == 2
    assert cancelled == [local_id]
    assert refreshed == []
    assert not NewsItemConflict.get_count()

    retry = {"id": str(uuid.uuid4()), "title": "Replayed", "news_items": [item]}
    assert import_story(retry)[1] == 409
    assert Story.delete_by_id(destination_id, User.find_by_name("admin"))[1] == 200
    assert import_story(retry)[1] == 409
    assert Story.get(retry["id"]) is None
    review = client.get(endpoint, headers=auth_header).json["items"][0]
    assert review["matches"] == []
    assert client.get("/api/dashboard", headers=auth_header).json["items"][0]["news_item_conflict_count"] == 1
    decision = {"incoming_story_id": retry["id"], "version": review["version"]}
    assert client.put(endpoint, headers=auth_header, json=decision).status_code == 200
    assert NewsItem.get(item["id"]).story_id == retry["id"]


def test_misp_replacement_invalidates_linked_report_render(client, auth_header, api_header, session):
    from core.model.product import Product
    from core.model.product_type import ProductType
    from core.model.report_item import ReportItem
    from tests.application.support.rbac import create_rbac_report_item

    kept, removed = build_news_item_payload(), build_news_item_payload()
    story = create_story(news_items=[kept, removed])
    report = create_rbac_report_item("replacement")
    assert ReportItem.add_stories(report.id, [story.id], None)[1] == 200
    product = Product("Old output", ProductType.filter_by_title("Default TEXT Presenter").id, report_items=[report.id])
    product.render_result = "ZXhpc3RpbmcgcmVuZGVy"
    product.last_rendered = product.utcnow()
    session.add(product)
    session.commit()
    revision = report.revision

    incoming = {"id": story.id, "conflict": True, "news_items": [NewsItem.get(kept["id"]).to_dict()]}
    assert client.post("/api/worker/misp/stories", json=[incoming], headers=api_header).status_code == 409
    endpoint = f"/api/connectors/conflicts/stories/{story.id}"
    version = client.get(endpoint, headers=auth_header).json["version"]
    assert client.put(endpoint, json={"version": version, "resolution": {}}, headers=auth_header).status_code == 200
    assert [item.id for item in story.news_items] == [kept["id"]]
    assert report.revision == revision + 1
    assert product.render_result is None
    assert product.last_rendered is None
