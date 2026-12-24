from __future__ import annotations

import hashlib
import uuid
from datetime import datetime

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from core.managers.db_manager import db, handle_database_error
from core.model.news_item import NewsItem
from core.model.osint_source import OSINTSource
from core.model.report_item import ReportItem
from core.model.revision import ReportRevision, StoryRevision
from core.model.story import ReportItemStory, Story
from core.service.news_item import NewsItemService
from core.service.news_item_tag import NewsItemTagService
from core.service.story import StoryService


def _news_item_payload(source: str = "unit-test") -> dict:
    now = datetime.utcnow().replace(microsecond=0).isoformat()
    title = f"News Item {uuid.uuid4()}"
    content = f"content-{uuid.uuid4()}"
    return {
        "id": str(uuid.uuid4()),
        "title": title,
        "content": content,
        "source": source,
        "link": "https://example.invalid/story",
        "osint_source_id": "manual",
        "hash": NewsItem.get_hash(title=title, content=content),
        "collected": now,
        "published": now,
    }


def _create_story(news_item_count: int = 1) -> Story:
    payload = {
        "title": f"Story {uuid.uuid4()}",
        "description": "initial desc",
        "news_items": [_news_item_payload() for _ in range(news_item_count)],
    }
    result, status = Story.add(payload)
    story_id = result.get("story_id")
    assert story_id is not None
    assert status == 200
    story = Story.get(story_id)
    assert story is not None
    return story


def _fetch_story_revisions(story_id: str) -> list[StoryRevision]:
    query = db.select(StoryRevision).filter_by(story_id=story_id).order_by(StoryRevision.revision.asc())
    return list(db.session.execute(query).scalars())


def _fetch_report_revisions(report_id: str) -> list[ReportRevision]:
    query = db.select(ReportRevision).filter_by(report_item_id=report_id).order_by(ReportRevision.revision.asc())
    return list(db.session.execute(query).scalars())


@pytest.mark.usefixtures("session")
def test_story_revisions_are_created_on_updates(admin_user):
    story = _create_story()

    Story.update(story.id, {"title": "Updated Title"}, admin_user)
    db.session.refresh(story)
    revisions = _fetch_story_revisions(story.id)
    assert len(revisions) == 2
    assert story.revision == 2
    assert revisions[0].revision == 1
    assert revisions[0].note == "created"
    assert revisions[1].revision == 2
    assert revisions[1].data["title"] == "Updated Title"
    assert revisions[1].note == "update"
    assert revisions[1].created_by_id == admin_user.id

    Story.update(story.id, {"description": "Changed description"}, admin_user)
    db.session.refresh(story)
    revisions = _fetch_story_revisions(story.id)
    assert len(revisions) == 3
    assert story.revision == 3
    assert revisions[-1].revision == 3
    assert revisions[-1].data["description"] == "Changed description"
    assert revisions[-1].note == "update"
    assert revisions[-1].created_by_id == admin_user.id

    db.session.connection().execute(db.update(Story).where(Story.id == story.id).values(revision=4))
    with pytest.raises(StaleDataError), db.session.begin_nested():
        Story.update(story.id, {"revision": 3, "vote": "like", "title": "Stale title"}, admin_user)
    assert story.title == "Updated Title"
    assert story.likes == 0
    assert len(_fetch_story_revisions(story.id)) == 3


@pytest.mark.usefixtures("session")
def test_news_item_set_tags_creates_created_and_update_revisions(admin_user):
    story = _create_story()
    expected_actor = Story.resolve_actor(user=admin_user)

    response, status = story.news_items[0].set_tags(["apt29"], actor=expected_actor)

    assert status == 200
    assert response["message"] == "News item tags updated"
    db.session.refresh(story)
    revisions = _fetch_story_revisions(story.id)
    assert story.revision == 2
    assert story.last_change == expected_actor
    assert [revision.note for revision in revisions] == ["created", "set_news_item_tags"]
    assert revisions[-1].created_by_id == admin_user.id
    assert revisions[-1].data["last_change"] == expected_actor


@pytest.mark.usefixtures("session")
def test_news_item_set_tags_preserves_worker_actor():
    story = _create_story()
    story.last_change = "collector_rss_collector_99"
    db.session.commit()

    response, status = story.news_items[0].set_tags(["apt29"], actor=story.last_change)

    assert status == 200
    assert response["message"] == "News item tags updated"
    db.session.refresh(story)
    revisions = _fetch_story_revisions(story.id)
    assert story.revision == 2
    assert story.last_change == "collector_rss_collector_99"
    assert [revision.note for revision in revisions] == ["created", "set_news_item_tags"]
    assert revisions[-1].data["last_change"] == "collector_rss_collector_99"


@pytest.mark.usefixtures("session")
def test_set_found_bot_tags_marks_story_as_bot_actor():
    story = _create_story()
    assert story.news_items[0].set_tags(["existing-tag"], actor="bot")[1] == 200

    NewsItemTagService.set_found_bot_tags({story.news_items[0].id: ["apt29"]}, actor="bot")

    db.session.refresh(story)
    revisions = _fetch_story_revisions(story.id)
    assert story.revision == 3
    assert story.last_change == "bot"
    assert sorted(tag.name for tag in story.tags) == ["apt29", "existing-tag"]
    assert [revision.note for revision in revisions] == ["created", "set_news_item_tags", "set_news_item_tags"]
    assert revisions[-1].data["last_change"] == "bot"


@pytest.mark.usefixtures("session")
def test_news_item_service_update_creates_story_revisions(admin_user):
    payload = {
        "title": f"Story {uuid.uuid4()}",
        "description": "initial desc",
        "news_items": [_news_item_payload(source="manual")],
    }
    result, status = Story.add(payload)
    assert status == 200
    story = Story.get(result["story_id"])
    assert story is not None
    news_item = story.news_items[0]

    response, status = NewsItemService.update(news_item.id, {"title": "Updated News Item"}, admin_user)

    assert status == 200
    assert response["story_id"] == story.id
    db.session.refresh(story)
    revisions = _fetch_story_revisions(story.id)
    assert story.revision == 2
    assert [revision.note for revision in revisions] == ["created", "update_news_item"]
    assert revisions[-1].data["news_items"][0]["title"] == "Updated News Item"


@pytest.mark.usefixtures("session")
def test_story_add_single_news_item_detects_duplicates_by_identity():
    first = _news_item_payload(source="manual")
    second = {**first, "id": str(uuid.uuid4()), "content": "second-content"}

    first_response, first_status = Story.add_single_news_item(first)
    assert first_status == 200
    second_response, second_status = Story.add_single_news_item(second)
    assert second_status == 409
    assert second_response["error"] == "Identical news item found. Skipping..."
    assert second_response["skipped_news_item_story_id"] == first_response["story_id"]


@pytest.mark.usefixtures("session")
def test_manual_news_item_requires_title_on_create_and_edit(admin_user):
    payload = _news_item_payload() | {"title": "", "osint_source_id": OSINTSource.get_manual().id}
    response, status = Story.add_single_news_item(payload)
    assert status == 400 and "title" in response["error"]

    item = _create_story().news_items[0]
    response, status = NewsItemService.update(item.id, {"title": "<p>&nbsp;</p>", "content": "Body"}, admin_user)
    assert status == 400 and "title" in response["error"]


@pytest.mark.usefixtures("session")
@pytest.mark.parametrize("content_first, link", [(False, ""), (True, "https://example.invalid/story")])
def test_story_add_single_news_item_distinguishes_content_from_title_and_link(content_first, link):
    title = f"Incident {uuid.uuid4()}"
    source = OSINTSource("Collected articles", "", "RSS_COLLECTOR", enabled=False)
    db.session.add(source)
    db.session.flush()
    base_payload = _news_item_payload() | {"osint_source_id": source.id}
    titled_payload = {**base_payload, "title": title, "link": link}
    content_payload = {**base_payload, "id": str(uuid.uuid4()), "title": "", "link": "", "content": title + link}
    payloads = [content_payload, titled_payload] if content_first else [titled_payload, content_payload]

    items = []
    for payload in payloads:
        response, status = Story.add_single_news_item(payload)
        assert status == 200
        item = Story.get(response["story_id"]).news_items[0]
        items.append(item)

    assert items[0].hash != items[1].hash
    titled_item = items[1] if content_first else items[0]
    assert titled_item.hash == hashlib.sha256((title + link).encode()).hexdigest()


@pytest.mark.usefixtures("session")
def test_story_from_dict_accepts_news_item_tag_mapping():
    news_item = _news_item_payload(source="manual")
    news_item["tags"] = {
        "Example": {"name": "Example", "tag_type": "Organization"},
    }
    story_payload = {
        "title": f"Story {uuid.uuid4()}",
        "news_items": [news_item],
    }

    story = Story.from_dict(story_payload)

    assert len(story.tags) == 1
    assert story.tags[0].name == "Example"
    assert story.news_items[0].tags[0].tag_type == "Organization"


@pytest.mark.usefixtures("session")
def test_news_item_service_update_rejects_duplicate_identity(admin_user):
    first_story = _create_story()
    second_story = _create_story()
    first_news_item = first_story.news_items[0]
    second_news_item = second_story.news_items[0]
    first_news_item_id = first_news_item.id
    first_story_id = first_story.id

    update_payload = {
        "title": first_news_item.title,
        "link": first_news_item.link,
        "content": f"new-content-{uuid.uuid4()}",
    }
    response, status = NewsItemService.update(second_news_item.id, update_payload, admin_user)

    assert status == 409
    assert response["error"] == "Identical news item found. Skipping..."
    assert response["conflicting_news_item_id"] == first_news_item_id
    assert response["story_id"] == first_story_id


@pytest.mark.usefixtures("session")
def test_news_item_attribute_update_creates_story_revisions(admin_user):
    story = _create_story()
    news_item = story.news_items[0]
    actor = Story.last_change_for_user(admin_user)

    response, status = NewsItem.update_attributes(news_item.id, [{"key": "threat_actor", "value": "APT29"}], actor=actor)

    assert status == 200
    assert "updated" in response["message"]
    assert news_item.last_change == actor
    db.session.refresh(story)
    revisions = _fetch_story_revisions(story.id)
    assert story.revision == 2
    assert [revision.note for revision in revisions] == ["created", "update_news_item_attributes"]


@pytest.mark.usefixtures("session")
@pytest.mark.parametrize("action", ["delete", "ungroup"])
@pytest.mark.parametrize("custom_title", [False, True])
def test_primary_news_item_removal_uses_saved_order_and_preserves_custom_title(admin_user, action, custom_title):
    first_item = _news_item_payload(source="manual")
    first_item["title"] = "Primary title"
    second_item = _news_item_payload(source="manual")
    second_item["title"] = "Other title"
    third_item = _news_item_payload(source="manual")
    third_item["title"] = "Fallback title"

    result, status = Story.add(
        {
            "title": "Analyst title" if custom_title else "Primary title",
            "description": "initial desc",
            "news_items": [first_item, second_item, third_item],
        }
    )
    assert status == 200

    story = Story.get(result["story_id"])
    assert story is not None

    story.news_item_order = [first_item["id"], third_item["id"], second_item["id"]]
    db.session.commit()
    if action == "delete":
        response, status = NewsItemService.delete(first_item["id"], admin_user)
    else:
        response, status = Story.ungroup_news_items_from_story([first_item["id"]], admin_user)
        detached = Story.get(response["new_stories_ids"][0])
        assert detached.title == "Primary title"

    assert status == 200
    db.session.refresh(story)
    assert story.title == ("Analyst title" if custom_title else "Fallback title")
    assert [item.id for item in story.ordered_news_items] == [third_item["id"], second_item["id"]]


@pytest.mark.usefixtures("session")
def test_ungrouping_news_items_from_a_report_story_clears_product_renders(sample_report_type, admin_user):
    from core.model.product import Product
    from core.model.product_type import ProductType

    report_item, _ = ReportItem.add(
        {"title": "Ungroup report", "completed": False, "report_item_type_id": sample_report_type.id, "stories": []}, admin_user
    )
    assert isinstance(report_item, ReportItem)
    story = _create_story(news_item_count=2)
    ReportItem.add_stories(report_item.id, [story.id], admin_user)
    product_type = ProductType.filter_by_title("Default TEXT Presenter")
    assert product_type is not None
    product = Product("Ungroup product", product_type.id, report_items=[report_item.id])
    db.session.add(product)
    db.session.commit()
    assert product.update_render("cmVuZGVy")

    # The story stays in the report, but the ungrouped News Item leaves it while the render still contains it.
    _, status = Story.ungroup_news_items_from_story([story.news_items[0].id], admin_user)

    assert status == 200
    db.session.refresh(product)
    assert product.render_result is None
    assert product.last_rendered is None


@pytest.mark.usefixtures("session")
def test_story_creation_creates_created_revision():
    story = _create_story()

    revisions = _fetch_story_revisions(story.id)

    assert story.revision == 1
    assert len(revisions) == 1
    assert revisions[0].revision == 1
    assert revisions[0].note == "created"


@pytest.mark.usefixtures("session")
def test_story_creation_handles_mixed_timezone_published_dates(mixed_timezone_story_payload):
    expected_created = mixed_timezone_story_payload["expected_created"]
    expected_updated = mixed_timezone_story_payload["expected_updated"]
    result, status = Story.add(mixed_timezone_story_payload["payload"])

    assert status == 200
    story = Story.get(result["story_id"])
    assert story is not None
    assert story.created == expected_created
    assert story.updated == expected_updated
    assert story.to_dict()["created"] == "2023-12-31T22:30:00+00:00"
    assert story.to_dict()["updated"] == "2024-01-01T00:00:00+00:00"
    assert any(news_item.published == expected_created for news_item in story.news_items)


@pytest.mark.usefixtures("session")
def test_report_item_revisions_cover_create_and_update(sample_report_type, admin_user):
    payload = {
        "title": "Initial Report",
        "completed": False,
        "report_item_type_id": sample_report_type.id,
        "stories": [],
    }
    report_item, status = ReportItem.add(payload, admin_user)
    assert status == 200
    assert isinstance(report_item, ReportItem)
    assert report_item.revision == 1

    revisions = _fetch_report_revisions(report_item.id)
    assert len(revisions) == 1
    assert revisions[0].revision == 1
    assert revisions[0].data["title"] == "Initial Report"
    assert revisions[0].note == "created"
    assert revisions[0].created_by_id == admin_user.id

    ReportItem.update_report_item(report_item.id, {"title": "Updated Report"}, admin_user)
    db.session.refresh(report_item)
    revisions = _fetch_report_revisions(report_item.id)
    assert len(revisions) == 2
    assert report_item.revision == 2
    assert revisions[-1].revision == 2
    assert revisions[-1].data["title"] == "Updated Report"
    assert revisions[-1].note == "update"


@pytest.mark.usefixtures("session")
def test_report_add_stories_creates_created_and_update_revisions(sample_report_type, admin_user):
    payload = {
        "title": "Initial Report",
        "completed": False,
        "report_item_type_id": sample_report_type.id,
        "stories": [],
    }
    report_item, status = ReportItem.add(payload, admin_user)
    assert isinstance(report_item, ReportItem)
    assert status == 200
    story = _create_story()

    response, status = ReportItem.add_stories(report_item.id, [story.id], admin_user)

    assert status == 200
    assert response["message"].startswith("Successfully added")
    db.session.refresh(report_item)
    revisions = _fetch_report_revisions(report_item.id)
    assert report_item.revision == 2
    assert [revision.note for revision in revisions] == ["created", "add_stories"]


@pytest.mark.usefixtures("session")
def test_story_attach_and_delete_race_on_the_story_revision(sample_report_type, admin_user):
    report_item, _ = ReportItem.add(
        {"title": "Race report", "completed": False, "report_item_type_id": sample_report_type.id, "stories": []}, admin_user
    )
    assert isinstance(report_item, ReportItem)
    attached, deleted = _create_story(), _create_story()
    attached_revision = attached.revision

    assert ReportItem.add_stories(report_item.id, [attached.id], admin_user)[1] == 200
    db.session.refresh(attached)
    assert attached.revision == attached_revision + 1
    with pytest.raises(IntegrityError), db.session.begin_nested():
        db.session.execute(db.delete(Story).where(Story.id == attached.id))
    assert ReportItemStory.is_assigned(attached.id)

    db.session.connection().execute(db.update(Story).where(Story.id == deleted.id).values(revision=deleted.revision + 1))
    with pytest.raises(StaleDataError) as stale, db.session.begin_nested():
        Story.delete_by_id(deleted.id, admin_user)
    assert handle_database_error(stale.value)[1] == 409


@pytest.mark.usefixtures("session")
def test_story_delete_fails_when_an_attach_commits_after_the_report_check(sample_report_type, admin_user, monkeypatch):
    report_item, _ = ReportItem.add(
        {"title": "Late attach report", "completed": False, "report_item_type_id": sample_report_type.id, "stories": []}, admin_user
    )
    assert isinstance(report_item, ReportItem)
    story = _create_story()
    story_id = story.id
    # The delete checked membership before a concurrent attach committed the link and the next story revision.
    monkeypatch.setattr(Story, "is_assigned_to_report", classmethod(lambda cls, story_ids: False))
    connection = db.session.connection()
    connection.execute(db.insert(ReportItemStory).values(report_item_id=report_item.id, story_id=story_id))
    connection.execute(db.update(Story).where(Story.id == story_id).values(revision=story.revision + 1))

    with pytest.raises(StaleDataError) as stale, db.session.begin_nested():
        Story.delete_by_id(story_id, admin_user)

    db.session.expire_all()
    assert ReportItemStory.is_assigned(story_id)
    assert Story.get(story_id) is not None
    assert handle_database_error(stale.value)[1] == 409


@pytest.mark.usefixtures("session")
def test_empty_story_cleanup_fails_when_an_attach_commits_after_loading(sample_report_type, admin_user):
    linked, late = _create_story(), _create_story()
    report_item, _ = ReportItem.add(
        {"title": "Cleanup report", "completed": False, "report_item_type_id": sample_report_type.id, "stories": [linked.id]},
        admin_user,
    )
    assert isinstance(report_item, ReportItem)
    db.session.execute(db.update(NewsItem).where(NewsItem.story_id.in_([linked.id, late.id])).values(story_id=None))
    db.session.commit()
    late_id, late_revision = late.id, late.revision
    # The cleanup has loaded the empty stories when a concurrent attach of the second one to the same report commits.
    connection = db.session.connection()
    connection.execute(db.insert(ReportItemStory).values(report_item_id=report_item.id, story_id=late_id))
    connection.execute(db.update(Story).where(Story.id == late_id).values(revision=late_revision + 1))

    with pytest.raises(StaleDataError), db.session.begin_nested():
        StoryService.delete_stories_with_no_items()

    db.session.expire_all()
    assert ReportItemStory.is_assigned(late_id)
    assert Story.get(late_id) is not None


@pytest.mark.usefixtures("session")
def test_report_revisions_keep_story_ids_and_show_deleted_stories_by_id(sample_report_type, admin_user):
    report_item, _ = ReportItem.add(
        {"title": "History report", "completed": False, "report_item_type_id": sample_report_type.id, "stories": []}, admin_user
    )
    assert isinstance(report_item, ReportItem)
    kept_story, deleted_story = _create_story(), _create_story()
    deleted_story_id, deleted_story_title = deleted_story.id, deleted_story.title
    ReportItem.add_stories(report_item.id, [kept_story.id, deleted_story_id], admin_user)
    saved_revision = _fetch_report_revisions(report_item.id)[-1]
    snapshot = saved_revision.data

    assert snapshot["stories"] == [kept_story.id, deleted_story_id]
    assert "story_context" not in snapshot
    assert deleted_story_title not in str(snapshot)

    assert ReportItem.remove_stories(report_item.id, [deleted_story_id], admin_user)[1] == 200
    assert Story.delete_by_id(deleted_story_id, admin_user)[1] == 200
    db.session.refresh(saved_revision)
    assert saved_revision.data["stories"] == [kept_story.id, deleted_story_id]


@pytest.mark.usefixtures("session")
def test_report_rename_updates_existing_story_attribute(sample_report_type, admin_user):
    story, removed, added = _create_story(), _create_story(), _create_story()
    payload = {
        "title": "Initial Report",
        "completed": False,
        "report_item_type_id": sample_report_type.id,
        "stories": [story.id, removed.id],
    }
    report_item, status = ReportItem.add(payload, admin_user)
    assert isinstance(report_item, ReportItem)
    assert status == 200
    key = f"report_{report_item.id}"
    attribute = story.find_attribute_by_key(key)
    assert attribute is not None
    attribute_id = attribute.id
    opened_revision = story.revision

    change = {"title": "Renamed Report", "stories": [story.id, added.id]}
    assert ReportItem.update_report_item(report_item.id, change, admin_user)[1] == 200
    db.session.expire_all()
    attribute = story.find_attribute_by_key(key)
    assert attribute is not None
    assert (attribute.id, attribute.value) == (attribute_id, "Renamed Report")
    assert story.revision == opened_revision + 1
    detached = _fetch_story_revisions(removed.id)
    attached = _fetch_story_revisions(added.id)
    assert [entry.note for entry in detached] == ["created", "report_attach", "report_detach"]
    assert detached[-1].data["in_reports_count"] == 0
    assert [entry.note for entry in attached] == ["created", "report_attach"]
    assert attached[-1].data["in_reports_count"] == 1
    assert Story.update(story.id, {"attributes": [], "revision": opened_revision}, admin_user)[1] == 409
    assert _fetch_report_revisions(report_item.id)[-1].data["title"] == "Renamed Report"
