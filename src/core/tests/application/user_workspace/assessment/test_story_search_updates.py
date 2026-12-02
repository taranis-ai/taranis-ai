from __future__ import annotations

import uuid

import pytest

from core.model.story import Story
from tests.application.support.builders import create_story


def _search_story_ids(client, auth_header, search_term: str) -> set[str]:
    response = client.get(
        "/api/assess/stories",
        headers=auth_header,
        query_string={"search": search_term, "limit": 20, "offset": 0},
    )

    assert response.status_code == 200
    payload = response.get_json()
    return {item["id"] for item in payload["items"]}


@pytest.mark.usefixtures("session")
def test_story_search_does_not_match_updated_description(client, auth_header, story_search_story_payload):
    story = create_story(story_search_story_payload)
    description_search_term = f"updated description {uuid.uuid4().hex}"

    response, status = Story.update(story.id, {"description": description_search_term})

    assert status == 200
    assert response["id"] == story.id
    assert story.id not in _search_story_ids(client, auth_header, description_search_term)
    assert story.id in _search_story_ids(client, auth_header, story.title)


@pytest.mark.usefixtures("session")
def test_story_search_matches_updated_summary(client, auth_header, story_search_story_payload):
    story = create_story(story_search_story_payload)
    summary_search_term = f"updated summary {uuid.uuid4().hex}"

    response, status = Story.update(story.id, {"summary": summary_search_term})

    assert status == 200
    assert response["id"] == story.id
    assert story.id in _search_story_ids(client, auth_header, summary_search_term)


@pytest.mark.usefixtures("session")
def test_story_search_reflects_grouped_news_item_text(client, auth_header, story_search_story_payloads):
    target_story_payload, source_story_payload = story_search_story_payloads
    target_story = create_story(target_story_payload)
    source_story = create_story(source_story_payload)
    moved_titles = [item.title for item in source_story.ordered_news_items]
    source_story.news_item_order = [item.id for item in reversed(source_story.ordered_news_items)]
    expected_order = [item.id for item in target_story.ordered_news_items] + source_story.news_item_order
    revision = target_story.revision

    assert source_story.id in _search_story_ids(client, auth_header, moved_titles[0])

    response, status = Story.group_stories([target_story.id, source_story.id])

    assert status == 200
    assert response["id"] == target_story.id

    assert [item.id for item in target_story.ordered_news_items] == expected_order
    assert target_story.revision == revision + 1
    for title in moved_titles:
        search_results = _search_story_ids(client, auth_header, title)
        assert target_story.id in search_results
        assert source_story.id not in search_results


@pytest.mark.usefixtures("session")
def test_partial_move_updates_both_searchable_stories(client, auth_header, story_search_story_payloads):
    target_payload, source_payload = story_search_story_payloads
    selected = source_payload["news_items"][0]
    term = uuid.uuid4().hex
    selected["content"] = term
    source = create_story(source_payload)
    target = create_story(target_payload)
    assert _search_story_ids(client, auth_header, term) == {source.id}

    _, status = Story.move_items_to_story(target.id, [selected["id"]])

    assert status == 200
    assert source.news_items
    assert _search_story_ids(client, auth_header, term) == {target.id}


def test_failed_story_group_restores_item_ownership(stories, monkeypatch):
    target, source = [Story.get(story_id) for story_id in stories[:2]]
    original_orders = [[item.id for item in story.ordered_news_items] for story in (target, source)]

    def fail_status_update(*args, **kwargs):
        raise RuntimeError("status update failed")

    monkeypatch.setattr(Story, "update_status", fail_status_update)
    _, status = Story.group_stories([target.id, source.id])

    assert status == 500
    assert [[item.id for item in story.ordered_news_items] for story in (target, source)] == original_orders
