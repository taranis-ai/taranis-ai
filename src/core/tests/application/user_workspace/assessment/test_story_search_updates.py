from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from core.model.story import Story
from tests.application.support.builders import build_news_item_payload, create_story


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
def test_partial_move_updates_both_searchable_stories(client, auth_header, story_search_story_payloads, db):
    if db.engine.dialect.name == "postgresql":
        triggers = db.session.execute(
            text("""
            SELECT event_manipulation, action_orientation FROM information_schema.triggers
            WHERE event_object_schema = current_schema() AND event_object_table = 'news_item'
              AND action_statement LIKE '%fts_refresh_parent_story_vector%'
        """)
        ).all()
        assert sorted(triggers) == [("DELETE", "STATEMENT"), ("INSERT", "STATEMENT"), ("UPDATE", "STATEMENT")]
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


def test_concurrent_batches_preserve_group_order(db, app):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    if db.engine.dialect.name != "postgresql":
        pytest.skip("requires independent row locks")
    stories = [create_story(news_items=[build_news_item_payload()]) for _ in range(4)]
    groups = [[stories[0].id, stories[1].id], [stories[2].id, stories[3].id]]
    expected = [[item.id for story in pair for item in story.ordered_news_items] for pair in (stories[:2], stories[2:])]
    start = Barrier(2)

    def group(mappings):
        with app.app_context():
            start.wait(timeout=10)
            return Story.group_multiple_stories(mappings)[1]

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(group, [groups, groups[::-1]])) == [200, 200]
    db.session.expire_all()
    for (target, source), items in zip(groups, expected, strict=True):
        assert [item.id for item in Story.get(target).ordered_news_items] == items
        assert Story.get(source) is None


def test_concurrent_partial_move_preserves_both_owners(db, app, monkeypatch):
    from core.model.news_item import NewsItem

    if db.engine.dialect.name != "postgresql":
        pytest.skip("requires independent transactions")
    first, second = build_news_item_payload(), build_news_item_payload()
    source = create_story(news_items=[first, second])
    destination, competitor = [create_story(news_items=[build_news_item_payload()]) for _ in range(2)]
    before = [item.id for item in destination.ordered_news_items]
    competitor_id = competitor.id
    get_bulk = NewsItem.get_bulk

    def read_then_move(ids):
        selected = get_bulk(ids)
        with app.app_context():
            db.session.execute(db.update(NewsItem).where(NewsItem.id == first["id"]).values(story_id=competitor_id))
            db.session.commit()
        return selected

    monkeypatch.setattr(NewsItem, "get_bulk", staticmethod(read_then_move))
    assert Story.move_items_to_story(destination.id, [first["id"], second["id"]])[1] == 409
    db.session.expire_all()
    assert NewsItem.get(first["id"]).story_id == competitor_id
    assert NewsItem.get(second["id"]).story_id == source.id
    assert [item.id for item in destination.ordered_news_items] == before


def test_failed_story_group_restores_item_ownership(stories, monkeypatch):
    target, source = [Story.get(story_id) for story_id in stories[:2]]
    original_orders = [[item.id for item in story.ordered_news_items] for story in (target, source)]

    def fail_status_update(*args, **kwargs):
        raise RuntimeError("status update failed")

    monkeypatch.setattr(Story, "update_status", fail_status_update)
    _, status = Story.group_stories([target.id, source.id])

    assert status == 500
    assert [[item.id for item in story.ordered_news_items] for story in (target, source)] == original_orders
