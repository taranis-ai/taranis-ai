"""Exercise overlapping transfers and search refresh against disposable PostgreSQL."""

import time
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from sqlalchemy import text

from core.model.story import Story
from tests.application.support.builders import build_news_item_payload, create_story


def test_partial_move(app, client, auth_header, db):
    def search_stories(term):
        response = client.get("/api/assess/stories", headers=auth_header, query_string={"search": term})
        assert response.status_code == 200
        return {story["id"] for story in response.json["items"]}

    triggers = db.session.execute(
        text("""
            SELECT event_manipulation, action_orientation FROM information_schema.triggers
            WHERE event_object_schema = current_schema() AND event_object_table = 'news_item'
              AND action_statement LIKE '%fts_refresh_parent_story_vector%'
        """)
    ).all()
    assert sorted(triggers) == [("DELETE", "STATEMENT"), ("INSERT", "STATEMENT"), ("UPDATE", "STATEMENT")]

    term = uuid4().hex
    first, second = build_news_item_payload(content=term), build_news_item_payload()
    source = create_story(news_items=[first, second])
    destination, competitor = [create_story(news_items=[build_news_item_payload()]) for _ in range(2)]
    before = [item.id for item in destination.ordered_news_items]
    assert search_stories(term) == {source.id}

    destination_id = destination.id
    waiting_session = Future()

    def move_both():
        with app.app_context():
            waiting_session.set_result(db.session.scalar(text("SELECT pg_backend_pid()")))
            return Story.move_items_to_story(destination_id, [first["id"], second["id"]])[1]

    # Hold the source until the other transfer has read both owners and is waiting for its story locks.
    Story.lock_for_update([source.id])
    with ThreadPoolExecutor(max_workers=1) as pool:
        move = pool.submit(move_both)
        try:
            pid = waiting_session.result(timeout=10)
            deadline = time.monotonic() + 10
            while not db.session.scalar(text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": pid}):
                assert time.monotonic() < deadline, "The competing move did not reach the source lock"
                time.sleep(0.02)
            assert Story.move_items_to_story(competitor.id, [first["id"]])[1] == 200
        finally:
            db.session.rollback()
        assert move.result(timeout=10) == 409

    assert search_stories(term) == {competitor.id}
    assert [item.id for item in source.ordered_news_items] == [second["id"]]
    assert [item.id for item in destination.ordered_news_items] == before


def test_concurrent_batches_preserve_group_order(app, db, api_header):
    stories = [create_story(news_items=[build_news_item_payload()]) for _ in range(4)]
    groups = [[story.id for story in stories[:2]], [story.id for story in stories[2:]]]
    expected = [[item.id for story in pair for item in story.ordered_news_items] for pair in (stories[:2], stories[2:])]
    db.session.remove()
    start = Barrier(2)

    def group(mappings):
        with app.test_client() as client:
            start.wait(timeout=10)
            response = client.put("/api/bots/stories/group-multiple", headers=api_header, json=mappings)
            assert response.status_code == 200

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(group, [groups, groups[::-1]]))

    for (target, source), articles in zip(groups, expected, strict=True):
        assert [item.id for item in Story.get(target).ordered_news_items] == articles
        assert Story.get(source) is None
