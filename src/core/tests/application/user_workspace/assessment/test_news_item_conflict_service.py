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
    assert client.put(f"{endpoint}/resolve", headers=auth_header, json={**resolution, "incoming_story": invalid}).status_code == 409
    assert NewsItem.get(match["news_item_id"]).story_id == owner_id
    assert NewsItemConflict.get(target_id)

    assert Story.update(owner_id, {"title": "Local edit"})[1] == 200
    assert client.put(f"{endpoint}/resolve", headers=auth_header, json={**resolution, "incoming_story": incoming}).status_code == 409
    assert Story.get(owner_id).title == "Local edit"

    # The same incoming document needs fresh approval after a local owner is merged.
    new_owner = create_story(news_items=[build_news_item_payload()])
    assert Story.group_stories([new_owner.id, owner_id])[1] == 200
    assert client.put(f"{endpoint}/resolve", headers=auth_header, json={**resolution, "incoming_story": incoming}).status_code == 409
    (refreshed,) = client.get(endpoint, headers=auth_header).json["items"]
    assert refreshed["version"] != conflict["version"]
    assert refreshed["matches"][0]["existing_story_id"] == new_owner.id
    resolution.update(version=refreshed["version"], existing_story_ids=[new_owner.id])

    # The previously unmatched position is collected after the reviewer opens the form.
    fresh_owner = create_story(news_items=[fresh])
    assert client.put(f"{endpoint}/resolve", headers=auth_header, json={**resolution, "incoming_story": incoming}).status_code == 409
    (refreshed,) = client.get(endpoint, headers=auth_header).json["items"]
    assert {m["existing_story_id"] for m in refreshed["matches"]} == {new_owner.id, fresh_owner.id}
    resolution.update(
        version=refreshed["version"],
        existing_story_ids=[new_owner.id, fresh_owner.id],
        incoming_news_item_ids=[match["news_item_id"], fresh["id"]],
    )
    assert client.put(f"{endpoint}/resolve", headers=auth_header, json={**resolution, "incoming_story": incoming}).status_code == 200
    assert NewsItem.get(match["news_item_id"]) is None
    assert NewsItem.get(duplicate["id"]).story_id == NewsItem.get(fresh["id"]).story_id == target_id
    assert NewsItem.get(news_items[1]["id"]).story_id == target_id
    assert NewsItemConflict.get(target_id) is None


def test_multiple_collected_matches_preserve_the_keep_local_decision(
    client, isolated_commits, api_header, auth_header, auth_header_user_permissions, conflict_store
):
    from core.model.osint_source import OSINTSource
    from core.model.role import Role
    from core.model.role_based_access import ItemType
    from core.service.collection import CollectionService
    from tests.application.support.builders import create_osint_source
    from tests.application.support.rbac import grant_acl

    incoming_item = build_news_item_payload()
    incoming_item.pop("id")
    target = str(uuid.uuid4())
    endpoint = "/api/connectors/conflicts/news-items"
    owners = {}
    for rank in [1, 2]:
        source = create_osint_source(rank)
        result, status = CollectionService.ingest([{**incoming_item, "osint_source_id": source.id}])
        assert status == 200
        owners[result["news_item_ids"][0]] = result["story_ids"][0]

    incoming = {"id": target, "news_items": [incoming_item]}
    staged = client.post("/api/worker/stories", json=incoming, headers=api_header)
    assert staged.status_code == 409 and staged.json["error"]["conflicts_number"] == 1
    (form,) = client.get(endpoint, headers=auth_header).json["items"]
    (match,) = form["matches"]
    assert form["local_story_ids"] == [match["existing_story_id"]]
    response = client.put(
        f"{endpoint}/resolve",
        headers=auth_header,
        json={
            "version": form["version"],
            "existing_story_ids": form["local_story_ids"],
            "incoming_news_item_ids": [match["news_item_id"]],
            "incoming_story": incoming,
        },
    )
    assert response.status_code == 409
    assert "matches multiple local articles" in response.json["error"]
    assert all(story_id not in response.json["error"] for story_id in owners.values())
    assert client.get(endpoint, headers=auth_header).json["items"] == [form]

    # The second source neither grants access to the first owner's draft nor needs to be disclosed.
    primary = NewsItem.get(match["news_item_id"])
    other = NewsItem.get(next(article_id for article_id in owners if article_id != primary.id))
    role = Role.filter_by_name("User")
    grant_acl(role, ItemType.OSINT_SOURCE, OSINTSource.get_by_key("manual").id)
    acl = grant_acl(role, ItemType.OSINT_SOURCE, other.osint_source_id, read_only=False)
    assert client.get(endpoint, headers=auth_header_user_permissions).json["items"] == []
    acl.item_id = primary.osint_source_id
    isolated_commits.commit()
    assert client.get(endpoint, headers=auth_header_user_permissions).json["items"] == [form]
    assert (
        client.post(
            f"{endpoint}/resolve",
            headers=auth_header_user_permissions,
            json={"incoming_story_id": target, "version": form["version"], "news_items": []},
        ).status_code
        == 200
    )
    assert {article_id: NewsItem.get(article_id).story_id for article_id in owners} == owners
    assert Story.get(target) is None


def test_keep_local_stories_adds_selected_new_articles(client, isolated_commits, auth_header, api_header, conflict_store):
    duplicate, fresh, titleless = (build_news_item_payload() for _ in range(3))
    titleless.pop("id")
    titleless.pop("title")
    titleless["link"] = fresh["link"]
    local = create_story(news_items=[duplicate])
    unowned = NewsItem.from_dict(build_news_item_payload())
    unowned.story_id = None
    isolated_commits.add(unowned)
    isolated_commits.commit()
    same_content = {**fresh, "id": str(uuid.uuid4()), "title": f"<p>{fresh['title']}</p>"}
    same_id = {**build_news_item_payload(), "id": uuid.UUID(fresh["id"]).hex.upper()}
    incoming = {
        "id": str(uuid.uuid4()),
        "news_items": [duplicate, {**unowned.to_dict(), "id": str(uuid.uuid4())}, titleless, fresh, same_content, same_id],
    }
    assert client.post("/api/worker/stories", headers=api_header, json=incoming).status_code == 409
    (conflict,) = client.get("/api/connectors/conflicts/news-items", headers=auth_header).json["items"]
    assert conflict["unique_news_item_indices"] == [2, 3]
    response = client.post(
        "/api/connectors/conflicts/news-items/resolve",
        headers=auth_header,
        json={
            "incoming_story_id": incoming["id"],
            "version": conflict["version"],
            "news_items": [fresh, titleless],
        },
    )
    assert response.status_code == 200
    assert NewsItem.get(duplicate["id"]).story_id == local.id
    assert unowned.story_id is None
    added = [NewsItem.get(item_id) for item_id in response.json["added_ids"]]
    assert [row.title for row in added] == ["", fresh["title"]]
    assert all(row.story_id != local.id for row in added)
    assert NewsItemConflict.get(incoming["id"]) is None


@pytest.mark.parametrize("worker_replay", [False, True])
def test_automatic_retry_preserves_analyst_edits(client, session, auth_header, api_header, conflict_store, worker_replay):
    from core.model.story_conflict import StoryConflict

    item = build_news_item_payload()
    owner = create_story(news_items=[item])
    first, second = [create_story(news_items=[build_news_item_payload()]) for _ in range(2)]
    for target in (first, second):
        assert (
            client.post(
                "/api/worker/stories", headers=api_header, json={"id": target.id, "title": "Upstream edit", "news_items": [item]}
            ).status_code
            == 409
        )
    assert Story.update(second.id, {"title": "Analyst edit"})[1] == 200
    endpoint = "/api/connectors/conflicts/news-items"
    if worker_replay:
        assert client.delete(f"/api/assess/stories/{owner.id}", headers=auth_header).status_code == 200
        replay = {"id": second.id, "title": "Upstream edit", "news_items": [item]}
        for _ in range(2):
            assert client.post("/api/worker/stories", headers=api_header, json=replay).status_code == 409
        assert second.title == "Analyst edit"
        assert StoryConflict.get(second.id).incoming_story == replay
        return
    forms = client.get(endpoint, headers=auth_header).json["items"]
    form = next(form for form in forms if form["incoming_story_id"] == first.id)
    assert (
        client.post(
            f"{endpoint}/resolve", headers=auth_header, json={"incoming_story_id": first.id, "version": form["version"], "news_items": []}
        ).status_code
        == 200
    )
    session.expire_all()
    assert second.title == "Analyst edit"
    assert NewsItemConflict.get(second.id) is None
    assert StoryConflict.get(second.id).incoming_story["title"] == "Upstream edit"


def test_analyst_handoff_waits_for_an_explicit_article_decision(client, isolated_commits, api_header, auth_header, conflict_store):
    from core.service.news_item_conflict import NewsItemConflictService

    external = build_news_item_payload()
    owner = create_story(news_items=[external])
    target = create_story(news_items=[build_news_item_payload()])
    target.last_change = "internal"
    isolated_commits.commit()
    incoming = {"id": target.id, "news_items": [external]}
    assert client.post("/api/worker/misp/stories", json=[incoming], headers=api_header).status_code == 409
    editor = f"/api/connectors/conflicts/stories/{target.id}"
    version = client.get(editor, headers=auth_header).json["version"]
    draft = {**incoming, "title": "Analyst decision"}
    response = client.put(f"{editor}/resolve", headers=auth_header, json={"version": version, "resolution": draft})
    assert response.status_code == 409 and response.json["details"]["errors"][0]["error"]["conflicts_number"] == 1

    assert client.delete(f"/api/assess/stories/{owner.id}", headers=auth_header).status_code == 200
    NewsItemConflictService.reevaluate_conflicts([target.id])
    assert NewsItem.get(external["id"]) is None
    endpoint = "/api/connectors/conflicts/news-items"
    (form,) = client.get(endpoint, headers=auth_header).json["items"]
    assert form["incoming_story"]["title"] == draft["title"] and form["matches"] == []
    response = client.put(
        f"{endpoint}/resolve", headers=auth_header, json={"incoming_story": form["incoming_story"], "version": form["version"]}
    )
    assert response.status_code == 200
    assert target.title == draft["title"]
    assert NewsItem.get(external["id"]).story_id == target.id


def test_deleted_worker_destination_waits_for_an_explicit_decision(client, isolated_commits, api_header, auth_header, conflict_store):
    from core.service.news_item_conflict import NewsItemConflictService

    item = build_news_item_payload()
    owner_id = create_story(news_items=[item]).id
    target_id = create_story(news_items=[build_news_item_payload()]).id
    incoming = {"id": target_id, "title": "Upstream edit", "news_items": [item]}
    assert client.post("/api/worker/stories", headers=api_header, json=incoming).status_code == 409
    endpoint = "/api/connectors/conflicts/news-items"
    (before,) = client.get(endpoint, headers=auth_header).json["items"]

    assert client.delete(f"/api/assess/stories/{target_id}", headers=auth_header).status_code == 200
    replacement = create_story(id=target_id, title="Replacement", news_items=[build_news_item_payload()])
    decision = {
        "incoming_story": incoming,
        "version": before["version"],
        "existing_story_ids": [owner_id],
        "incoming_news_item_ids": [item["id"]],
    }
    assert client.put(f"{endpoint}/resolve", headers=auth_header, json=decision).status_code == 409
    assert replacement.title == "Replacement" and NewsItem.get(item["id"]).story_id == owner_id
    assert client.delete(f"/api/assess/stories/{target_id}", headers=auth_header).status_code == 200
    NewsItemConflictService.reevaluate_conflicts([target_id])
    (deleted,) = client.get(endpoint, headers=auth_header).json["items"]
    assert deleted["destination_deleted"] and deleted["version"] != before["version"]
    assert deleted["incoming_story"] == incoming
    assert Story.get(target_id) is None

    assert client.delete(f"/api/assess/stories/{owner_id}", headers=auth_header).status_code == 200
    replay = client.post("/api/worker/stories", headers=api_header, json=incoming)
    assert replay.status_code == 409
    assert Story.get(target_id) is None
    (retained,) = client.get(endpoint, headers=auth_header).json["items"]
    assert retained["incoming_story"] == incoming and not retained["matches"]
    assert client.get("/api/dashboard", headers=auth_header).json["items"][0]["news_item_conflict_count"] == 1
    reused = create_story(id=target_id, title="Local replacement", news_items=[build_news_item_payload()])
    NewsItemConflictService.reevaluate_conflicts([target_id])
    assert reused.title == "Local replacement" and NewsItem.get(item["id"]) is None
    (current,) = client.get(endpoint, headers=auth_header).json["items"]
    assert not current["destination_deleted"]
    response = client.put(f"{endpoint}/resolve", headers=auth_header, json={"incoming_story": incoming, "version": current["version"]})
    assert response.status_code == 200
    assert reused.title == incoming["title"] and NewsItem.get(item["id"]).story_id == target_id


def test_discard_deleted_destination_checks_incoming_and_unowned_sources(
    client, isolated_commits, api_header, auth_header, auth_header_user_permissions, conflict_store
):
    from core.model.osint_source import OSINTSource
    from core.model.role import Role
    from core.model.role_based_access import ItemType
    from tests.application.support.builders import create_osint_source
    from tests.application.support.rbac import grant_acl

    item = build_news_item_payload()
    owner_id = create_story(news_items=[item]).id
    target_id = create_story(news_items=[build_news_item_payload()]).id
    unowned_source = create_osint_source(1)
    incoming_item = build_news_item_payload()
    unowned = NewsItem.from_dict({**incoming_item, "osint_source_id": unowned_source.id})
    unowned.story_id = None
    isolated_commits.add(unowned)
    isolated_commits.commit()
    incoming = {"id": target_id, "news_items": [item, incoming_item]}
    assert client.post("/api/worker/stories", headers=api_header, json=incoming).status_code == 409
    for story_id in (target_id, owner_id):
        assert client.delete(f"/api/assess/stories/{story_id}", headers=auth_header).status_code == 200

    role = Role.filter_by_name("User")
    role.permissions = [permission for permission in role.permissions if permission.code != "ASSESS_CREATE"]
    incoming_acl = grant_acl(role, ItemType.OSINT_SOURCE, OSINTSource.get_by_key("manual").id)
    unowned_acl = grant_acl(role, ItemType.OSINT_SOURCE, unowned_source.id, read_only=False)
    endpoint = "/api/connectors/conflicts/news-items"
    (form,) = client.get(endpoint, headers=auth_header_user_permissions).json["items"]
    assert form["destination_deleted"] and form["local_story_ids"] == []
    discard = {"incoming_story_id": target_id, "version": form["version"], "news_items": []}
    assert client.post(f"{endpoint}/resolve", headers=auth_header_user_permissions, json=discard).status_code == 403
    incoming_acl.read_only, unowned_acl.read_only = False, True
    isolated_commits.commit()
    assert client.post(f"{endpoint}/resolve", headers=auth_header_user_permissions, json=discard).status_code == 403

    unowned_acl.read_only = False
    isolated_commits.commit()
    response = client.post(f"{endpoint}/resolve", headers=auth_header_user_permissions, json=discard)
    assert response.status_code == 200 and response.json == {"message": "Incoming story discarded", "added_ids": []}
    assert Story.get(target_id) is None and NewsItemConflict.get(target_id) is None
    assert NewsItem.get(unowned.id).story_id is None


def test_story_draft_survives_disabled_article_retention(client, isolated_commits, api_header, auth_header):
    from core.model.settings import Settings

    target = create_story(news_items=[build_news_item_payload()])
    external = build_news_item_payload()
    create_story(news_items=[external])
    target.last_change = "internal"
    isolated_commits.commit()
    assert Settings.update({"settings": {"default_news_item_conflict_retention": 0}})[1] == 200
    incoming = {"id": target.id, "news_items": [external]}
    assert client.post("/api/worker/misp/stories", json=[incoming], headers=api_header).status_code == 409
    endpoint = f"/api/connectors/conflicts/stories/{target.id}"
    version = client.get(endpoint, headers=auth_header).json["version"]
    response = client.put(f"{endpoint}/resolve", headers=auth_header, json={"version": version, "resolution": incoming})
    assert response.status_code == 409
    assert "retention" in response.json["details"]["errors"][0]["error"]
    assert client.get(endpoint, headers=auth_header).json["version"] == version
    assert NewsItemConflict.get(target.id) is None


def test_replacement_adopts_an_existing_article_with_its_reviewed_fields(client, isolated_commits, auth_header, api_header, conflict_store):
    matched = build_news_item_payload()
    owner = create_story(news_items=[matched])
    article = build_news_item_payload()
    unowned = NewsItem.from_dict(
        {
            **article,
            "language": "de",
            "review": "Local review",
            "tags": [{"name": "indicator", "tag_type": "local"}],
            "attributes": [{"key": "note", "value": "Before review"}],
        }
    )
    unowned.story_id = None
    isolated_commits.add(unowned)
    isolated_commits.commit()

    edited = {
        **article,
        "id": str(uuid.uuid4()),
        "review": "Accepted review",
        "language": None,
        "tags": [{"name": "indicator", "tag_type": "incoming"}],
        "attributes": [{"key": "note", "value": "Accepted note"}],
    }
    incoming = {"id": str(uuid.uuid4()), "title": "Incoming group", "news_items": [matched, edited]}
    assert client.post("/api/worker/stories", headers=api_header, json=incoming).status_code == 409
    endpoint = "/api/connectors/conflicts/news-items"
    (form,) = client.get(endpoint, headers=auth_header).json["items"]
    decision = {"incoming_story": incoming, "existing_story_ids": [owner.id], "incoming_news_item_ids": [matched["id"]]}
    assert unowned.set_tags([{"name": "indicator", "tag_type": "changed"}])[1] == 200
    assert client.put(f"{endpoint}/resolve", headers=auth_header, json={**decision, "version": form["version"]}).status_code == 409
    assert unowned.tags[0].tag_type == "changed"

    (form,) = client.get(endpoint, headers=auth_header).json["items"]
    assert NewsItem.update_attributes(unowned.id, [{"key": "note", "value": "Changed note"}], actor=unowned.last_change)[1] == 200
    assert client.put(f"{endpoint}/resolve", headers=auth_header, json={**decision, "version": form["version"]}).status_code == 409
    assert unowned.find_attribute_by_key("note").value == "Changed note"

    (form,) = client.get(endpoint, headers=auth_header).json["items"]
    response = client.put(f"{endpoint}/resolve", headers=auth_header, json={**decision, "version": form["version"]})

    assert response.status_code == 200
    isolated_commits.expire_all()
    assert unowned.story_id == incoming["id"]
    assert unowned.review == "Accepted review"
    assert unowned.language == ""
    assert unowned.tags[0].tag_type == "incoming"
    assert unowned.find_attribute_by_key("note").value == "Accepted note"


def test_report_membership_survives_rejected_replacement(
    client, isolated_commits, auth_header, api_header, admin_user, story_relevance_report_payload_factory, conflict_store
):
    from core.model.report_item import ReportItem
    from tests.application.support.builders import create_report

    item = build_news_item_payload()
    owner = create_story(news_items=[item])
    report = create_report(story_relevance_report_payload_factory())
    assert ReportItem.add_stories(report.id, [owner.id], admin_user)[1] == 200
    incoming = {"id": str(uuid.uuid4()), "news_items": [item]}
    assert client.post("/api/worker/stories", headers=api_header, json=incoming).status_code == 409
    endpoint = "/api/connectors/conflicts/news-items"
    (form,) = client.get(endpoint, headers=auth_header).json["items"]
    response = client.put(
        f"{endpoint}/resolve",
        headers=auth_header,
        json={
            "version": form["version"],
            "incoming_story": incoming,
            "existing_story_ids": [owner.id],
            "incoming_news_item_ids": [item["id"]],
        },
    )
    assert response.status_code == 400
    isolated_commits.expire_all()
    assert NewsItem.get(item["id"]).story_id == owner.id
    assert [story.id for story in report.stories] == [owner.id]
    assert NewsItemConflict.get(incoming["id"])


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
        "/api/connectors/conflicts/news-items/resolve",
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


def test_stale_review_cannot_delete_a_newer_draft(app, db):
    from sqlalchemy.orm.exc import StaleDataError

    from core.model.story_conflict import StoryConflict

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
