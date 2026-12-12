"""Exercise overlapping transfers and search refresh against disposable PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm.exc import StaleDataError

from core.model.news_item import NewsItem
from core.model.story import Story
from core.model.story_conflict import StoryConflict
from tests.application.support.builders import build_news_item_payload, create_osint_source, create_story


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

    # Keep the original ownership snapshot in this session while another transaction moves one item.
    original = list(source.news_items)
    competitor_id = competitor.id
    with app.app_context():
        assert Story.move_items_to_story(competitor_id, [first["id"]])[1] == 200
    assert {item.story_id for item in original} == {source.id}
    assert Story.move_items_to_story(destination.id, [first["id"], second["id"]])[1] == 409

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
            return response.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = sorted(pool.map(group, [groups, groups[::-1]]))
    # A serial replay can succeed. An overlapping batch must roll back on a stale revision.
    assert statuses in ([200, 409], [200, 200])

    for (target, source), articles in zip(groups, expected, strict=True):
        assert [item.id for item in Story.get(target).ordered_news_items] == articles
        assert Story.get(source) is None


def test_independent_imports_and_reviews_do_not_block(app, db):
    # These distinct destination IDs used to collide in the advisory lock table.
    first, second = [create_story(id=str(UUID(int=i)), news_items=[build_news_item_payload()]).id for i in (12, 40)]
    for review, status in ((False, 200), (True, 409)):
        try:
            assert Story.import_story({"id": first, "title": "First", "conflict": review})[1] == status
            with app.app_context():
                db.session.execute(text("SET LOCAL lock_timeout='500ms'"))
                assert Story.import_story({"id": second, "title": "Second", "conflict": review})[1] == status
                db.session.commit()
        finally:
            db.session.rollback()


def test_collection_and_import_cannot_both_create_the_same_article(app, db, api_header):
    item = build_news_item_payload(create_osint_source(rank=0).id)
    db.session.remove()
    # The producer and collector use different IDs and hash schemes for the same source URL.
    with app.test_request_context("/api/worker/stories", method="POST"):
        assert Story.import_story({"id": str(uuid4()), "title": "Imported", "news_items": [item]})[1] == 200
        with app.app_context(), app.test_client() as client:
            response = client.post("/api/worker/news-items", headers=api_header, json=[{**item, "id": str(uuid4())}])
        try:
            db.session.commit()
            assert response.status_code == 409
        except OperationalError as error:
            db.session.rollback()
            assert error.orig.sqlstate == "40001"
            assert response.status_code == 200
        assert len(db.session.scalars(select(NewsItem.id).where(NewsItem.link == item["link"])).all()) == 1


def test_stale_review_cannot_delete_a_newer_draft(app, db):
    story_id = create_story(news_items=[build_news_item_payload()]).id
    payload = {"id": story_id, "conflict": True, "title": "First"}
    assert Story.add_or_update(payload)[1] == 409
    draft = StoryConflict.get(story_id)
    with app.app_context():
        assert Story.add_or_update({**payload, "title": "Second"})[1] == 409
    db.session.delete(draft)
    with pytest.raises(StaleDataError):
        db.session.commit()
    db.session.rollback()
    assert StoryConflict.get(story_id).incoming_story["title"] == "Second"
