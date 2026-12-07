from datetime import timedelta
from uuid import uuid4

from models.taranis_connector import FeedPage

from core.model.ioc import IOC
from core.model.news_item import NewsItem
from core.model.osint_source import OSINTSource, OSINTSourceGroup
from core.model.story import Story
from core.model.taranis_connector import PendingEnrichment, TaranisConnector
from core.service.taranis_feed import feed_page


ROOT = "/api/taranis-connector"


def _pull_history(client, token, days=None):
    query = {"days": days, "limit": 1}
    records = []
    while True:
        response = client.get(ROOT + "/v1/feed", headers={"Authorization": f"Bearer {token}"}, query_string=query)
        assert response.status_code == 200
        assert b"example.test/secret" not in response.data
        page = FeedPage.model_validate(response.json)
        records.extend(page.records)
        if page.caught_up:
            return records, page.position
        query = {"position": page.position.model_dump_json(), "limit": 1}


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
            NewsItem(title=f"Article {n}", content="Security advisory", osint_source_id=source.id, published=old, collected=date)
            for n, date in enumerate([old, now, old])
        ]
        story = Story(title="Enriched", news_items=items[:2], summary="Summary", created=old)
        earlier = Story(title="Outside window", news_items=items[2:])
        session.add_all([story, earlier])
    session.commit()
    assert client.put(ROOT + "/settings", json={"mode": "provider"}, headers=auth_header).status_code == 200
    tokens = [client.post(ROOT + "/subscribers", json={"name": name}, headers=auth_header).json["token"] for name in ("One", "Two")]
    assert client.get(ROOT + "/v1/feed", headers=api_header).status_code == 401
    assert client.post(ROOT + "/v1/feed", headers=auth_header, json={}).status_code == 405

    records, pos = _pull_history(client, tokens[0], 7)
    assert [str(row.id) for row in records if row.kind == "story"] == [story.id]
    snapshot = next(row for row in records if row.kind == "story")
    assert {"read", "important", "vote", "likes", "dislikes"}.isdisjoint(snapshot.model_dump())
    assert len(snapshot.articles) == 2 and snapshot.articles[0].published == old
    assert not any(row.kind == "story" for row in _pull_history(client, tokens[1], 0)[0])
    state = TaranisConnector.current()
    story.summary = "Changed locally"
    assert Story.group_stories([story.id, earlier.id])[1] == 200
    assert feed_page(state, pos, None).records == []
    with session.no_autoflush:
        added = NewsItem(title="Genuinely new article", osint_source_id=source.id)
        story.news_items.append(added)
    session.add(PendingEnrichment(id=story.id, generation=str(uuid4())))
    session.commit()
    assert feed_page(state, pos, None).records == []
    session.delete(PendingEnrichment.get(story.id))
    session.commit()
    page = feed_page(state, pos, None)
    assert len(page.records) == 1
    assert str(page.records[0].id) != story.id
    assert [str(item.id) for item in page.records[0].articles] == [added.id]
    assert client.delete(f"/api/assess/stories/{story.id}", headers=auth_header).status_code == 200
    assert feed_page(state, page.position, None).records == []

    settings = client.get(ROOT + "/settings", headers=auth_header)
    assert all(token.encode() not in settings.data for token in tokens)
    key = next(row["id"] for row in settings.json["subscribers"] if row["name"] == "One")
    assert client.delete(f"{ROOT}/subscribers/{key}", headers=auth_header).status_code == 200
    assert client.get(ROOT + "/v1/feed", headers={"Authorization": f"Bearer {tokens[0]}"}).status_code == 401
    assert client.get(ROOT + "/v1/feed", headers={"Authorization": f"Bearer {tokens[1]}"}).status_code == 200
    assert client.get(ROOT + "/v1/feed", headers={"Authorization": f"Bearer {tokens[1]}"}, query_string={"limit": 0}).status_code == 400


def test_provider_excludes_misp_rt_and_orphaned_articles(client, session, auth_header):
    source = OSINTSource("Provider RSS", "", "RSS_COLLECTOR", enabled=False)
    group = OSINTSourceGroup("Shared group")
    misp = OSINTSource("private MISP source", "", "MISP_COLLECTOR", enabled=False)
    rt = OSINTSource("private RT source", "", "RT_COLLECTOR", enabled=False)
    hidden_group = OSINTSourceGroup("private RT group")
    hidden_group.osint_sources = [rt]
    group.osint_sources = [source, misp]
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
        marked = Story(
            title="private event",
            attributes=[{"key": "misp_event_uuid", "value": "private event id"}],
            news_items=[NewsItem(title="archived event")],
        )
        orphan = Story(title="private unknown source", news_items=[NewsItem(title="article from a removed source")])
        orphan.news_items[0].osint_source = None
        session.add_all([mixed, ticket, marked, orphan])
        safe = Story(title="Public story", news_items=[NewsItem(title="Public article", osint_source_id=source.id)])
        session.add(safe)
    session.commit()
    assert client.put(ROOT + "/settings", json={"mode": "provider"}, headers=auth_header).status_code == 200
    token = client.post(ROOT + "/subscribers", json={"name": "Reader"}, headers=auth_header).json["token"]
    records, position = _pull_history(client, token)
    private_ids = (misp.id, rt.id, hidden_group.id, mixed.id, ticket.id, marked.id, orphan.id)
    assert all(value not in row.model_dump_json() for row in records for value in (*private_ids, "private"))
    assert [str(row.id) for row in records if row.kind == "story"] == [safe.id]
    # Restricting the story also blocks an earlier snapshot that a subscriber has yet to download.
    safe.news_items.append(NewsItem(title="Private ticket", osint_source_id=rt.id))
    session.commit()
    assert feed_page(TaranisConnector.current(), position, None).records == []
    assert not any(row.kind == "story" for row in _pull_history(client, token)[0])


def test_subscriber_cursor_conflicts_and_local_triage(client, session, auth_header, api_header, admin_user, redis_client, monkeypatch):
    from core.model.base_model import BaseModel

    # The API intentionally rolls back conflicting pages. Isolate those rollbacks
    # inside the fixture's test transaction, as they would be across real requests.
    session.remove()
    session.configure(join_transaction_mode="create_savepoint")
    session.get_bind().exec_driver_sql("BEGIN")
    token = str(uuid4())
    settings = {"mode": "subscriber", "provider_url": "https://provider.test", "interval_minutes": 17, "lookback_days": 9}
    saved = client.put(ROOT + "/settings", json={**settings, "token": token}, headers=auth_header)
    assert saved.status_code == 200 and token.encode() not in saved.data
    assert client.put(ROOT + "/settings", json=settings, headers=auth_header).status_code == 200
    assert client.get(ROOT + "/worker", headers=auth_header).status_code == 401
    config = client.get(ROOT + "/worker", headers=api_header)
    assert config.json["token"] == token and config.cache_control.no_store
    now = BaseModel.utcnow().replace(microsecond=0)
    stamp = now.isoformat()
    source, group, story, item, provider = (str(uuid4()) for _ in range(5))
    pos = {"after": 3, "baseline": 3, "cutoff": None, "skip_history": False, "provider": provider}
    article = {
        "id": item,
        "hash": "provider-hash",
        "tlp_level": "clear",
        "title": "Original title",
        "review": "",
        "author": "Author",
        "source": "Newsroom",
        "link": "https://example.test/item",
        "language": "en",
        "content": "Original content",
        "last_change": "bot",
        "published": stamp,
        "collected": stamp,
        "updated": stamp,
        "osint_source_id": source,
        "attributes": [],
        "tags": [{"name": "CVE-123", "tag_type": "cve"}],
    }
    snapshot = {
        "kind": "story",
        "id": story,
        "title": "Story",
        "description": "",
        "summary": "Provider summary",
        "last_change": "bot",
        "created": stamp,
        "updated": stamp,
        "relevance_override": 2,
        "attributes": [{"key": "TLP", "value": "clear"}],
        "articles": [article],
        "enrichments": [{"ioc_type": "cve", "value": "CVE-123", "status": "success", "updated_at": stamp}],
    }
    page = {
        "version": 1,
        "position": pos,
        "caught_up": True,
        "records": [
            {
                "kind": "source",
                "id": source,
                "manual": False,
                "name": "Provider Newsroom",
                "description": "",
                "rank": 4,
                "type": "rss_collector",
                "tlp": "clear",
                "icon": None,
            },
            {"kind": "group", "id": group, "name": "Provider Group", "description": "", "default": False, "sources": [source]},
            snapshot,
        ],
    }

    def receive(page, previous):
        return client.post(
            ROOT + "/worker", headers=api_header, json={"page": page, "generation": config.json["generation"], "previous": previous}
        )

    with monkeypatch.context() as limits:
        limits.setitem(client.application.config, "MAX_CONTENT_LENGTH", 512)
        assert receive(page, None).status_code == 413
        assert TaranisConnector.current().position is None

    conflict = OSINTSource("Provider Newsroom", "", "RSS_COLLECTOR", enabled=False)
    session.add(conflict)
    session.commit()
    assert receive(page, None).status_code == 409
    assert TaranisConnector.current().position is None and not Story.get(story)
    conflict.name = "Local newsroom"
    session.commit()
    assert receive(page, None).status_code == 200
    assert receive(page, None).status_code == 409
    mirrored = Story.get(story)
    assert mirrored and mirrored.revision == 1 and mirrored.ordered_news_items[0].updated == now
    assert IOC.get_by_value("CVE-123").updated_at == now
    assert mirrored.news_items[0].osint_source.groups[0].name == "Provider Group"
    assert not mirrored.news_items[0].osint_source.enabled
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
    next_pos = {**pos, "after": 4}
    assert receive({**page, "records": [snapshot], "position": next_pos}, pos).status_code == 200
    assert mirrored.title == "Local edit" and mirrored.summary == "Provider summary"
    assert mirrored.important and mirrored.read and mirrored.likes == 1
    assert [row.id for row in mirrored.ordered_news_items] == [item, local_item.id]
    assert Story.ungroup_story(story)[1] == 200
    assert receive({**page, "records": [snapshot], "position": {**pos, "after": 5}}, next_pos).status_code == 200
    assert Story.get(story) is None and NewsItem.get(item).story_id != story
    new_source = str(uuid4())
    recreated = {**page["records"][0], "id": new_source}
    assert receive({**page, "records": [recreated], "position": {**pos, "after": 6}}, {**pos, "after": 5}).status_code == 200
    assert OSINTSource.get(source).name == "Provider Newsroom"
    assert OSINTSource.get(new_source).name == f"Provider Newsroom ({new_source})"
