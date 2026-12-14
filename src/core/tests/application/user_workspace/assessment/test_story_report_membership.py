import pytest

from core.managers.db_manager import db
from core.model.news_item import NewsItem
from core.model.news_item_attribute import NewsItemAttribute
from core.model.osint_source import OSINTSource
from core.model.product import Product
from core.model.product_type import ProductType
from core.model.report_item import AttributeType, ReportItem, ReportItemAttribute
from core.model.revision import ReportRevision
from core.model.story import Story
from core.model.user import User
from core.service.news_item import NewsItemService
from core.service.report_story_sync import ReportStorySyncService
from core.service.story import StoryService
from tests.application.support.builders import build_news_item_payload, create_osint_source, create_report, create_story


# Issue #1177: clustering or moving news items must not silently drop a story from a report.


def _admin() -> User:
    admin = User.find_by_name("admin")
    assert admin is not None
    return admin


def _story(news_item_factory, story_factory, title: str, item_count: int = 1) -> Story:
    return create_story(story_factory([news_item_factory("manual") for _ in range(item_count)], title=title))


def _report_with_stories(report_factory, stories: list[Story], **extra_fields) -> ReportItem:
    report = create_report(report_factory(**extra_fields))
    if stories:
        response, status = ReportItem.add_stories(report.id, [story.id for story in stories], _admin())
        assert status == 200, response
    return report


def _reload_report(report_id: str) -> ReportItem:
    db.session.expire_all()
    report = ReportItem.get(report_id)
    assert report is not None
    return report


def _report_story_ids(report_id: str) -> list[str]:
    return [story.id for story in _reload_report(report_id).stories]


def _report_revision_notes(report_id: str) -> list[str | None]:
    query = db.select(ReportRevision.note).filter_by(report_item_id=report_id).order_by(ReportRevision.revision.asc())
    return list(db.session.execute(query).scalars())


@pytest.mark.usefixtures("app")
def test_absorbed_report_story_is_replaced_by_surviving_story(
    session,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
):
    report_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Report story")
    other_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Other story")
    report = _report_with_stories(story_relevance_report_payload_factory, [report_story])

    response, status = Story.group_stories([other_story.id, report_story.id], user=_admin())
    assert status == 200, response

    assert _report_story_ids(report.id) == [other_story.id]
    assert len(_reload_report(report.id).stories[0].news_items) == 2
    assert _report_revision_notes(report.id)[-1] == "group_stories"


@pytest.mark.parametrize(
    ("method", "path", "header_fixture", "api_module", "multiple"),
    [
        ("put", "/api/assess/stories/group", "auth_header", "core.api.assess", False),
        ("post", "/api/assess/stories/group", "auth_header", "core.api.assess", False),
        ("put", "/api/bots/stories/group", "api_header", "core.api.bots", False),
        ("put", "/api/bots/stories/group-multiple", "api_header", "core.api.bots", True),
    ],
    ids=["assess-put", "assess-post", "bot-group", "bot-group-multiple"],
)
def test_grouping_endpoints_invalidate_report_views(
    request,
    session,
    client,
    monkeypatch,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
    method,
    path,
    header_fixture,
    api_module,
    multiple,
):
    report_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Report story")
    other_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Other story")
    report = _report_with_stories(story_relevance_report_payload_factory, [report_story])
    invalidations = []

    def capture_invalidation(status, **kwargs):
        invalidations.append((status, kwargs))

    monkeypatch.setattr(f"{api_module}.invalidate_frontend_cache_on_success", capture_invalidation)
    story_ids = [other_story.id, report_story.id]

    response = getattr(client, method)(
        path,
        json=[story_ids] if multiple else story_ids,
        headers=request.getfixturevalue(header_fixture),
    )

    assert response.status_code == 200, response.get_json()
    assert _report_story_ids(report.id) == [other_story.id]
    assert invalidations == [(200, {"scopes": ("story_views", "report_views")})]


@pytest.mark.usefixtures("app")
def test_surviving_report_story_stays_and_records_revision(
    session,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
):
    report_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Report story")
    other_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Other story")
    report = _report_with_stories(story_relevance_report_payload_factory, [report_story])
    notes_before = _report_revision_notes(report.id)

    response, status = Story.group_stories([report_story.id, other_story.id], user=_admin())
    assert status == 200, response

    assert _report_story_ids(report.id) == [report_story.id]
    assert len(_reload_report(report.id).stories[0].news_items) == 2
    assert _report_revision_notes(report.id) == [*notes_before, "group_stories"]


@pytest.mark.usefixtures("app")
def test_grouping_two_stories_of_same_report_keeps_single_entry(
    session,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
):
    first_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "First story")
    second_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Second story")
    report = _report_with_stories(story_relevance_report_payload_factory, [first_story, second_story])

    response, status = Story.group_stories([first_story.id, second_story.id], user=_admin())
    assert status == 200, response

    assert _report_story_ids(report.id) == [first_story.id]
    assert _report_revision_notes(report.id)[-1] == "group_stories"


@pytest.mark.usefixtures("app")
def test_grouping_stories_from_different_reports_links_survivor_to_both(
    session,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
):
    first_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "First story")
    second_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Second story")
    first_report = _report_with_stories(story_relevance_report_payload_factory, [first_story])
    second_report = _report_with_stories(story_relevance_report_payload_factory, [second_story])

    response, status = Story.group_stories([first_story.id, second_story.id], user=_admin())
    assert status == 200, response

    assert _report_story_ids(first_report.id) == [first_story.id]
    assert _report_story_ids(second_report.id) == [first_story.id]
    assert _report_revision_notes(first_report.id)[-1] == "group_stories"
    assert _report_revision_notes(second_report.id)[-1] == "group_stories"


@pytest.mark.usefixtures("app")
def test_completed_report_keeps_story_and_status(
    session,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
):
    report_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Report story")
    other_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Other story")
    report = _report_with_stories(story_relevance_report_payload_factory, [report_story], completed=True)

    response, status = Story.group_stories([other_story.id, report_story.id], user=_admin())
    assert status == 200, response

    reloaded = _reload_report(report.id)
    assert [story.id for story in reloaded.stories] == [other_story.id]
    # Status handling is out of scope for #1177 and follows with the report lifecycle (#1048).
    assert reloaded.completed is True


@pytest.mark.usefixtures("app")
def test_surviving_story_gets_report_attribute(
    session,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
):
    report_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Report story")
    other_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Other story")
    report = _report_with_stories(story_relevance_report_payload_factory, [report_story])

    response, status = Story.group_stories([other_story.id, report_story.id], user=_admin())
    assert status == 200, response

    db.session.expire_all()
    surviving_story = Story.get(other_story.id)
    assert surviving_story is not None
    assert surviving_story.find_attribute_by_key(f"report_{report.id}") is not None


@pytest.mark.usefixtures("app")
def test_partial_move_keeps_report_story_and_records_revision(
    session,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
):
    report_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Report story", item_count=2)
    target_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Target story")
    report = _report_with_stories(story_relevance_report_payload_factory, [report_story])
    moved_item_id = report_story.news_items[0].id

    response, status = Story.move_items_to_story(target_story.id, [moved_item_id], user=_admin())
    assert status == 200, response

    reloaded = _reload_report(report.id)
    assert [story.id for story in reloaded.stories] == [report_story.id]
    assert moved_item_id not in {item.id for item in reloaded.stories[0].news_items}
    assert _report_revision_notes(report.id)[-1] == "move_items_to_story"


@pytest.mark.usefixtures("app")
def test_grouping_without_report_stories_leaves_reports_untouched(
    session,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
):
    unrelated_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Unrelated report story")
    report = _report_with_stories(story_relevance_report_payload_factory, [unrelated_story])
    notes_before = _report_revision_notes(report.id)
    first_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "First story")
    second_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Second story")

    response, status = Story.group_stories([first_story.id, second_story.id], user=_admin())
    assert status == 200, response

    assert _report_story_ids(report.id) == [unrelated_story.id]
    assert _report_revision_notes(report.id) == notes_before


@pytest.mark.usefixtures("app")
def test_grouping_recomputes_report_story_tlp_and_records_revision(
    session,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
):

    clear_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Clear report story")
    red_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Red story")
    red_story.news_items[0].upsert_attribute(NewsItemAttribute(key="TLP", value="red"))
    red_story.update_status()
    db.session.commit()
    assert clear_story.tlp_level.value == "clear"
    assert red_story.tlp_level.value == "red"
    report = _report_with_stories(story_relevance_report_payload_factory, [clear_story])

    response, status = Story.group_stories([clear_story.id, red_story.id], user=_admin())
    assert status == 200, response

    assert _reload_report(report.id).stories[0].tlp_level.value == "red"
    query = db.select(ReportRevision).filter_by(report_item_id=report.id).order_by(ReportRevision.revision.desc())
    latest = db.session.execute(query).scalars().first()
    assert latest is not None
    assert latest.note == "group_stories"
    # Report payloads embed only id, title and links of stories (#1290), so the snapshot carries no TLP.
    assert clear_story.id in latest.data["stories"]


@pytest.mark.parametrize("target_already_selected", [False, True], ids=["target-not-selected", "target-already-selected"])
@pytest.mark.usefixtures("app")
def test_grouping_points_story_attribute_selection_to_surviving_story(
    session,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    target_already_selected,
):
    from uuid import uuid4

    from core.model.attribute import Attribute, AttributeType
    from core.model.report_item_type import ReportItemType

    absorbed_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Absorbed story")
    target_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Target story")
    other_story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Other story")
    selected = [absorbed_story, target_story] if target_already_selected else [absorbed_story, other_story]

    suffix = uuid4().hex
    story_attr_def = Attribute(name=f"story_ref_{suffix}", description="Referenced stories attribute", attribute_type=AttributeType.STORY)
    db.session.add(story_attr_def)
    db.session.flush()
    report_type = ReportItemType(
        title=f"Grouping Attribute Report Type {suffix}",
        description="Report type with STORY attribute",
        attribute_groups=[
            {
                "index": 0,
                "title": "Analysis",
                "description": "Analysis attributes",
                "attribute_group_items": [
                    {
                        "index": 0,
                        "attribute_id": story_attr_def.id,
                        "title": "Referenced Stories",
                        "description": "Referenced stories",
                        "required": False,
                    }
                ],
            }
        ],
    )
    db.session.add(report_type)
    db.session.commit()

    report_id = str(uuid4())
    report, status = ReportItem.add(
        {
            "id": report_id,
            "title": f"Grouping Attribute Report {suffix}",
            "completed": False,
            "report_item_type_id": report_type.id,
            "stories": [story.id for story in selected],
        },
        _admin(),
    )
    assert status == 200

    try:
        story_attr = next(attr for attr in report.attributes if attr.attribute_type == AttributeType.STORY)
        _, update_status = ReportItem.update_report_item(
            report_id, {"attributes": {story_attr.id: ",".join(story.id for story in selected)}}, _admin()
        )
        assert update_status == 200

        response, status = Story.group_stories([target_story.id, absorbed_story.id], user=_admin())
        assert status == 200, response

        expected_ids = [target_story.id] if target_already_selected else [target_story.id, other_story.id]
        reloaded = _reload_report(report_id)
        story_attr_after = next(attr for attr in reloaded.attributes if attr.attribute_type == AttributeType.STORY)
        assert story_attr_after.value == ",".join(expected_ids)
        assert reloaded.to_detail_dict()["used_story_ids"] == expected_ids

        query = db.select(ReportRevision).filter_by(report_item_id=report_id).order_by(ReportRevision.revision.desc())
        latest_revision = db.session.execute(query).scalars().first()
        assert latest_revision is not None
        assert latest_revision.note == "group_stories"
        assert latest_revision.data["used_story_ids"] == expected_ids
    finally:
        if ReportItem.get(report_id):
            ReportItem.delete(report_id)
        if ReportItemType.get(report_type.id):
            db.session.delete(ReportItemType.get(report_type.id))
        if Attribute.get(story_attr_def.id):
            db.session.delete(Attribute.get(story_attr_def.id))
        db.session.commit()


@pytest.mark.usefixtures("app")
def test_locked_report_lookup_matches_report_lookup(
    session,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
):
    first, second, other = (
        _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, title)
        for title in ("First", "Second", "Other")
    )
    both = _report_with_stories(story_relevance_report_payload_factory, [first, second])
    only_second = _report_with_stories(story_relevance_report_payload_factory, [second])
    _report_with_stories(story_relevance_report_payload_factory, [other])
    _report_with_stories(story_relevance_report_payload_factory, [])

    expected = sorted([both.id, only_second.id])
    assert [report.id for report in ReportItem.get_for_stories([first.id, second.id])] == expected
    assert [report.id for report in ReportItem.lock_for_stories([first.id, second.id])] == expected
    assert ReportItem.lock_for_stories([]) == []


@pytest.mark.usefixtures("app")
def test_add_stories_records_the_current_report_title(
    session,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
):
    story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Added story")
    report = _report_with_stories(story_relevance_report_payload_factory, [])
    # Another request renames the report after this session loaded it.
    db.session.execute(
        db.update(ReportItem).where(ReportItem.id == report.id).values(title="Revised").execution_options(synchronize_session=False)
    )
    assert report.title != "Revised"

    response, status = ReportItem.add_stories(report.id, [story.id], _admin())

    assert status == 200, response
    report_tag = story.find_attribute_by_key(f"report_{report.id}")
    assert report_tag is not None and report_tag.value == "Revised"
    latest = db.select(ReportRevision.data).filter_by(report_item_id=report.id).order_by(ReportRevision.revision.desc()).limit(1)
    assert db.session.execute(latest).scalar_one()["title"] == "Revised"


# #1258: report_item_story restricts deleting a linked story, so no deletion drops a report link silently.
@pytest.mark.usefixtures("app")
def test_deleting_a_story_in_a_report_returns_409(
    session,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
):
    story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Report story")
    report = _report_with_stories(story_relevance_report_payload_factory, [story])
    in_report = ({"error": "Story is used in a report"}, 409)

    assert Story.delete_by_id(story.id, _admin()) == in_report
    assert NewsItemService.delete(story.news_items[0].id, _admin()) == in_report
    assert _report_story_ids(report.id) == [story.id]


def _add_story_field(report: ReportItem, stories: list[Story]) -> ReportItemAttribute:
    """Add a STORY field that selects the given stories."""
    field = ReportItemAttribute(value=",".join(story.id for story in stories), title="Stories", attribute_type=AttributeType.STORY)
    report.attributes.append(field)
    db.session.commit()
    return field


def _rendered_product(report: ReportItem) -> Product:
    product_type = ProductType.filter_by_title("Default TEXT Presenter")
    assert product_type is not None
    product = Product("Report product", product_type.id, report_items=[report.id])
    db.session.add(product)
    db.session.commit()
    assert product.update_render("cmVuZGVy")
    db.session.commit()
    return product


def _assert_detached(report: ReportItem, field: ReportItemAttribute, product: Product, remaining: list[Story], note: str) -> None:
    remaining_ids = [story.id for story in remaining]
    assert _report_story_ids(report.id) == remaining_ids
    assert db.session.get(ReportItemAttribute, field.id).value == ",".join(remaining_ids)
    assert _report_revision_notes(report.id)[-1] == note
    assert db.session.get(Product, product.id).render_result is None


# #1258: every persisted story has at least one news item; emptied stories leave their reports and are deleted.
@pytest.mark.usefixtures("app")
def test_empty_story_cleanup_detaches_and_deletes_report_stories(
    session,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
):
    emptied, kept = (
        _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, title) for title in ("Emptied", "Kept")
    )
    report = _report_with_stories(story_relevance_report_payload_factory, [emptied, kept])
    field = _add_story_field(report, [emptied, kept])
    product = _rendered_product(report)
    emptied_id = emptied.id
    # Leave an empty story behind, as older versions could.
    Story.delete_news_items([item.id for item in emptied.news_items])
    db.session.commit()

    assert StoryService.delete_stories_with_no_items() >= 1

    assert Story.get(emptied_id) is None
    _assert_detached(report, field, product, [kept], "delete_empty_stories")


@pytest.mark.usefixtures("app")
def test_forced_source_deletion_deletes_emptied_report_stories(session, story_relevance_report_payload_factory):
    source = create_osint_source(rank=0)
    emptied = create_story(news_items=[build_news_item_payload(source.id)])
    kept = create_story(news_items=[build_news_item_payload(source.id), build_news_item_payload()])
    report = _report_with_stories(story_relevance_report_payload_factory, [emptied, kept])
    field = _add_story_field(report, [emptied, kept])
    product = _rendered_product(report)
    # The kept story stays in its own report, whose render still holds the deleted news item.
    kept_report = _report_with_stories(story_relevance_report_payload_factory, [kept])
    kept_product = _rendered_product(kept_report)
    emptied_id, kept_id = emptied.id, kept.id

    assert OSINTSource.delete(source.id, force=True)[1] == 200

    assert Story.get(emptied_id) is None
    assert len(Story.get(kept_id).news_items) == 1
    _assert_detached(report, field, product, [kept], "delete_osint_source")
    assert _report_story_ids(kept_report.id) == [kept_id]
    assert _report_revision_notes(kept_report.id)[-1] == "delete_osint_source"
    assert db.session.get(Product, kept_product.id).render_result is None


@pytest.mark.usefixtures("app")
def test_forced_source_deletion_deletes_news_items_without_story(session):
    source = create_osint_source(rank=0)
    story = create_story(news_items=[build_news_item_payload(source.id)])
    item_id = story.news_items[0].id
    # Deleting all stories leaves their news items without a story (ON DELETE SET NULL).
    db.session.execute(db.update(NewsItem).where(NewsItem.id == item_id).values(story_id=None))
    db.session.execute(db.delete(Story).where(Story.id == story.id))
    db.session.commit()

    assert OSINTSource.delete(source.id, force=True)[1] == 200

    assert db.session.get(NewsItem, item_id) is None


@pytest.mark.usefixtures("app")
def test_deleting_all_stories_removes_report_links(
    session,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
):
    story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Report story")
    report = _report_with_stories(story_relevance_report_payload_factory, [story])
    field = _add_story_field(report, [story])
    product = _rendered_product(report)

    assert StoryService.delete_all(_admin())[1] == 200

    assert db.session.execute(db.select(Story.id)).first() is None
    _assert_detached(report, field, product, [], "delete_all_stories")


@pytest.mark.parametrize("path", ["add_stories", "update_report_item"])
@pytest.mark.usefixtures("app")
def test_attaching_uses_only_stories_locked_before_the_report(
    session,
    monkeypatch,
    path,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
):
    story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Late story")
    report = _report_with_stories(story_relevance_report_payload_factory, [])
    story_id, report_id = story.id, report.id
    lock_many = Story.lock_many
    calls = []

    def miss_story_on_first_lock(story_ids):
        # The story appears only after the first lock, so locking it later would happen after the report lock.
        calls.append(list(story_ids))
        locked = lock_many(story_ids)
        return {locked_id: locked_story for locked_id, locked_story in locked.items() if len(calls) > 1 or locked_id != story_id}

    monkeypatch.setattr(Story, "lock_many", staticmethod(miss_story_on_first_lock))
    if path == "add_stories":
        result = ReportItem.add_stories(report_id, [story_id], _admin())
    else:
        result = ReportItem.update_report_item(report_id, {"story_ids": [story_id]}, _admin())
    monkeypatch.undo()

    assert result == ({"error": "One or more stories were not found", "story_ids": [story_id]}, 404)
    assert len(calls) == 1
    # update_report_item rolls back the rejection, which also rolls back this test's data.
    if path == "add_stories":
        assert _report_story_ids(report_id) == []


def _worker_replacement(story: Story, new_item: dict, **fields) -> dict:
    """A worker update that replaces all news items of the story, as add_or_update_for_misp prepares it."""
    return {"id": story.id, "news_items": [new_item], "news_items_to_delete": [item.id for item in story.news_items], **fields}


@pytest.mark.usefixtures("app")
def test_worker_replacement_keeps_the_story_and_its_report_link(
    session,
    story_relevance_news_item_payload_factory,
    story_relevance_story_payload_factory,
    story_relevance_report_payload_factory,
):
    story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Replaced story")
    report = _report_with_stories(story_relevance_report_payload_factory, [story])
    new_item = story_relevance_news_item_payload_factory("manual")

    response, status = Story.add_or_update(_worker_replacement(story, new_item))

    assert status == 200, response
    db.session.expire_all()
    assert [item.id for item in story.news_items] == [new_item["id"]]
    assert _report_story_ids(report.id) == [story.id]


@pytest.mark.usefixtures("app")
def test_worker_deletion_without_new_items_updates_the_story(
    session, story_relevance_news_item_payload_factory, story_relevance_story_payload_factory
):
    story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Shrunk story", item_count=2)
    kept_id, deleted_id = [item.id for item in story.news_items]
    story.news_item_order = [kept_id, deleted_id]
    db.session.commit()

    response, status = Story.add_or_update({"id": story.id, "news_items": [], "news_items_to_delete": [deleted_id]})

    assert status == 200, response
    db.session.expire_all()
    assert Story.get(story.id).news_item_order == [kept_id]


@pytest.mark.usefixtures("app")
def test_worker_update_keeps_a_news_item_edited_elsewhere(
    session, story_relevance_news_item_payload_factory, story_relevance_story_payload_factory
):
    item = story_relevance_news_item_payload_factory("manual")
    story = create_story(story_relevance_story_payload_factory([item], title="MISP story"))
    # MISP sends the item with its ID but an edited title, so its recomputed hash no longer matches.
    edited_item = {**item, "title": "Edited in MISP"}

    response, status = Story.add_or_update({"id": story.id, "title": "Updated in MISP", "news_items": [edited_item]})

    assert status == 200, response
    db.session.expire_all()
    assert Story.get(story.id).title == "Updated in MISP"
    assert [news_item.id for news_item in Story.get(story.id).news_items] == [item["id"]]


@pytest.fixture
def committed_report_story(
    app, story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, story_relevance_report_payload_factory
):
    """A committed story with one news item in a report, for paths that roll back the transaction; deleted afterwards."""
    story = _story(story_relevance_news_item_payload_factory, story_relevance_story_payload_factory, "Kept story")
    report = _report_with_stories(story_relevance_report_payload_factory, [story])
    story_id, report_id = story.id, report.id
    yield story_id, report_id, [item.id for item in story.news_items]
    db.session.rollback()
    ReportItem.delete(report_id)
    Story.delete_by_id(story_id, _admin())


def _story_count() -> int:
    return db.session.scalar(db.select(db.func.count()).select_from(Story))


def test_rejected_worker_replacement_changes_nothing(committed_report_story, story_relevance_news_item_payload_factory):
    story_id, report_id, old_item_ids = committed_report_story
    story = Story.get(story_id)
    story_count = _story_count()
    new_item = story_relevance_news_item_payload_factory("manual")

    # A stale revision makes the final story update fail after the replacement items were added.
    response, status = Story.add_or_update(_worker_replacement(story, new_item, revision=story.revision - 1))

    assert status == 409, response
    db.session.expire_all()
    assert [item.id for item in Story.get(story_id).news_items] == old_item_ids
    assert _report_story_ids(report_id) == [story_id]
    assert db.session.get(NewsItem, new_item["id"]) is None
    assert _story_count() == story_count


def test_deleting_all_stories_rejects_a_story_linked_meanwhile(committed_report_story, monkeypatch):
    story_id, report_id, _ = committed_report_story
    # The story was linked after the report links were read, so it is not detached.
    monkeypatch.setattr(ReportStorySyncService, "detach_stories", lambda story_ids: [])

    assert StoryService.delete_all(_admin()) == ({"error": "A story was added to a report meanwhile. Try again."}, 409)

    assert _report_story_ids(report_id) == [story_id]


def test_worker_update_cannot_delete_the_last_news_item(committed_report_story):
    story_id, report_id, old_item_ids = committed_report_story

    response, status = Story.add_or_update({"id": story_id, "news_items": [], "news_items_to_delete": old_item_ids})

    assert status == 409, response
    db.session.expire_all()
    assert [item.id for item in Story.get(story_id).news_items] == old_item_ids
    assert _report_story_ids(report_id) == [story_id]
