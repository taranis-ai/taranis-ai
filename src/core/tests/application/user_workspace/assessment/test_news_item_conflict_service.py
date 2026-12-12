import uuid

import pytest

from core.model.news_item import NewsItem
from core.model.news_item_conflict import NewsItemConflict
from core.model.story import Story
from tests.application.support.builders import build_news_item_payload, create_story


@pytest.fixture
def conflict_store():
    NewsItemConflict.flush_store()
    yield
    NewsItemConflict.flush_store()


@pytest.mark.usefixtures("session")
def test_add_selected_items_clears_resolved_conflict_and_reevaluates_the_rest(client, auth_header, conflict_store):
    shared, fresh = build_news_item_payload(), build_news_item_payload()
    local = create_story(news_items=[shared])
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    for story_id in (first, second):
        Story.handle_conflicting_news_items({"id": story_id, "news_items": [shared, fresh]})
    endpoint = "/api/connectors/conflicts/news-items"
    form = client.get(endpoint, headers=auth_header).json["items"][0]
    response = client.post(endpoint, json={"incoming_story_id": first, "version": form["version"]}, headers=auth_header)

    assert response.status_code == 200
    assert response.json["added_ids"] == [fresh["id"]]
    assert NewsItem.get(shared["id"]).story_id == local.id
    remaining = client.get(endpoint, headers=auth_header).json["items"]
    assert {row["incoming_story_id"] for row in remaining} == {second}
    assert {row["news_item_id"] for row in remaining} == {shared["id"], fresh["id"]}


@pytest.mark.usefixtures("session")
def test_inbound_resolution_only_cancels_deleted_candidates(client, auth_header, conflict_store, monkeypatch):
    item = build_news_item_payload()
    local_id = create_story(news_items=[item]).id
    incoming = {"id": str(uuid.uuid4()), "title": "Incoming", "news_items": [item]}
    Story.handle_conflicting_news_items(incoming)
    cancelled = []
    refreshed = []
    monkeypatch.setattr("core.service.news_item_conflict.cancel_misp_auto_update_jobs", cancelled.extend)
    monkeypatch.setattr("core.service.story.refresh_misp_auto_update_jobs", refreshed.extend)
    endpoint = "/api/connectors/conflicts/news-items"
    decision = {"incoming_story_id": incoming["id"], "version": client.get(endpoint, headers=auth_header).json["items"][0]["version"]}
    assert Story.update(local_id, {"title": "Analyst edit"})[1] == 200
    assert client.put(endpoint, headers=auth_header, json=decision).status_code == 409
    assert NewsItem.get(item["id"]).story_id == local_id
    decision["version"] = client.get(endpoint, headers=auth_header).json["items"][0]["version"]
    response = client.put(endpoint, headers=auth_header, json=decision)
    assert response.status_code == 200
    assert NewsItem.get(item["id"]).story_id == incoming["id"]
    assert cancelled == [local_id]
    assert refreshed == []
    assert not NewsItemConflict.conflict_store
