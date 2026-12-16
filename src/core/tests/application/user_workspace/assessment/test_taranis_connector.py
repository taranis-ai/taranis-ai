import hashlib
import json
from datetime import datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
from redis.exceptions import RedisError
from sqlalchemy import select

from core.managers import queue_manager
from core.model.bot import Bot
from core.model.ioc import IOC
from core.model.news_item import NewsItem
from core.model.news_item_attribute import NewsItemAttribute
from core.model.news_item_tag import NewsItemTag
from core.model.osint_source import OSINTSource, OSINTSourceGroup
from core.model.story import Story
from core.model.taranis_connector import PULL_TASK, MirroredObject, TaranisConnector, TaranisSubscriber
from core.model.user import User


pytestmark = pytest.mark.usefixtures("isolated_commits")

ROOT = "/api/taranis-connector"
FEED = ROOT + "/v1/feed"
WORKER = ROOT + "/worker"
CONNECTORS = "/api/config/connectors"
SOURCES = "/api/config/osint-sources"
GROUPS = "/api/config/osint-source-groups"
SUBSCRIPTION = {"MODE": "subscriber", "PROVIDER_URL": "http://provider.test", "TOKEN": "test-credential"}


def _create(client, headers, parameters):
    data = {"name": "News exchange", "description": "", "type": "taranis_connector", "parameters": parameters}
    return client.post(CONNECTORS, json=data, headers=headers)


@pytest.fixture
def provider(client, session, auth_header):
    source = OSINTSource("Provider RSS", "", "RSS_COLLECTOR", parameters={"FEED_URL": "https://example.test/secret"}, enabled=False)
    group = OSINTSourceGroup("Shared group")
    group.osint_sources = [source]
    session.add(group)
    session.commit()
    assert _create(client, auth_header, {"MODE": "provider", "SOURCE_GROUP_ID": group.id}).status_code == 201
    token = client.post(ROOT + "/subscribers", json={"name": "Reader"}, headers=auth_header).json["token"]
    return source, group, {"Authorization": f"Bearer {token}"}


def _pull(client, headers, days=None, position=None):
    records = []
    while True:
        query = {"position": json.dumps(position)} if position else {"days": days}
        response = client.get(FEED, headers=headers, query_string={**query, "limit": 1})
        assert response.status_code == 200
        assert b"example.test/secret" not in response.data
        page = response.json
        records.extend(page["records"])
        if page["caught_up"]:
            return records, page["position"]
        assert page["position"] != position
        position = page["position"]


def test_feed_credentials_are_private_and_independently_revocable(client, session, provider, auth_header, api_header):
    _, _, reader = provider
    token = client.post(ROOT + "/subscribers", json={"name": "Second"}, headers=auth_header).json["token"]
    settings = client.get(ROOT + "/settings", headers=auth_header)
    assert token.encode() not in settings.data
    digest = session.scalar(select(TaranisSubscriber.token_digest).where(TaranisSubscriber.name == "Second"))
    assert digest == hashlib.sha256(token.encode()).hexdigest()
    assert client.get(FEED, headers=api_header).status_code == 401
    assert client.post(FEED, headers=auth_header, json={}).status_code == 405
    assert client.get(FEED, headers=reader, query_string={"limit": 0}).status_code == 400
    key = next(row["id"] for row in settings.json["subscribers"] if row["name"] == "Second")
    assert client.delete(f"{ROOT}/subscribers/{key}", headers=auth_header).status_code == 200
    assert client.get(FEED, headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert client.get(FEED, headers=reader).status_code == 200


def test_history_starts_at_first_request_and_includes_whole_stories(client, session, provider, auth_header):
    source, _, reader = provider
    old = Story.utcnow() - timedelta(days=100)
    first = NewsItem("Old", osint_source_id=source.id, source=source.parameters["FEED_URL"], published=old, collected=old)
    first.tags = [NewsItemTag("Untyped", ""), NewsItemTag("x" * 256)]
    recent = NewsItem("New", osint_source_id=source.id, published=old, collected=old)
    recent.tags = [NewsItemTag("Weekly brief", "report_auto")]
    story = Story("Advisory", news_items=[first, recent], attributes=[{"key": "report_123", "value": "Weekly brief"}])
    story.news_item_order = [recent.id, first.id]
    session.add(story)
    session.commit()

    start = client.get(FEED, headers=reader, query_string={"days": 0}).json
    assert start["position"]["cutoff"] and not start["records"]
    recent.collected = Story.utcnow()
    session.commit()
    records, _ = _pull(client, reader, position=start["position"])
    (snapshot,) = [r for r in records if r["kind"] == "story"]
    assert snapshot["id"] == story.id
    assert {"read", "important", "vote", "likes", "dislikes"}.isdisjoint(snapshot)
    assert ("report_123", "Weekly brief") in {(attr["key"], attr["value"]) for attr in snapshot["attributes"]}
    articles = snapshot["articles"]
    assert [a["id"] for a in articles] == [recent.id, first.id]
    assert datetime.fromisoformat(articles[0]["published"]) == old
    assert {(t["name"], t["tag_type"]) for a in articles for t in a["tags"]} == {("Untyped", "misc"), ("Weekly brief", "report_auto")}
    assert client.delete(f"/api/assess/stories/{story.id}", headers=auth_header).status_code == 200
    assert not any(r["kind"] == "story" for r in _pull(client, reader)[0])


def test_delayed_enrichment_respects_collection_time_and_releases_after_five_minutes(client, session, provider):
    source, _, reader = provider
    actor = Story.last_change_for_source(source)
    old = NewsItem("Old", osint_source_id=source.id, collected=Story.utcnow() - timedelta(days=100), last_change=actor)
    story = Story("Earlier", news_items=[old])
    session.add(story)
    session.commit()
    initial, full = _pull(client, reader)
    assert not any(r["kind"] == "story" for r in initial)
    _, future = _pull(client, reader, days=0)

    bots, _ = Bot.get_collector_run_graph()
    story.attributes.extend(NewsItemAttribute(bot.type.name, "completed") for bot in bots)
    session.commit()
    delayed, cursor = _pull(client, reader, position=future)
    assert not delayed
    published, _ = _pull(client, reader, position=full)
    assert [row["id"] for row in published] == [story.id]

    story.clear_bot_execution_attributes()
    added = NewsItem("New", osint_source_id=source.id, last_change=actor)
    story.news_items.append(added)
    session.commit()
    updated = added.updated
    assert NewsItem.update_attributes(added.id, [{"key": "sentiment_category", "value": "positive"}], actor="bot")[1] == 200
    assert added.updated == updated
    # A recent article brings the old story into the window even while the new article waits.
    history, _ = _pull(client, reader, days=7)
    assert [a["id"] for row in history if row["kind"] == "story" for a in row["articles"]] == [old.id]
    added.updated = Story.utcnow() - timedelta(minutes=5)
    session.commit()
    records, _ = _pull(client, reader, position=cursor)
    (snapshot,) = records
    assert snapshot["id"] != story.id
    assert [a["id"] for a in snapshot["articles"]] == [added.id]


def test_feed_rechecks_every_article_before_sharing_a_snapshot(client, session, provider, auth_header):
    source, group, reader = provider
    private = OSINTSource("Private", "", "MISP_COLLECTOR", enabled=False)
    session.add(private)
    session.flush()
    invalid = Story("Invalid", news_items=[NewsItem("Legacy", osint_source_id=source.id)])
    invalid.created = None
    orphan = Story("Private", news_items=[NewsItem("Orphan")])
    orphan.news_items[0].osint_source = None
    mixed = Story("Private", news_items=[NewsItem("Shared", osint_source_id=source.id), NewsItem("Hidden", osint_source_id=private.id)])
    safe = Story(
        "Public", news_items=[NewsItem("Public", osint_source_id=source.id)], attributes=[{"key": "misp_event_uuid", "value": "Private"}]
    )
    session.add_all([invalid, orphan, mixed, safe])
    session.commit()
    records, _ = _pull(client, reader)
    assert [r["id"] for r in records if r["kind"] == "story"] == [safe.id]
    assert "Private" not in json.dumps(records)

    with session.no_autoflush:
        ticket = NewsItem("Private", osint_source_id=private.id)
        safe.news_items.append(ticket)
    session.commit()
    withheld, cursor = _pull(client, reader)
    assert private.id not in json.dumps(withheld)
    assert not any(r["kind"] == "story" for r in withheld)
    assert Story.create_from_item(ticket)
    # Regrouping alone does not requeue an earlier snapshot. A scope change replays it.
    assert not _pull(client, reader, position=cursor)[0]
    changed = client.put(f"{GROUPS}/{group.id}", json={"osint_sources": [source.id, private.id]}, headers=auth_header)
    assert "MISP" in changed.json["warning"]
    replay, _ = _pull(client, reader, position=cursor)
    assert {r["id"] for r in replay if r["kind"] == "story"} == {safe.id, ticket.story_id, mixed.id}
    assert {r["id"] for r in replay if r["kind"] == "source"} == {source.id, private.id}


def test_connector_rejects_unsafe_destinations(client, auth_header, monkeypatch):
    assert _create(client, auth_header, {"MODE": "provider"}).status_code == 400
    assert _create(client, auth_header, {"MODE": "provider", "SOURCE_GROUP_ID": OSINTSourceGroup.get_default().id}).status_code == 400
    assert _create(client, auth_header, {**SUBSCRIPTION, "PROVIDER_URL": "ftp://provider.test"}).status_code == 400
    monkeypatch.setattr(User, "get_permissions", lambda self: ["ADMIN_OPERATIONS", "CONFIG_CONNECTOR_CREATE"])
    denied = _create(client, auth_header, SUBSCRIPTION)
    assert denied.status_code == 403 and "provider destination" in denied.json["error"]
    assert TaranisConnector.current() is None


@pytest.fixture
def subscriber(client, auth_header, redis_client):
    saved = _create(client, auth_header, SUBSCRIPTION)
    assert saved.status_code == 201 and SUBSCRIPTION["TOKEN"].encode() not in saved.data
    return f"{CONNECTORS}/{saved.json['id']}"


def test_only_workers_receive_the_subscriber_secret(client, subscriber, auth_header, api_header, monkeypatch):
    assert SUBSCRIPTION["TOKEN"].encode() not in client.get(subscriber, headers=auth_header).data
    assert client.get(WORKER, headers=auth_header).status_code == 401
    config = client.get(WORKER, headers=api_header)
    assert config.cache_control.no_store and config.json["token"] == SUBSCRIPTION["TOKEN"]
    assert config.json["url"] == SUBSCRIPTION["PROVIDER_URL"]
    assert _create(client, auth_header, SUBSCRIPTION).status_code == 409
    listed = client.get("/api/assess/connectors", headers=auth_header).json["items"]
    assert subscriber not in {f"{CONNECTORS}/{row['id']}" for row in listed}
    monkeypatch.setattr(User, "get_permissions", lambda self: ["ADMIN_OPERATIONS"])
    changed = {"GENERATION": config.json["generation"], "PROVIDER_URL": "https://other.test", "TOKEN": "new"}
    assert client.patch(subscriber, json={"parameters": changed}, headers=auth_header).status_code == 403


def test_manual_pull_repairs_schedule_and_belongs_to_requester(client, auth_header, redis_client, monkeypatch):
    queue = queue_manager.queue_manager
    with monkeypatch.context() as outage:
        outage.setattr(queue, "sync_pull_schedule", lambda: False)
        saved = _create(client, auth_header, SUBSCRIPTION)
    assert saved.status_code == 201 and "Sync now" in saved.json["schedule_warning"]
    endpoint = f"{CONNECTORS}/{saved.json['id']}"
    assert client.post(endpoint + "/pull", headers=auth_header).status_code == 202
    jobs = queue.get_queue("connectors").get_jobs()
    tasks = client.get("/api/tasks/user", headers=auth_header).json["items"]
    assert len(jobs) == 2
    assert {task["job_id"] for task in tasks if task.get("task") == PULL_TASK} == {job.id for job in jobs}
    assert "user_id" not in TaranisConnector.current().get_cron_spec().meta
    due = redis_client.zscore(queue_manager.CRON_NEXT_KEY, PULL_TASK)
    assert due and redis_client.hexists(queue_manager.CRON_DEFS_KEY, PULL_TASK)
    assert client.post(endpoint + "/pull", headers=auth_header).status_code == 202
    assert redis_client.zscore(queue_manager.CRON_NEXT_KEY, PULL_TASK) == due


def test_schedule_changes_only_with_a_current_revision_and_new_interval(client, auth_header, subscriber, redis_client):
    due = redis_client.zscore(queue_manager.CRON_NEXT_KEY, PULL_TASK)
    edit = {"name": "Renamed", "parameters": {"GENERATION": TaranisConnector.current().generation}}
    saved = client.patch(subscriber, json=edit, headers=auth_header)
    assert saved.status_code == 200 and redis_client.zscore(queue_manager.CRON_NEXT_KEY, PULL_TASK) == due
    assert client.patch(subscriber, json=edit, headers=auth_header).status_code == 409
    interval = {"GENERATION": saved.json["generation"], "INTERVAL_MINUTES": 30}
    assert client.patch(subscriber, json={"parameters": interval}, headers=auth_header).status_code == 200
    assert redis_client.zscore(queue_manager.CRON_NEXT_KEY, PULL_TASK) > due

    state = TaranisConnector.current()
    state.last_run = state.utcnow()
    queue = queue_manager.queue_manager
    assert queue.get_scheduled_job(PULL_TASK)[0]["status_badge"]["label"] == "On schedule"
    redis_client.zadd(queue_manager.CRON_NEXT_KEY, {PULL_TASK: 0})
    assert queue.get_scheduled_job(PULL_TASK)[0]["status_badge"]["label"] == "Pending"


def test_newer_activation_wins_during_schedule_removal(client, subscriber, auth_header, redis_client, monkeypatch):
    queue = queue_manager.queue_manager
    delete = queue._delete_cron_job

    def reactivate(pipe, job_id):
        delete(pipe, job_id)
        settings = {**SUBSCRIPTION, "GENERATION": TaranisConnector.current().generation}
        assert client.put(subscriber, json={"parameters": settings}, headers=auth_header).status_code == 200

    monkeypatch.setattr(queue, "_delete_cron_job", reactivate)
    off = {"MODE": "off", "GENERATION": TaranisConnector.current().generation}
    saved = client.put(subscriber, json={"parameters": off}, headers=auth_header)
    assert saved.status_code == 200 and "schedule_warning" not in saved.json
    assert TaranisConnector.current().mode == "subscriber"
    assert redis_client.hexists(queue_manager.CRON_DEFS_KEY, PULL_TASK)


def test_disable_survives_queue_outage_and_can_be_retried(client, subscriber, auth_header, redis_client, monkeypatch):
    assert client.delete(subscriber, headers=auth_header).status_code == 409
    off = {"MODE": "off", "GENERATION": TaranisConnector.current().generation}
    with monkeypatch.context() as outage:
        outage.setattr(redis_client, "transaction", Mock(side_effect=RedisError))
        saved = client.put(subscriber, json={"parameters": off}, headers=auth_header)
    assert saved.status_code == 200 and saved.json["schedule_warning"]
    assert redis_client.hexists(queue_manager.CRON_DEFS_KEY, PULL_TASK)
    off["GENERATION"] = saved.json["generation"]
    assert client.put(subscriber, json={"parameters": off}, headers=auth_header).status_code == 200
    assert not redis_client.hexists(queue_manager.CRON_DEFS_KEY, PULL_TASK)
    assert client.delete(subscriber, headers=auth_header).status_code == 200
    assert client.get(subscriber, headers=auth_header).status_code == 404


@pytest.fixture
def receive(client, subscriber, api_header):
    generation = TaranisConnector.current().generation

    def post(page, previous=None):
        return client.post(WORKER, headers=api_header, json={"page": page, "generation": generation, "previous": previous})

    return post


def test_invalid_worker_updates_leave_progress_untouched(client, api_header, receive, subscriber_page, monkeypatch):
    generation = TaranisConnector.current().generation
    update = {"generation": generation, "previous": None}
    assert client.post(WORKER, headers=api_header, json={**update, "page": subscriber_page, "failed": True}).status_code == 400
    assert client.post(WORKER, headers=api_header, json={**update, "failed": "unknown"}).status_code == 400
    assert client.post(WORKER, headers=api_header, json={"generation": generation, "page": subscriber_page}).status_code == 400
    subscriber_page["records"][-1]["articles"][0]["tags"].append({"name": "x" * 256, "tag_type": "misc"})
    assert receive(subscriber_page).status_code == 400
    monkeypatch.setitem(client.application.config, "MAX_CONTENT_LENGTH", 512)
    assert receive(subscriber_page).status_code == 413
    state = TaranisConnector.current()
    assert state.position is None and state.last_run is None


def test_first_pull_fixes_the_provider_url(client, auth_header, subscriber, receive, subscriber_page):
    assert receive(subscriber_page).status_code == 200
    replacement = {"GENERATION": TaranisConnector.current().generation, "PROVIDER_URL": "https://replacement.test", "TOKEN": "new"}
    assert client.patch(subscriber, json={"parameters": replacement}, headers=auth_header).status_code == 409


def test_import_rolls_back_the_whole_page_then_rejects_stale_retries(receive, subscriber_page, session, monkeypatch):
    source, group, story = subscriber_page["records"]
    articles = story["articles"]
    articles.append({**articles[0], "id": str(uuid4())})  # Same unique hash inside one story.
    assert receive(subscriber_page).status_code == 409
    state = TaranisConnector.current()
    assert state.position is None and state.error and not Story.get(story["id"])
    assert session.get(MirroredObject, ("source", source["id"])) is None
    assert session.get(MirroredObject, ("group", group["id"])) is None

    articles.pop()
    monkeypatch.setattr("core.service.cache_invalidation.cache_invalidation_service.invalidate_all", Mock(side_effect=RedisError))
    position = subscriber_page["position"]
    raw = {k: v for k, v in position.items() if k != "scope"}
    assert receive({**subscriber_page, "position": raw}).json["position"] == position
    assert state.last_run == state.last_success and state.last_success is not None
    stale = receive(subscriber_page)
    assert stale.status_code == 409 and stale.json["code"] == "subscription_changed"
    assert state.error is None and Story.get(story["id"]).revision == 1


def test_import_preserves_metadata_and_drops_invalid_values(receive, subscriber_page):
    source, _, snapshot = subscriber_page["records"]
    article = snapshot["articles"][0]
    snapshot["attributes"].append({"key": "report_123", "value": "Weekly brief"})
    article["tags"].append({"name": "Weekly brief", "tag_type": "report_auto"})
    article["link"] = "file:///untrusted"
    snapshot["enrichments"][0]["confidence"] = 0.9
    snapshot["enrichments"].append({"ioc_type": "cve", "value": "CVE-456", "status": "x" * 65})
    assert receive(subscriber_page).status_code == 200
    story = Story.get(snapshot["id"])
    (item,) = story.news_items
    assert story.relevance == source["rank"] + snapshot["relevance_override"]
    assert [a.value for a in story.attributes + item.attributes if a.key == "TLP"] == ["clear"]
    assert story.find_attribute_by_key("report_123").value == "Weekly brief"
    assert item.find_tag_by_name("Weekly brief").tag_type == "report_auto"
    assert item.content == article["content"] and not item.link
    assert item.updated == IOC.get_by_value("CVE-123").updated_at == datetime.fromisoformat(article["updated"])
    assert IOC.get_by_value("CVE-456") is None


def test_mirrored_catalog_keeps_local_ids_names_and_keys_separate(session, receive, subscriber_page):
    source, group, snapshot = subscriber_page["records"]
    local = OSINTSource(source["name"], "", "RSS_COLLECTOR", id=source["id"], enabled=False)
    local.key = source["key"] = "newsroom"
    occupied = f"{local.name} ({local.id})"
    session.add_all([local, OSINTSource(occupied, "", "RSS_COLLECTOR", enabled=False)])
    session.commit()
    assert receive(subscriber_page).status_code == 200
    imported = Story.get(snapshot["id"]).news_items[0].osint_source
    assert local.name == source["name"] and local.key == "newsroom" and not local.connector_managed
    assert imported.id != local.id and imported.key is None and imported.name == f"{occupied} 2"
    assert imported.connector_managed and not imported.enabled
    assert {g.id for g in imported.groups} == {group["id"], OSINTSourceGroup.get_default().id}


def test_mirrored_sources_are_read_only(client, auth_header, receive, subscriber_page):
    source, group, _ = subscriber_page["records"]
    recreated = {**source, "id": str(uuid4())}
    subscriber_page["records"].append(recreated)
    assert receive(subscriber_page).status_code == 200
    assert OSINTSource.get(recreated["id"]).name == f"{source['name']} ({recreated['id']})"
    url = f"{SOURCES}/{source['id']}"
    listed = client.get(SOURCES, query_string={"search": source["name"]}, headers=auth_header).json["items"]
    assert listed[0]["connector_managed"] and client.get(url, headers=auth_header).json["connector_managed"]
    assert client.put(url, json={"name": "Local edit"}, headers=auth_header).status_code == 409
    assert client.patch(url, json={"state": "enabled"}, headers=auth_header).status_code == 409
    assert client.post(f"{url}/collect", headers=auth_header).status_code == 409
    assert client.get(f"{url}/preview", headers=auth_header).status_code == 409
    assert client.delete(f"{url}?force=true", headers=auth_header).status_code == 409
    assert client.delete(f"{GROUPS}/{group['id']}", headers=auth_header).status_code == 409


def test_manual_import_does_not_extend_group_access(client, auth_header, receive, subscriber_page):
    source, group, snapshot = subscriber_page["records"]
    source.update(manual=True, name="Manual", key="manual", groups=[group["id"]])
    assert receive(subscriber_page).status_code == 200
    assert Story.get(snapshot["id"]).news_items[0].source == "manual"
    assert OSINTSource.get_manual() not in OSINTSourceGroup.get(group["id"]).osint_sources
    assert not client.get(f"{SOURCES}/manual", headers=auth_header).json["connector_managed"]


def test_conflicting_or_missing_articles_do_not_block_later_stories(receive, subscriber_page):
    _, _, original = subscriber_page["records"]
    article = original["articles"][0]

    def story_with(**changes):
        item = {**article, "id": str(uuid4()), **changes}
        return {**original, "id": str(uuid4()), "articles": [item]}

    duplicate = story_with(hash=article["hash"])
    missing = story_with(hash="new", osint_source_id=str(uuid4()))
    fresh = story_with(hash="new")
    subscriber_page["records"].extend([duplicate, missing, fresh])
    assert receive(subscriber_page).status_code == 200
    assert Story.get(duplicate["id"]) is None and Story.get(missing["id"]) is None
    assert Story.get(fresh["id"])


def test_imported_story_is_visible_to_analysts_and_bots(session, admin_user, receive, subscriber_page):
    _, group, snapshot = subscriber_page["records"]
    story_id = snapshot["id"]
    assert receive(subscriber_page).status_code == 200
    admin = session.merge(admin_user)
    assert Story.get(story_id).to_detail_dict(admin)["can_edit"]
    assert story_id in [row["id"] for row in Story.get_by_filter({"group": [group["id"]]}, admin)[0]]
    assert [row["id"] for row in Story.get_for_worker({"story_ids": [story_id]})] == [story_id]


def test_replay_preserves_local_edits_and_regrouping(client, session, auth_header, receive, subscriber_page):
    snapshot = subscriber_page["records"][-1]
    story_id = snapshot["id"]
    item_id = snapshot["articles"][0]["id"]
    position = receive(subscriber_page).json["position"]
    update = {"title": "Local edit", "read": True, "important": True, "vote": "like"}
    assert client.patch(f"/api/assess/stories/{story_id}", headers=auth_header, json=update).status_code == 200
    story = Story.get(story_id)
    with session.no_autoflush:
        local = NewsItem(title="Local context")
        story.news_items.append(local)
    session.commit()
    snapshot["summary"] = "Updated enrichment"
    assert receive(subscriber_page, position).status_code == 200
    assert story.title == "Local edit" and story.summary == "Provider summary"
    assert story.important and story.read and story.likes == 1
    assert [row.id for row in story.ordered_news_items] == [item_id, local.id]
    assert Story.ungroup_story(story_id)[1] == 200
    assert receive(subscriber_page, position).status_code == 200
    assert Story.get(story_id) is None and NewsItem.get(item_id).story_id != story_id
