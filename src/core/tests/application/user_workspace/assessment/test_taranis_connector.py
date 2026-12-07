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


def test_provider_window_publication_and_independent_subscribers(client, session, auth_header, api_header):
    now = Story.utcnow()
    source = OSINTSource("Provider RSS", "Example", "RSS_COLLECTOR", parameters={"FEED_URL": "https://example.test/secret"}, enabled=False)
    group = OSINTSourceGroup("Advisories")
    group.osint_sources = [source]
    session.add_all([source, group])
    session.flush()
    old = now - timedelta(days=100)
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

    def pull(token, days):
        query = {"days": days}
        records = []
        while True:
            response = client.get(ROOT + "/v1/feed", headers={"Authorization": f"Bearer {token}"}, query_string=query)
            assert response.status_code == 200
            assert b"example.test/secret" not in response.data
            page = FeedPage.model_validate(response.json)
            records.extend(page.records)
            if page.caught_up:
                return records, page.position
            query = {"position": page.position.model_dump_json()}

    records, pos = pull(tokens[0], 7)
    assert [str(row.id) for row in records if row.kind == "story"] == [story.id]
    snapshot = next(row for row in records if row.kind == "story")
    assert {"read", "important", "vote", "likes", "dislikes"}.isdisjoint(snapshot.model_dump())
    assert len(snapshot.articles) == 2 and snapshot.articles[0].published == old
    assert not any(row.kind == "story" for row in pull(tokens[1], 0)[0])
    session.add(PendingEnrichment(id=story.id, generation=str(uuid4())))
    story.summary = "In progress"
    session.commit()
    state = TaranisConnector.current()
    assert feed_page(state, pos, None).records == []
    session.delete(PendingEnrichment.get(story.id))
    story.summary = "Complete"
    session.commit()
    assert feed_page(state, pos, None).records[0].summary == "Complete"
    before_merge = feed_page(state, pos, None).position
    session.add(PendingEnrichment(id=story.id, generation=str(uuid4())))
    session.commit()
    assert Story.group_stories([story.id, earlier.id])[1] == 200
    assert feed_page(state, before_merge, None).records == []
    session.delete(PendingEnrichment.get(story.id))
    session.commit()
    survivor, absorbed = feed_page(state, before_merge, None).records
    assert survivor.id == absorbed.successors[0] and len(survivor.articles) == 3

    settings = client.get(ROOT + "/settings", headers=auth_header)
    assert all(token.encode() not in settings.data for token in tokens)
    key = next(row["id"] for row in settings.json["subscribers"] if row["name"] == "One")
    assert client.delete(f"{ROOT}/subscribers/{key}", headers=auth_header).status_code == 200
    assert client.get(ROOT + "/v1/feed", headers={"Authorization": f"Bearer {tokens[0]}"}).status_code == 401
    assert client.get(ROOT + "/v1/feed", headers={"Authorization": f"Bearer {tokens[1]}"}).status_code == 200


def test_subscriber_cursor_conflicts_and_local_triage(client, session, auth_header, api_header, admin_user, redis_client):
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
    pos = {"phase": "changes", "after": 3, "baseline": 3, "cutoff": None, "skip_history": False, "provider": provider}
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
    assert mirrored.title == "Story" and mirrored.summary == "Updated enrichment"
    assert mirrored.important and mirrored.read and mirrored.likes == 1
    assert [row.id for row in mirrored.ordered_news_items] == [item, local_item.id]
    assert (
        receive(
            {**page, "records": [{"kind": "remove", "entity": "story", "id": story}], "position": {**pos, "after": 5}}, next_pos
        ).status_code
        == 200
    )
    assert Story.get(story).to_detail_dict(admin_user)["can_edit"]
