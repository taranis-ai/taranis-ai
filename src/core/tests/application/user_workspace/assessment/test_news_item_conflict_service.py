import uuid

import pytest

from core.model.news_item import NewsItem
from core.model.news_item_conflict import NewsItemConflict
from core.model.story import Story
from tests.application.support.builders import build_news_item_payload, create_story


@pytest.fixture
def conflict_store(db):
    db.session.execute(db.delete(NewsItemConflict))
    db.session.commit()
    yield
    db.session.execute(db.delete(NewsItemConflict))
    db.session.commit()


def test_import_resolves_an_identity_match_under_a_different_id(stories, news_items, client, api_header, auth_header, conflict_store):
    owner_id, target_id = stories[:2]
    target_title = Story.get(target_id).title
    fresh = build_news_item_payload()
    duplicate = {**news_items[0], "id": str(uuid.uuid4())}
    incoming = {"id": target_id, "title": "Incoming title", "news_items": [fresh, duplicate]}

    response = client.post("/api/worker/stories", headers=api_header, json=incoming)

    assert response.status_code == 409
    assert response.json["error"]["conflicts_number"] == 1
    (conflict,) = client.get("/api/connectors/conflicts/news-items", headers=auth_header).json["items"]
    (match,) = conflict["matches"]
    assert match["existing_story_id"] == owner_id
    assert match["news_item_id"] == news_items[0]["id"]
    assert match["incoming_news_item_id"] == duplicate["id"]
    assert conflict["incoming_story"] == incoming
    assert Story.get(target_id).title == target_title
    assert NewsItem.get(fresh["id"]) is None

    resolution = {"version": conflict["version"], "existing_story_ids": [owner_id], "incoming_news_item_ids": [match["news_item_id"]]}
    endpoint = "/api/connectors/conflicts/news-items"
    invalid = {**incoming, "news_items": [{}]}
    assert client.put(endpoint, headers=auth_header, json={**resolution, "incoming_story": invalid}).status_code == 409
    assert NewsItem.get(match["news_item_id"]).story_id == owner_id
    assert NewsItemConflict.get(target_id)

    assert client.put(endpoint, headers=auth_header, json={**resolution, "incoming_story": incoming}).status_code == 200
    assert NewsItem.get(match["news_item_id"]) is None
    assert NewsItem.get(duplicate["id"]).story_id == NewsItem.get(fresh["id"]).story_id == target_id
    assert NewsItem.get(news_items[1]["id"]).story_id == target_id
    assert NewsItemConflict.get(target_id) is None


def test_keep_local_stories_adds_selected_new_articles(client, auth_header, api_header, conflict_store):
    duplicate, fresh = build_news_item_payload(), build_news_item_payload()
    local = create_story(news_items=[duplicate])
    incoming = {"id": str(uuid.uuid4()), "news_items": [duplicate, fresh]}
    assert client.post("/api/worker/stories", headers=api_header, json=incoming).status_code == 409
    (conflict,) = client.get("/api/connectors/conflicts/news-items", headers=auth_header).json["items"]
    response = client.post(
        "/api/connectors/conflicts/news-items",
        headers=auth_header,
        json={
            "incoming_story_id": incoming["id"],
            "version": conflict["version"],
            "news_items": [fresh],
        },
    )
    assert response.status_code == 200
    assert NewsItem.get(duplicate["id"]).story_id == local.id
    assert NewsItem.get(fresh["id"]).story_id != local.id
    assert NewsItemConflict.get(incoming["id"]) is None


@pytest.mark.usefixtures("session")
def test_inbound_resolution_only_cancels_deleted_candidates(
    client,
    auth_header,
    conflict_store,
    monkeypatch,
):
    surviving_id = create_story(news_items=[build_news_item_payload()]).id
    transferred = build_news_item_payload()
    deleted_id = create_story(news_items=[transferred]).id
    incoming = {"id": surviving_id, "title": "Resolved story", "news_items": [transferred]}
    assert Story.add_or_update(incoming)[1] == 409
    cancelled = []
    refreshed = []
    monkeypatch.setattr("core.service.news_item_conflict.cancel_misp_auto_update_jobs", cancelled.extend)
    monkeypatch.setattr("core.service.story.refresh_misp_auto_update_jobs", refreshed.extend)

    response = client.put(
        "/api/connectors/conflicts/news-items",
        json={
            "version": client.get("/api/connectors/conflicts/news-items", headers=auth_header).json["items"][0]["version"],
            "existing_story_ids": [deleted_id],
            "incoming_news_item_ids": [transferred["id"]],
            "incoming_story": incoming,
        },
        headers=auth_header,
    )

    assert response.status_code == 200
    assert NewsItem.get(transferred["id"]).story_id == surviving_id
    assert cancelled == [deleted_id]
    assert refreshed == []
    assert NewsItemConflict.get(surviving_id) is None
