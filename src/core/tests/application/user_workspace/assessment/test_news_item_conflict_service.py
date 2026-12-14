import uuid

import pytest

from core.managers.db_manager import db
from core.model.news_item import NewsItem
from core.model.news_item_conflict import NewsItemConflict
from core.model.report_item import ReportItem
from core.model.story import Story
from tests.application.support.builders import build_news_item_payload, create_report, create_story


@pytest.fixture
def conflict_store():
    NewsItemConflict.flush_store()
    yield
    NewsItemConflict.flush_store()


@pytest.mark.usefixtures("session")
def test_add_selected_items_clears_resolved_conflict_and_reevaluates_the_rest(
    client,
    auth_header,
    conflict_store,
    monkeypatch,
):
    remaining_story_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    resolved_story_id = str(uuid.uuid4())
    NewsItemConflict.register(resolved_story_id, "resolved-item", "existing-story", {"id": resolved_story_id})
    for story_id in remaining_story_ids:
        NewsItemConflict.register(story_id, f"{story_id}-item", "existing-story", {"id": story_id})
    reevaluated = []

    def rebuild(snapshot):
        story_id = snapshot["id"]
        reevaluated.append(story_id)
        NewsItemConflict.register(story_id, f"{story_id}-item", "existing-story", snapshot)
        return {"error": {"conflicts_number": 1}}, 409

    monkeypatch.setattr(Story, "add_or_update", rebuild)
    news_item = build_news_item_payload()

    response = client.post(
        "/api/connectors/conflicts/news-items",
        json={"incoming_story_id": resolved_story_id, "news_items": [news_item]},
        headers=auth_header,
    )

    assert response.status_code == 200
    assert response.get_json() == {"message": "News items added successfully", "added_ids": [news_item["id"]]}
    assert resolved_story_id not in NewsItemConflict.story_index
    assert all(conflict.incoming_story_id != resolved_story_id for conflict in NewsItemConflict.conflict_store.values())
    assert reevaluated == remaining_story_ids
    assert set(NewsItemConflict.story_index) == set(remaining_story_ids)
    assert {conflict.incoming_story_id for conflict in NewsItemConflict.conflict_store.values()} == set(remaining_story_ids)


@pytest.mark.usefixtures("session")
def test_inbound_resolution_only_cancels_deleted_candidates(
    client,
    auth_header,
    admin_user,
    conflict_store,
    monkeypatch,
):
    surviving_story = create_story(news_items=[build_news_item_payload()])
    deleted_story = create_story(news_items=[build_news_item_payload()])
    NewsItemConflict.register(surviving_story.id, "conflicting-item", deleted_story.id, {"id": surviving_story.id})
    cancelled = []
    refreshed = []
    ungrouped_by = []

    monkeypatch.setattr(Story, "delete_news_items", lambda news_item_ids: None)

    def ungroup(story_ids, user, commit):
        ungrouped_by.append(user.id)
        db.session.delete(deleted_story)
        return {"message": "Ungrouping Stories successful"}, 200

    monkeypatch.setattr(Story, "ungroup_multiple_stories", ungroup)
    monkeypatch.setattr(
        Story,
        "add",
        lambda incoming_story, commit: ({"message": "Story added successfully", "story_id": incoming_story["id"]}, 200),
    )
    monkeypatch.setattr("core.service.news_item_conflict.cancel_misp_auto_update_jobs", cancelled.extend)
    monkeypatch.setattr("core.service.story.refresh_misp_auto_update_jobs", refreshed.extend)

    response = client.put(
        "/api/connectors/conflicts/news-items",
        json={
            "existing_story_ids": [surviving_story.id, deleted_story.id],
            "incoming_news_item_ids": ["conflicting-item"],
            "incoming_story": {"id": surviving_story.id},
            "remaining_stories": [],
        },
        headers=auth_header,
    )

    assert response.status_code == 200
    assert response.get_json() == {"message": "Story added successfully", "story_id": surviving_story.id}
    assert cancelled == [deleted_story.id]
    assert refreshed == []
    assert ungrouped_by == [admin_user.id]
    assert surviving_story.id not in NewsItemConflict.story_index
    assert not NewsItemConflict.conflict_store


@pytest.fixture
def report_and_free_story(app, admin_user, story_relevance_report_payload_factory):
    """A committed story in a report and one outside, for a path that rolls back the transaction; deleted afterwards."""
    free_story = create_story(news_items=[build_news_item_payload()])
    report_story = create_story(news_items=[build_news_item_payload()])
    report = create_report(story_relevance_report_payload_factory())
    assert ReportItem.add_stories(report.id, [report_story.id], admin_user)[1] == 200
    story_ids = [free_story.id, report_story.id]
    yield story_ids, [free_story.news_items[0].id, report_story.news_items[0].id]
    db.session.rollback()
    ReportItem.delete(report.id)
    for story_id in story_ids:
        Story.delete_by_id(story_id, admin_user)


# #1258: resolving a conflict must not empty a report story, and a rejection must not delete any news item.
def test_resolution_rejects_report_stories_before_deleting_news_items(client, auth_header, conflict_store, report_and_free_story):
    story_ids, item_ids = report_and_free_story
    incoming_story_id = str(uuid.uuid4())
    NewsItemConflict.register(incoming_story_id, item_ids[1], story_ids[1], {"id": incoming_story_id})

    response = client.put(
        "/api/connectors/conflicts/news-items",
        json={
            "existing_story_ids": story_ids,
            "incoming_news_item_ids": item_ids,
            "incoming_story": {"id": incoming_story_id, "news_items": [build_news_item_payload()]},
        },
        headers=auth_header,
    )

    assert response.status_code == 409
    assert response.get_json() == {"error": "Story is used in a report"}
    db.session.expire_all()
    assert all(db.session.get(NewsItem, item_id) for item_id in item_ids)
    assert incoming_story_id in NewsItemConflict.story_index


# #1258: every story keeps at least one news item, also one that loses them without being one of the existing stories.
@pytest.mark.usefixtures("session")
def test_resolution_deletes_stories_it_empties(client, auth_header, conflict_store):
    existing_story = create_story(news_items=[build_news_item_payload()])
    emptied_story = create_story(news_items=[build_news_item_payload()])
    incoming_story_id = str(uuid.uuid4())
    NewsItemConflict.register(incoming_story_id, emptied_story.news_items[0].id, emptied_story.id, {"id": incoming_story_id})

    response = client.put(
        "/api/connectors/conflicts/news-items",
        json={
            "existing_story_ids": [existing_story.id],
            "incoming_news_item_ids": [emptied_story.news_items[0].id],
            "incoming_story": {"id": incoming_story_id, "title": "Incoming", "news_items": [build_news_item_payload()]},
        },
        headers=auth_header,
    )

    assert response.status_code == 200
    db.session.expire_all()
    assert Story.get(emptied_story.id) is None
