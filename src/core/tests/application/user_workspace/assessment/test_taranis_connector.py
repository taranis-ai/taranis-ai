from datetime import datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
from models.taranis_connector import FeedPage
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from core.managers import queue_manager
from core.model.bot import Bot
from core.model.ioc import IOC
from core.model.news_item import NewsItem
from core.model.news_item_attribute import NewsItemAttribute
from core.model.news_item_tag import NewsItemTag, NewsItemTagCluster
from core.model.osint_source import OSINTSource, OSINTSourceGroup
from core.model.story import Story
from core.model.taranis_connector import PULL_TASK, FeedRecord, MirroredObject, TaranisConnector, TaranisSubscriber
from core.model.user import User
from core.service.taranis_feed import feed_page


ROOT = "/api/taranis-connector"
CONNECTORS = "/api/config/connectors"


def _create(client, headers, parameters):
    return client.post(
        CONNECTORS, json={"name": "News exchange", "description": "", "type": "taranis_connector", "parameters": parameters}, headers=headers
    )


def _pull_history(client, token, days=None, position=None):
    records = []
    while True:
        query = {"position": position.model_dump_json()} if position else {"days": days}
        response = client.get(ROOT + "/v1/feed", headers={"Authorization": f"Bearer {token}"}, query_string={**query, "limit": 1})
        assert response.status_code == 200
        assert b"example.test/secret" not in response.data
        page = FeedPage.model_validate(response.json)
        records.extend(page.records)
        if page.caught_up:
            return records, page.position
        position = page.position


def test_provider_window_publication_and_independent_subscribers(client, session, auth_header, api_header):
    now = Story.utcnow()
    source = OSINTSource("Provider RSS", "Example", "RSS_COLLECTOR", parameters={"FEED_URL": "https://example.test/secret"}, enabled=False)
    group = OSINTSourceGroup("Advisories")
    group.osint_sources = [source]
    session.add_all([source, group])
    session.flush()
    old = now - timedelta(days=100)
    with session.no_autoflush:
        items = [
            NewsItem(
                title=f"Article {n}",
                content="Security advisory",
                source=source.parameters["FEED_URL"],
                osint_source_id=source.id,
                published=old,
                collected=date,
            )
            for n, date in enumerate([old, now, old])
        ]
        tag = NewsItemTag("Untyped")
        items[0].tags.append(tag)
        legacy = NewsItemTag("Legacy")
        items[0].tags.append(legacy)
        items[1].tags.append(NewsItemTag("Weekly brief", "report_auto"))
        items[2].last_change = Story.last_change_for_source(source)
        earlier = Story(title="Outside window", news_items=items[2:])
        story = Story(title="Enriched", news_items=items[:2], summary="Summary", created=old)
        story.attributes.append(NewsItemAttribute("report_123", "Weekly brief"))
        session.add_all([story, earlier])
    session.commit()
    session.execute(NewsItemTag.__table__.update().where(NewsItemTag.id == tag.id).values(tag_type=None))
    session.execute(NewsItemTag.__table__.update().where(NewsItemTag.id == legacy.id).values(name="x" * 256))
    session.commit()
    assert _create(client, auth_header, {"MODE": "provider", "SOURCE_GROUP_ID": group.id}).status_code == 201
    tokens = [client.post(ROOT + "/subscribers", json={"name": name}, headers=auth_header).json["token"] for name in (" One ", "Two")]
    assert client.get(ROOT + "/v1/feed", headers=api_header).status_code == 401
    assert client.post(ROOT + "/v1/feed", headers=auth_header, json={}).status_code == 405

    assert all(row.token_digest not in tokens and len(row.token_digest) == 64 for row in session.scalars(select(TaranisSubscriber)))
    first_page = client.get(ROOT + "/v1/feed", headers={"Authorization": f"Bearer {tokens[0]}"}, query_string={"days": 0, "limit": 1})
    assert first_page.json["position"]["cutoff"] and not first_page.json["records"]
    # Collection after the first request must be visible to the original future-only cursor.
    items[1].collected = Story.utcnow()
    session.commit()
    cursor = FeedPage.model_validate(first_page.json).position
    during_setup, _ = _pull_history(client, tokens[0], position=cursor)
    assert [str(row.id) for row in during_setup if row.kind == "story"] == [story.id]
    records, pos = _pull_history(client, tokens[0], 7)
    assert [str(row.id) for row in records if row.kind == "story"] == [story.id]
    snapshot = next(row for row in records if row.kind == "story")
    assert {"read", "important", "vote", "likes", "dislikes"}.isdisjoint(snapshot.model_dump())
    assert ("report_123", "Weekly brief") in {(attr.key, attr.value) for attr in snapshot.attributes}
    assert [(tag.name, tag.tag_type) for article in snapshot.articles for tag in article.tags] == [
        ("Untyped", "misc"),
        ("Weekly brief", "report_auto"),
    ]
    assert len(snapshot.articles) == 2 and snapshot.articles[0].published == old
    initial, future_only = _pull_history(client, tokens[1], 0)
    assert not any(row.kind == "story" for row in initial)
    # Finishing enrichment after initialization must not turn old history into a new arrival.
    assert session.scalar(select(FeedRecord.seq).where(FeedRecord.object_id == earlier.id)) is None
    bots, _ = Bot.get_collector_run_graph()
    earlier.attributes.extend(NewsItemAttribute(bot.type.name, "completed") for bot in bots)
    session.commit()
    assert not _pull_history(client, tokens[1], position=future_only)[0]
    delayed, resumed = _pull_history(client, tokens[0], position=pos)
    assert not delayed
    assert session.scalar(select(FeedRecord.seq).where(FeedRecord.object_id == earlier.id)) is not None
    # A recent article counts for whole-story history while its own publication waits.
    earlier.clear_bot_execution_attributes()
    added = NewsItem(title="Genuinely new article", osint_source_id=source.id, last_change=Story.last_change_for_source(source))
    earlier.news_items.append(added)
    session.commit()
    # A standalone bot can finish before the collector chain does.
    collected_update = added.updated
    assert NewsItem.update_attributes(added.id, [{"key": "sentiment_category", "value": "positive"}], actor="bot")[1] == 200
    assert added.updated == collected_update
    history, _ = _pull_history(client, tokens[1], 7)
    assert {str(article.id) for row in history if row.kind == "story" for article in row.articles} == {item.id for item in items}
    # Even if the bot job misses a moved article, the feed releases it after the grace period.
    story.summary = "Changed locally"
    assert Story.group_stories([story.id, earlier.id])[1] == 200
    state = TaranisConnector.current()
    assert feed_page(state, resumed, None).records == []
    added.updated = Story.utcnow() - timedelta(minutes=5)
    session.commit()
    page = feed_page(state, resumed, None)
    assert len(page.records) == 1
    assert str(page.records[0].id) != story.id
    assert [str(item.id) for item in page.records[0].articles] == [added.id]
    session.commit()
    history, _ = _pull_history(client, tokens[1], 7)
    assert {str(article.id) for row in history if row.kind == "story" for article in row.articles} == {item.id for item in [*items, added]}
    assert client.delete(f"/api/assess/stories/{story.id}", headers=auth_header).status_code == 200
    assert feed_page(state, page.position, None).records == []
    replay, _ = _pull_history(client, tokens[1])
    assert not any(row.kind == "story" for row in replay)

    settings = client.get(ROOT + "/settings", headers=auth_header)
    assert all(token.encode() not in settings.data for token in tokens)
    key = next(row["id"] for row in settings.json["subscribers"] if row["name"] == "One")
    assert client.delete(f"{ROOT}/subscribers/{key}", headers=auth_header).status_code == 200
    assert client.get(ROOT + "/v1/feed", headers={"Authorization": f"Bearer {tokens[0]}"}).status_code == 401
    assert client.get(ROOT + "/v1/feed", headers={"Authorization": f"Bearer {tokens[1]}"}).status_code == 200
    assert client.get(ROOT + "/v1/feed", headers={"Authorization": f"Bearer {tokens[1]}"}, query_string={"limit": 0}).status_code == 400


def test_provider_shares_only_the_selected_group(client, session, auth_header):
    source = OSINTSource("Provider RSS", "", "RSS_COLLECTOR", enabled=False)
    group = OSINTSourceGroup("Shared group")
    misp = OSINTSource("private MISP source", "", "MISP_COLLECTOR", enabled=False)
    rt = OSINTSource("private RT source", "", "RT_COLLECTOR", enabled=False)
    hidden_group = OSINTSourceGroup("private RT group")
    hidden_group.osint_sources = [rt]
    group.osint_sources = [source]
    session.add_all([source, group, misp, rt, hidden_group])
    session.flush()
    with session.no_autoflush:
        mixed = Story(
            title="private mixed summary",
            news_items=[
                NewsItem(title="MISP article", osint_source_id=misp.id),
                NewsItem(title="ordinary article", osint_source_id=source.id),
            ],
        )
        ticket = Story(title="private ticket", news_items=[NewsItem(title="RT article", osint_source_id=rt.id)])
        orphan = Story(title="private unknown source", news_items=[NewsItem(title="article from a removed source")])
        orphan.news_items[0].osint_source = None
        invalid = Story(title="Missing date", news_items=[NewsItem(title="Legacy article", osint_source_id=source.id)])
        invalid.created = None
        safe = Story(
            title="Public story",
            attributes=[{"key": "misp_event_uuid", "value": "private event id"}],
            news_items=[NewsItem(title="Public article", osint_source_id=source.id)],
        )
        session.add_all([mixed, ticket, orphan, invalid, safe])
    session.commit()
    saved = _create(client, auth_header, {"MODE": "provider", "SOURCE_GROUP_ID": group.id})
    assert saved.status_code == 201
    endpoint = f"{CONNECTORS}/{saved.json['id']}"
    provider_settings = {"MODE": "provider", "GENERATION": saved.json["generation"]}
    assert client.put(endpoint, json={"parameters": provider_settings}, headers=auth_header).status_code == 400
    assert (
        client.put(
            endpoint, json={"parameters": {**provider_settings, "SOURCE_GROUP_ID": OSINTSourceGroup.get_default().id}}, headers=auth_header
        ).status_code
        == 400
    )
    token = client.post(ROOT + "/subscribers", json={"name": "Reader"}, headers=auth_header).json["token"]
    records, position = _pull_history(client, token)
    private_ids = (misp.id, rt.id, hidden_group.id, mixed.id, ticket.id, orphan.id)
    published = "".join(row.model_dump_json() for row in records)
    assert all(value not in published for value in (*private_ids, "private", "misp_event_uuid"))
    assert [str(row.id) for row in records if row.kind == "story"] == [safe.id]
    # Restricting the story also blocks an earlier snapshot that a subscriber has yet to download.
    safe.news_items.append(NewsItem(title="Private ticket", osint_source_id=rt.id))
    session.commit()
    assert feed_page(TaranisConnector.current(), position, None).records == []
    withheld, withheld_position = _pull_history(client, token)
    assert not any(row.kind == "story" for row in withheld)
    _, future_only = _pull_history(client, token, 0)
    private_item = next(item for item in safe.news_items if item.osint_source_id == rt.id)
    assert Story.create_from_item(private_item)
    # Regrouping does not requeue a snapshot once the subscriber has passed it.
    assert not feed_page(TaranisConnector.current(), withheld_position, None).records
    replay, _ = _pull_history(client, token)
    assert [str(row.id) for row in replay if row.kind == "story"] == [safe.id]
    assert not feed_page(TaranisConnector.current(), future_only, None).records
    assert Story.group_stories([safe.id, private_item.story_id])[1] == 200
    changed = client.put(f"/api/config/osint-source-groups/{group.id}", json={"osint_sources": [source.id, misp.id]}, headers=auth_header)
    assert changed.status_code == 201 and "MISP" in changed.json["warning"]
    chosen = client.put(endpoint, json={"parameters": {**provider_settings, "SOURCE_GROUP_ID": group.id}}, headers=auth_header)
    assert "Request Tracker" in chosen.json["warning"]
    records, _ = _pull_history(client, token)
    assert {str(row.id) for row in records if row.kind == "source"} == {source.id, misp.id}
    assert [str(row.id) for row in records if row.kind == "story"] == [mixed.id]
    changed = client.put(f"/api/config/osint-source-groups/{group.id}", json={"osint_sources": [source.id]}, headers=auth_header)
    assert "warning" not in changed.json
    assert not any(row.kind == "story" for row in _pull_history(client, token)[0])


@pytest.mark.usefixtures("isolated_commits")
def test_subscriber_configuration_and_scheduling(client, auth_header, api_header, redis_client, monkeypatch):
    token = str(uuid4())
    settings = {
        "MODE": "subscriber",
        "PROVIDER_URL": "http://provider.test",
        "INTERVAL_MINUTES": 17,
        "LOOKBACK_DAYS": 9,
    }
    assert _create(client, auth_header, {**settings, "PROVIDER_URL": "ftp://provider.test", "TOKEN": token}).status_code == 400
    with monkeypatch.context() as permissions:
        permissions.setattr(User, "get_permissions", lambda self: ["ADMIN_OPERATIONS", "CONFIG_CONNECTOR_CREATE"])
        denied = _create(client, auth_header, {**settings, "TOKEN": token})
        assert denied.status_code == 403 and "provider destination" in denied.json["error"]
        assert TaranisConnector.current() is None
    with monkeypatch.context() as unavailable:
        unavailable.setattr("core.service.cache_invalidation.cache_invalidation_service.invalidate_all", Mock(side_effect=RedisError))
        unavailable.setattr(queue_manager.queue_manager, "sync_pull_schedule", Mock(return_value=False))
        saved = _create(client, auth_header, {**settings, "TOKEN": token})
    assert "Sync now" in saved.json["schedule_warning"]
    assert saved.status_code == 201 and token.encode() not in saved.data
    endpoint = f"{CONNECTORS}/{saved.json['id']}"
    assert client.post(endpoint + "/pull", headers=auth_header).status_code == 202
    pulls = queue_manager.queue_manager.get_queue("connectors").get_jobs()
    owned = client.get("/api/tasks/user", headers=auth_header).json["items"]
    assert len(pulls) == 2
    assert {task["job_id"] for task in owned if task.get("task") == PULL_TASK} == {job.id for job in pulls}
    assert "user_id" not in TaranisConnector.current().get_cron_spec().meta
    detail = client.get(endpoint, headers=auth_header)
    assert detail.json["parameters"]["PROVIDER_URL"] == settings["PROVIDER_URL"] and token.encode() not in detail.data
    assert _create(client, auth_header, {**settings, "TOKEN": token}).status_code == 409
    assert saved.json["id"] not in {row["id"] for row in client.get("/api/assess/connectors", headers=auth_header).json["items"]}
    assert client.delete(endpoint, headers=auth_header).status_code == 409
    settings["GENERATION"] = saved.json["generation"]
    with monkeypatch.context() as permissions:
        permissions.setattr(User, "get_permissions", lambda self: ["ADMIN_OPERATIONS"])
        assert (
            client.put(
                endpoint, json={"parameters": {**settings, "PROVIDER_URL": "https://other.test", "TOKEN": token}}, headers=auth_header
            ).status_code
            == 403
        )
    next_pull = redis_client.zscore(queue_manager.CRON_NEXT_KEY, PULL_TASK)
    saved = client.patch(endpoint, json={"name": "Renamed", "parameters": {"GENERATION": settings["GENERATION"]}}, headers=auth_header)
    assert saved.status_code == 200
    assert redis_client.zscore(queue_manager.CRON_NEXT_KEY, PULL_TASK) == next_pull
    assert client.put(endpoint, json={"parameters": settings}, headers=auth_header).status_code == 409
    settings["GENERATION"] = saved.json["generation"]
    settings["INTERVAL_MINUTES"] = 30
    saved = client.put(endpoint, json={"parameters": settings}, headers=auth_header)
    assert redis_client.zscore(queue_manager.CRON_NEXT_KEY, PULL_TASK) > next_pull
    settings["GENERATION"] = saved.json["generation"]
    redis_client.hdel(queue_manager.CRON_DEFS_KEY, PULL_TASK)
    redis_client.zrem(queue_manager.CRON_NEXT_KEY, PULL_TASK)
    assert client.post(endpoint + "/pull", headers=auth_header).status_code == 202
    assert redis_client.hexists(queue_manager.CRON_DEFS_KEY, PULL_TASK)
    next_pull = redis_client.zscore(queue_manager.CRON_NEXT_KEY, PULL_TASK)
    assert client.post(endpoint + "/pull", headers=auth_header).status_code == 202
    assert redis_client.zscore(queue_manager.CRON_NEXT_KEY, PULL_TASK) == next_pull
    queue = queue_manager.queue_manager
    state = TaranisConnector.current()
    state.last_run = state.utcnow()
    scheduled, status = queue.get_scheduled_jobs({"limit": 100})
    pull = next(job for job in scheduled["items"] if job["id"] == PULL_TASK)
    assert status == 200 and pull["next_run_time"] and pull["status_badge"]["label"] == "On schedule"
    state.last_run -= timedelta(minutes=30)
    redis_client.zadd(queue_manager.CRON_NEXT_KEY, {PULL_TASK: next_pull - 31 * 60})
    assert queue.get_scheduled_job(PULL_TASK)[0]["status_badge"]["label"] == "Pending"
    assert client.get(ROOT + "/worker", headers=auth_header).status_code == 401
    config = client.get(ROOT + "/worker", headers=api_header)
    assert config.json["token"] == token and config.cache_control.no_store
    assert config.json["url"] == settings["PROVIDER_URL"]
    off = {"MODE": "off", "GENERATION": settings["GENERATION"]}
    with monkeypatch.context() as unavailable:
        changed = Mock()
        unavailable.setattr("core.service.task_events.realtime_publisher.scheduler_changed", changed)
        unavailable.setattr(redis_client, "transaction", Mock(side_effect=RedisError))
        saved = client.put(endpoint, json={"parameters": off}, headers=auth_header)
        assert saved.status_code == 200 and saved.json["schedule_warning"]
        changed.assert_called_once()
    assert redis_client.hexists(queue_manager.CRON_DEFS_KEY, PULL_TASK)
    off["GENERATION"] = saved.json["generation"]
    # A newer activation commits between the Off save's SQL read and Redis write.
    delete = queue._delete_cron_job

    def reactivate(pipe, job_id):
        delete(pipe, job_id)
        settings["GENERATION"] = TaranisConnector.current().generation
        assert client.put(endpoint, json={"parameters": settings}, headers=auth_header).status_code == 200

    with monkeypatch.context() as overlap:
        overlap.setattr(queue, "_delete_cron_job", reactivate)
        saved = client.put(endpoint, json={"parameters": off}, headers=auth_header)
    assert saved.status_code == 200 and "schedule_warning" not in saved.json
    assert TaranisConnector.current().mode == "subscriber"
    assert redis_client.hexists(queue_manager.CRON_DEFS_KEY, PULL_TASK)
    off["GENERATION"] = TaranisConnector.current().generation
    assert client.put(endpoint, json={"parameters": off}, headers=auth_header).status_code == 200
    assert not redis_client.hexists(queue_manager.CRON_DEFS_KEY, PULL_TASK)
    assert client.delete(endpoint, headers=auth_header).status_code == 200
    assert client.get(endpoint, headers=auth_header).status_code == 404


@pytest.fixture
def subscriber(client, isolated_commits, auth_header, api_header, redis_client):
    saved = _create(client, auth_header, {"MODE": "subscriber", "PROVIDER_URL": "https://provider.test", "TOKEN": str(uuid4())})
    assert saved.status_code == 201

    def receive(page, previous):
        return client.post(
            ROOT + "/worker", headers=api_header, json={"page": page, "generation": saved.json["generation"], "previous": previous}
        )

    return f"{CONNECTORS}/{saved.json['id']}", receive


def test_subscriber_import_is_atomic_and_idempotent(client, session, auth_header, api_header, subscriber, subscriber_page, monkeypatch):
    endpoint, receive = subscriber
    page = subscriber_page
    pos = page["position"]
    source_record, group_record, snapshot = page["records"]
    story = snapshot["id"]
    article = snapshot["articles"][0]
    now = datetime.fromisoformat(article["updated"])
    snapshot["attributes"].append({"key": "report_123", "value": "Weekly brief"})
    article["tags"].append({"name": "Weekly brief", "tag_type": "report_auto"})
    article["link"] = "file:///untrusted"
    snapshot["enrichments"][0]["confidence"] = 0.9
    snapshot["enrichments"].append({"ioc_type": "cve", "value": "CVE-456", "status": "x" * 65})

    with monkeypatch.context() as limits:
        limits.setitem(client.application.config, "MAX_CONTENT_LENGTH", 512)
        assert receive(page, None).status_code == 413
        assert TaranisConnector.current().position is None

    update = {"generation": TaranisConnector.current().generation, "previous": None}
    assert client.post(ROOT + "/worker", headers=api_header, json={**update, "page": page, "failed": True}).status_code == 400
    assert client.post(ROOT + "/worker", headers=api_header, json={**update, "failed": "unknown"}).status_code == 400
    assert client.post(ROOT + "/worker", headers=api_header, json={"generation": update["generation"], "page": page}).status_code == 400
    article["tags"].append({"name": "x" * 256, "tag_type": "misc"})
    assert receive(page, None).status_code == 400
    assert TaranisConnector.current().position is None and TaranisConnector.current().last_run is None
    article["tags"].pop()
    conflict = OSINTSource("Provider Newsroom", "", "RSS_COLLECTOR", id=source_record["id"], enabled=False)
    conflict.key = source_record["key"] = "newsroom"
    occupied = f"{conflict.name} ({conflict.id})"
    session.add_all([conflict, OSINTSource(occupied, "", "RSS_COLLECTOR", enabled=False)])
    session.commit()
    with monkeypatch.context() as collision:
        collision.setattr(NewsItemTagCluster, "refresh_for_keys", Mock(side_effect=IntegrityError(None, None, Exception())))
        assert receive(page, None).status_code == 409
    assert TaranisConnector.current().position is None and TaranisConnector.current().error and not Story.get(story)
    assert session.get(MirroredObject, ("source", source_record["id"])) is None
    assert session.get(MirroredObject, ("group", group_record["id"])) is None
    assert conflict.name == "Provider Newsroom" and conflict.key == "newsroom" and not conflict.connector_managed
    raw = {key: value for key, value in pos.items() if key != "scope"}
    tlp_count = select(func.count()).select_from(NewsItemAttribute).where(NewsItemAttribute.key == "TLP")
    before_import = session.scalar(tlp_count)
    with monkeypatch.context() as cache:
        cache.setattr("core.service.cache_invalidation.cache_invalidation_service.invalidate_all", Mock(side_effect=RedisError))
        changed = Mock()
        cache.setattr("core.api.taranis_connector.realtime_publisher.assess_changed", changed)
        assert receive({**page, "position": raw}, None).json["position"] == pos
        changed.assert_called_once()
    assert TaranisConnector.current().last_run == TaranisConnector.current().last_success
    stale = receive(page, None)
    assert stale.status_code == 409 and stale.json["code"] == "subscription_changed"
    assert TaranisConnector.current().error is None
    mirrored = Story.get(story)
    assert session.scalar(tlp_count) == before_import + 1
    replacement = {
        "MODE": "subscriber",
        "GENERATION": TaranisConnector.current().generation,
        "PROVIDER_URL": "https://replacement.test",
        "TOKEN": str(uuid4()),
    }
    assert client.put(endpoint, json={"parameters": replacement}, headers=auth_header).status_code == 409
    assert mirrored and mirrored.revision == 1
    assert mirrored.find_attribute_by_key("report_123").value == "Weekly brief"
    assert mirrored.ordered_news_items[0].find_tag_by_name("Weekly brief").tag_type == "report_auto"
    assert mirrored.ordered_news_items[0].content == article["content"]
    assert mirrored.ordered_news_items[0].updated == now
    assert not mirrored.ordered_news_items[0].link
    assert IOC.get_by_value("CVE-123").updated_at == now
    assert IOC.get_by_value("CVE-456") is None
    imported = mirrored.news_items[0].osint_source
    assert imported.id != conflict.id and imported.key is None and imported.name == f"{occupied} 2"
    assert {g.id for g in imported.groups} == {group_record["id"], OSINTSourceGroup.get_default().id}
    assert imported.connector_managed and not imported.enabled


def test_subscriber_preserves_local_changes_and_source_identity(client, session, auth_header, admin_user, subscriber, subscriber_page):
    _, receive = subscriber
    page = subscriber_page
    pos = page["position"]
    source_record, group_record, snapshot = page["records"]
    source, group, story = source_record["id"], group_record["id"], snapshot["id"]
    article = snapshot["articles"][0]
    item = article["id"]
    snapshot["enrichments"] = []
    assert receive(page, None).status_code == 200
    mirrored = Story.get(story)
    assert mirrored.relevance == source_record["rank"] + snapshot["relevance_override"]
    sources_url = "/api/config/osint-sources"
    source_url = f"{sources_url}/{source}"
    listed = client.get(sources_url, query_string={"search": "Provider Newsroom"}, headers=auth_header).json["items"]
    assert listed[0]["connector_managed"] is True
    assert client.get(source_url, headers=auth_header).json["connector_managed"] is True
    assert client.put(source_url, json={"name": "Local edit"}, headers=auth_header).status_code == 409
    assert client.patch(source_url, json={"state": "enabled"}, headers=auth_header).status_code == 409
    assert client.post(f"{source_url}/collect", headers=auth_header).status_code == 409
    assert client.get(f"{source_url}/preview", headers=auth_header).status_code == 409
    admin_user = session.merge(admin_user)
    assert mirrored.to_detail_dict(admin_user)["can_edit"]
    update = {"title": "Local edit", "read": True, "important": True, "vote": "like"}
    assert client.patch(f"/api/assess/stories/{story}", headers=auth_header, json=update).status_code == 200
    assert mirrored.title == "Local edit"
    assert story in [row["id"] for row in Story.get_by_filter({"group": [group]}, admin_user)[0]]
    assert [row["id"] for row in Story.get_for_worker({"story_ids": [story]})] == [story]
    local_item = NewsItem(title="Local context")
    mirrored.news_items.append(local_item)
    session.commit()
    snapshot["summary"] = "Updated enrichment"
    # An article already present locally must not block a later story in the page.
    duplicate = {**snapshot, "id": str(uuid4()), "articles": [{**article, "id": str(uuid4())}]}
    fresh = {**snapshot, "id": str(uuid4()), "articles": [{**article, "id": str(uuid4()), "hash": "another-hash"}]}
    missing = {**snapshot, "id": str(uuid4()), "articles": [{**fresh["articles"][0], "osint_source_id": str(uuid4())}]}
    next_pos = {**pos, "after": 4}
    assert receive({**page, "records": [snapshot, duplicate, missing, fresh], "position": next_pos}, pos).status_code == 200
    assert Story.get(duplicate["id"]) is None and Story.get(missing["id"]) is None and Story.get(fresh["id"])
    assert mirrored.title == "Local edit" and mirrored.summary == "Provider summary"
    assert mirrored.important and mirrored.read and mirrored.likes == 1
    assert [row.id for row in mirrored.ordered_news_items] == [item, local_item.id]
    assert Story.ungroup_story(story)[1] == 200
    assert receive({**page, "records": [snapshot], "position": {**pos, "after": 5}}, next_pos).status_code == 200
    assert Story.get(story) is None and NewsItem.get(item).story_id != story
    new_source = str(uuid4())
    recreated = {**source_record, "id": new_source}
    assert receive({**page, "records": [recreated], "position": {**pos, "after": 6}}, {**pos, "after": 5}).status_code == 200
    assert OSINTSource.get(source).name == "Provider Newsroom"
    assert OSINTSource.get(new_source).name == f"Provider Newsroom ({new_source})"
    assert client.delete(f"/api/config/osint-sources/{new_source}?force=true", headers=auth_header).status_code == 409
    assert client.delete(f"/api/config/osint-source-groups/{group}", headers=auth_header).status_code == 409
    manual_id, manual_story_id = str(uuid4()), str(uuid4())
    manual_source = {**source_record, "id": manual_id, "manual": True, "name": "Manual", "key": "manual", "groups": [group]}
    manual_group = {**group_record, "sources": [source, manual_id]}
    manual_item = {**article, "id": str(uuid4()), "hash": "manual-provider-hash", "osint_source_id": manual_id}
    manual_story = {**snapshot, "id": manual_story_id, "articles": [manual_item]}
    assert (
        receive(
            {**page, "records": [manual_source, manual_group, manual_story], "position": {**pos, "after": 8}}, {**pos, "after": 6}
        ).status_code
        == 200
    )
    assert Story.get(manual_story_id).news_items[0].source == "manual"
    assert OSINTSource.get_manual() not in OSINTSourceGroup.get(group).osint_sources
    assert client.get(f"{sources_url}/manual", headers=auth_header).json["connector_managed"] is False
