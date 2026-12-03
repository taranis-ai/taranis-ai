"""Exercise two overlapping transfers in the PostgreSQL E2E Core and read the search results over HTTP."""

import os
import time
from concurrent.futures import Future, ThreadPoolExecutor
from uuid import uuid4

import requests
from sqlalchemy import text

from core import create_app
from core.managers.db_manager import db
from core.model.story import Story
from tests.application.support.builders import build_news_item_payload, create_story


def search_stories(term):
    response = requests.get(
        "http://127.0.0.1:8080/api/worker/stories",
        headers={"Authorization": f"Bearer {os.environ['API_KEY']}"},
        params={"search": term},
        timeout=10,
    )
    response.raise_for_status()
    return {story["id"] for story in response.json()}


def check_partial_move(app):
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


if __name__ == "__main__":
    app = create_app(initial_setup=False)
    with app.app_context():
        check_partial_move(app)
