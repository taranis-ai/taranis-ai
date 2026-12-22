# pyright: reportAttributeAccessIssue=false
import importlib.util
import json
import sys
import uuid
from base64 import b64decode, b64encode
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest
from PIL import Image
from sqlalchemy import select


def _tag_names(tags: list[dict] | dict[str, dict]) -> set[str]:
    if isinstance(tags, dict):
        tags = list(tags.values())
    return {tag["name"] for tag in tags}


def _expected_story_tag_names(story: dict) -> set[str]:
    return {tag["name"] for item in story.get("news_items", []) for tag in item.get("tags", [])}


class TestWorkerApi:
    base_uri = "/api/worker"

    def test_task_changes_require_worker_auth_and_publish_only_invalidation(self, client, api_header, auth_header, monkeypatch):
        from core.managers.realtime_publisher import realtime_publisher

        publication = Mock(return_value=True)
        monkeypatch.setattr(realtime_publisher, "publish", publication)
        payload = {"user_ids": ["owner", "second-owner", "owner"]}
        path = f"{self.base_uri}/tasks/changed"
        assert client.post(path, json=payload).status_code == 401
        assert client.post(path, json=payload, headers=auth_header).status_code == 401
        publication.assert_not_called()
        for invalid_payload in (
            [],
            {"user_ids": "owner"},
            {"user_ids": [123]},
            {"user_ids": [""]},
            {"user_ids": ["x" * 37]},
            {"user_ids": ["owner"] * 101},
        ):
            response = client.post(path, json=invalid_payload, headers=api_header)
            assert response.status_code == 400
            assert response.get_json() == {"error": "Invalid task change notice"}
        publication.assert_not_called()

        assert client.post(path, json=payload, headers=api_header).status_code == 200
        assert [call.args for call in publication.call_args_list] == [
            ("global:events", "scheduler.changed", "invalidated"),
            (["user:#owner", "user:#second-owner"], "task.changed", "invalidated"),
        ]
        assert all(not call.kwargs for call in publication.call_args_list)

        publication.reset_mock()
        assert client.post(path, json={}, headers=api_header).status_code == 200
        publication.assert_called_once_with("global:events", "scheduler.changed", "invalidated")

        publication.side_effect = RuntimeError("Realtime unavailable")
        assert client.post(path, json=payload, headers=api_header).status_code == 200

    def test_restore_queue_state_after_redis_loss(self, client, api_header, session, redis_client, monkeypatch):
        from models.queue_suspension import read_queue_state, suspension_key

        from core.config import Config
        from core.managers.queue_manager import CRON_DEFS_KEY, CRON_NEXT_KEY
        from core.model.settings import Settings
        from core.model.word_list import WordList
        from tests.application.support.builders import create_osint_source

        source = create_osint_source(rank=0, name="Redis recovery source")
        source_id = source.id
        spec = source.get_cron_spec()
        session.commit()
        manager = client.application.extensions["rq"]
        server = redis_client.connection_pool.connection_kwargs["server"]
        monkeypatch.setattr(server, "connected", False)
        assert not manager.register_cron_job(spec)
        assert not manager.unregister_cron_job(f"osint_source_{source_id}")
        assert manager.ping_workers()[1] == 500
        assert manager.error == ""
        monkeypatch.setattr(server, "connected", True)
        redis_client.flushall()
        manager.error = "Could not reach Redis"
        assert client.post(f"{self.base_uri}/cron-jobs").status_code == 401
        assert not redis_client.exists(CRON_DEFS_KEY)

        # Recovery must preserve work accepted after Redis became available again.
        manager.error = ""
        word_list = WordList.add({"name": "Recovery list", "link": "https://example.test/terms"})
        job_id = f"gather_word_list_{word_list.id}"
        assert manager.gather_word_list(word_list.id, user_id="request-owner")[1] == 200
        manager.error = "Could not reach Redis"
        response = client.post(f"{self.base_uri}/cron-jobs", headers=api_header)

        assert response.status_code == 200
        assert manager.error == ""
        queue = manager.get_queue("misc")
        assert queue.job_ids.count(job_id) == 1
        assert queue.fetch_job(job_id).meta["user_id"] == "request-owner"
        restored_ids = {job_id.decode() for job_id in redis_client.hkeys(CRON_DEFS_KEY)}
        assert {f"osint_source_{source_id}", "cleanup_token_blacklist", "cleanup_task_history"} <= restored_ids
        assert redis_client.zscore(CRON_NEXT_KEY, spec.job_id) is not None

        # A reconnect must restore the gate without skipping a run that fell due during the outage.
        gate = read_queue_state(redis_client, "collectors")
        assert gate is not None
        redis_client.delete(suspension_key("collectors"))
        redis_client.zadd(CRON_NEXT_KEY, {spec.job_id: 1000, "cleanup_token_blacklist": 1000})
        redis_client.hset(CRON_DEFS_KEY, "cleanup_token_blacklist", '{"cron":"0 1 * * *"}')
        redis_client.zrem(CRON_NEXT_KEY, "cleanup_task_history")
        assert client.post(f"{self.base_uri}/cron-jobs", headers=api_header).status_code == 200
        assert read_queue_state(redis_client, "collectors") == gate
        assert redis_client.zscore(CRON_NEXT_KEY, spec.job_id) == 1000
        assert redis_client.zscore(CRON_NEXT_KEY, "cleanup_token_blacklist") > 1000
        assert redis_client.zscore(CRON_NEXT_KEY, "cleanup_task_history") is not None

        # A joining replica repairs a partial schedule write while cron and workers keep running.
        manager.restore_for_build("test-build", force=True)
        redis_client.hdel(CRON_DEFS_KEY, spec.job_id)
        redis_client.zrem(CRON_NEXT_KEY, spec.job_id)
        redis_client.hset(CRON_DEFS_KEY, "deleted_source", "{}")
        stale_run = manager.enqueue_task("misc", "cleanup_task_history", job_id="cron_deleted_source_1")
        due = redis_client.zscore(CRON_NEXT_KEY, "cleanup_token_blacklist")
        # Same-build startup must restore a durable Stop even when Redis retained its old gate.
        entry = Settings.get_settings_entry(for_update=True)
        stopped_gate = gate.model_copy(update={"stopped": True})
        entry.settings = {**entry.settings, "collector_state": stopped_gate.model_dump()}
        session.commit()
        manager.restore_for_build("test-build", force=False)
        assert read_queue_state(redis_client, "collectors") == stopped_gate
        assert redis_client.hexists(CRON_DEFS_KEY, spec.job_id)
        assert redis_client.zscore(CRON_NEXT_KEY, spec.job_id) is not None
        assert redis_client.zscore(CRON_NEXT_KEY, "cleanup_token_blacklist") == due
        assert not redis_client.hexists(CRON_DEFS_KEY, "deleted_source")
        assert stale_run.id in queue.job_ids
        assert queue.job_ids.count(job_id) == 1
        assert queue.fetch_job(job_id).meta["user_id"] == "request-owner"

        queue.fetch_job(job_id).delete()
        assert client.post(f"{self.base_uri}/cron-jobs", headers=api_header).status_code == 200
        assert queue.job_ids.count(job_id) == 1
        assert queue.fetch_job(job_id).meta["user_id"] is None
        assert manager.gather_word_list(word_list.id, user_id="request-owner")[1] == 200
        assert queue.job_ids.count(job_id) == 1
        assert queue.fetch_job(job_id).meta["user_id"] == "request-owner"

        queue.fetch_job(job_id).delete()
        with monkeypatch.context() as failed_enqueue:
            failed_enqueue.setattr(manager, "enqueue_task", lambda *args, **kwargs: False)
            with pytest.raises(RuntimeError, match="Could not initialize queue runtime state"):
                manager.restore_for_build("test-build", force=True)
        assert redis_client.get("taranis:core:queue-bootstrap") == b""
        manager.restore_for_build("test-build", force=False)
        assert queue.job_ids.count(job_id) == 1

        read_specs = manager._get_managed_cron_specs
        with monkeypatch.context() as restart:
            # Make Redis disappear after the first snapshot but before its writes.
            def restart_once():
                restart.setattr(manager, "_get_managed_cron_specs", read_specs)
                redis_client.flushall()
                return {}

            restart.setattr(manager, "_get_managed_cron_specs", restart_once)
            with pytest.raises(RuntimeError, match="Redis restarted"):
                manager.restore_for_build("test-build", force=True)
        assert redis_client.get("taranis:core:queue-bootstrap") is None
        manager.restore_for_build("test-build", force=False)
        assert redis_client.hexists(CRON_DEFS_KEY, spec.job_id)
        assert read_queue_state(redis_client, "collectors") == stopped_gate

        with monkeypatch.context() as bulk:
            next_list = WordList.add({"name": "Next list", "link": "https://example.test/next"})
            bulk.setattr(WordList, "get_all_for_gathering", lambda: [word_list, next_list])
            redis_client.lrem(queue.key, 1, job_id)
            result, status = manager.gather_all_word_lists()
            assert status == 200 and result["accepted"] == result["skipped"] == 1
            assert job_id not in queue.job_ids and f"gather_word_list_{next_list.id}" in queue.job_ids

            bulk.setattr(WordList, "get_all_for_gathering", lambda: [word_list] * 4)
            bulk.setattr(manager, "gather_word_list", Mock(side_effect=[({}, 409), ({}, 200), ({"error": "Could not reach Redis"}, 500)]))
            result, status = manager.gather_all_word_lists()
            assert status == 500 and result["accepted"] == 1 and result["skipped"] == 1 and result["not_attempted"] == 1

        monkeypatch.setattr(Config, "QUEUE_ENABLED", False)
        response = client.post(f"{self.base_uri}/cron-jobs", headers=api_header)
        assert response.status_code == 503
        assert response.get_json() == {"error": "Could not restore queue runtime state"}

    @pytest.mark.parametrize("preceding_candidates", [0, 501])
    def test_fuzzy_collection_groups_distinct_urls(self, client, api_header, session, preceding_candidates, monkeypatch):
        from core.model.news_item import NewsItem
        from core.model.news_item_attribute import NewsItemAttribute
        from tests.application.support.builders import build_news_item_payload, create_osint_source, create_story

        source = create_osint_source(rank=0)
        if preceding_candidates:
            create_story(
                news_items=[
                    build_news_item_payload(source.id, content="The botanical gardens open their new orchid exhibition this weekend. " * 20)
                    for _ in range(preceding_candidates)
                ]
            )
        body = (Path(__file__).parents[2] / "test_data" / "fuzzy_article.txt").read_text()
        original = build_news_item_payload(source.id, content=body)
        duplicate = build_news_item_payload(source.id, content=body.replace("on Tuesday", "on Wednesday"))
        changed = Mock()
        monkeypatch.setattr("core.api.worker.realtime_publisher.assess_changed", changed)
        response = client.post(f"{self.base_uri}/news-items", json=[original], headers=api_header)
        assert response.status_code == 200
        changed.assert_called_once_with()
        story = NewsItem.get(original["id"]).story
        story.upsert_attribute(NewsItemAttribute("SUMMARY_BOT", "completed"))
        session.commit()

        response = client.post(f"{self.base_uri}/news-items", json=[duplicate], headers=api_header)
        assert response.status_code == 200
        assert response.json["news_item_ids"] == [duplicate["id"]]
        assert response.json["story_ids"] == [story.id]
        assert response.json["counts"]["grouped"] == 1
        assert story.find_attribute_by_key("SUMMARY_BOT") is None
        assert NewsItem.get(original["id"]).story_id == NewsItem.get(duplicate["id"]).story_id
        assert NewsItem.get(original["id"]).fuzzy_hash
        assert changed.call_count == 2

        response = client.post(f"{self.base_uri}/news-items", json=[duplicate], headers=api_header)
        assert response.status_code == 200
        assert response.json["message"] == "All news items were skipped"
        assert changed.call_count == 2

    @pytest.mark.parametrize("body", ["A short report: 10 affected systems.", None])
    @pytest.mark.parametrize("publication_days_later", [0, 1])
    def test_collection_url_updates_preserve_history_and_analyst_work(self, client, api_header, session, body, publication_days_later):
        from models.revision_diff import build_story_revision_diff_payload

        from core.model.news_item import NewsItem
        from core.model.news_item_attribute import NewsItemAttribute
        from core.model.revision import StoryRevision
        from core.model.story import Story
        from tests.application.support.builders import build_news_item_payload, create_osint_source

        source = create_osint_source(rank=0)
        body = body or (Path(__file__).parents[2] / "test_data" / "fuzzy_article.txt").read_text()
        original = build_news_item_payload(source.id, content=body)
        original["published"] = original["collected"] = (NewsItem.utcnow() - timedelta(days=90)).isoformat()
        response = client.post(f"{self.base_uri}/news-items", json=[original], headers=api_header)
        assert response.status_code == 200
        item = NewsItem.get(original["id"])
        story = item.story
        story.read = True
        story.title = "Analyst headline"
        story.summary = "Analyst summary"
        story.upsert_attribute(NewsItemAttribute("SUMMARY_BOT", "completed"))
        item.review = "Analyst review"
        session.commit()
        published, collected = item.published, item.collected
        corrected = original | {
            "id": str(uuid.uuid4()),
            "title": "Corrected source headline",
            "content": body + " Correction: 100 affected systems.",
            "collected": NewsItem.utcnow().isoformat(),
            "published": (published + timedelta(days=publication_days_later)).isoformat(),
        }
        response = client.post(f"{self.base_uri}/news-items", json=[corrected], headers=api_header)
        assert response.status_code == 200
        assert response.json["counts"]["updated"] == 1
        assert response.json["news_item_ids"] == [item.id]
        assert response.json["story_ids"] == [story.id]
        assert story.find_attribute_by_key("SUMMARY_BOT") is None
        assert len(story.news_items) == 1
        assert item.content == corrected["content"]
        assert item.title == corrected["title"]
        assert item.published == published + timedelta(days=publication_days_later)
        assert item.collected == collected
        assert item.review == "Analyst review"
        assert (story.title, story.summary, story.read) == ("Analyst headline", "Analyst summary", False)
        assert story.id not in session.execute(Story.get_filter_query({"range": "shift"}).with_only_columns(Story.id)).scalars()

        revisions = session.scalars(select(StoryRevision).where(StoryRevision.story_id == story.id).order_by(StoryRevision.revision)).all()
        assert revisions[-2].data["news_items"][0]["content"] == body
        assert revisions[-1].data["news_items"][0]["content"] == corrected["content"]
        diff = build_story_revision_diff_payload(story.id, story.title, revisions[-2].to_dict(), revisions[-1].to_dict())
        assert any(change.field.endswith(": Content") for change in diff.changes)
        revision_count = story.revision
        story.upsert_attribute(NewsItemAttribute("SUMMARY_BOT", "completed-again"))
        session.commit()
        older = original | {"published": (item.published - timedelta(seconds=1)).isoformat()}
        for retry, expected_action in (
            (corrected, "unchanged"),
            (older, "stale"),
            (corrected | {"collected": NewsItem.utcnow().isoformat()}, "unchanged"),
        ):
            response = client.post(f"{self.base_uri}/news-items", json=[retry], headers=api_header)
            assert response.status_code == 200
            assert response.json["message"] == "All news items were skipped"
            assert response.json["counts"][expected_action] == 1
            assert item.content == corrected["content"]
            assert story.revision == revision_count
            assert story.find_attribute_by_key("SUMMARY_BOT").value == "completed-again"

        # A newer date alone advances the comparison date without creating a content revision.
        newer_published = item.published + timedelta(days=1)
        unchanged = corrected | {"published": newer_published.isoformat()}
        updated = item.updated
        response = client.post(f"{self.base_uri}/news-items", json=[unchanged], headers=api_header)
        assert response.status_code == 200
        assert response.json["counts"]["unchanged"] == 1
        assert item.published == newer_published
        assert (item.updated, story.revision) == (updated, revision_count)
        response = client.post(f"{self.base_uri}/news-items", json=[corrected | {"content": body}], headers=api_header)
        assert response.status_code == 200
        assert response.json["counts"]["stale"] == 1
        assert item.content == corrected["content"]

        # Identical URLs and titles in a different source are separate evidence.
        other_source = create_osint_source(rank=1)
        response = client.post(f"{self.base_uri}/news-items", json=[corrected | {"osint_source_id": other_source.id}], headers=api_header)
        assert response.status_code == 200
        assert response.json["counts"]["created"] == 1

    def test_collection_fills_missing_title_and_preserves_partial_refreshes(self, client, api_header, auth_header, session):
        from core.model.news_item import NewsItem
        from tests.application.support.builders import build_news_item_payload, create_osint_source

        source = create_osint_source(rank=0)
        endpoint = f"{self.base_uri}/news-items"
        original = build_news_item_payload(source.id, content="<p>Opening,  lines.\nNow extra text</p>") | {"title": " \t "}
        response = client.post(endpoint, json=[original], headers=api_header)
        assert response.status_code == 200
        item = NewsItem.get(original["id"])
        story = item.story
        assert item.title == story.title == "Opening, lines. Now"

        manual_endpoint = "/api/assess/news-items"
        response = client.post(
            manual_endpoint, json={"title": item.title, "content": original["content"], "link": original["link"]}, headers=auth_header
        )
        assert response.status_code == 409
        assert response.json["skipped_news_item_story_id"] == story.id

        body_only = original | {"content": "A completely different body arrives on the second collection."}
        response = client.post(endpoint, json=[body_only], headers=api_header)
        assert response.status_code == 200
        assert response.json["news_item_ids"] == [item.id]
        assert item.title == story.title == "Opening, lines. Now"

        title_only = original | {"title": "Extracted headline", "content": "<p>&nbsp;</p>"}
        without_url = build_news_item_payload(source.id, content="Another body-only article") | {"title": "", "link": ""}
        response = client.post(endpoint, json=[title_only, without_url, without_url], headers=api_header)
        assert response.status_code == 200
        assert response.json["counts"] == {"created": 1, "updated": 1, "grouped": 0, "unchanged": 1, "stale": 0}
        assert response.json["news_item_ids"] == [item.id, without_url["id"]]
        assert item.content == body_only["content"]
        assert item.title == title_only["title"]
        assert item.story_id == story.id
        assert story.title == "Opening, lines. Now"

        unlinked_item = NewsItem.get(without_url["id"])
        response = client.post(manual_endpoint, json={"title": unlinked_item.title, "content": without_url["content"]}, headers=auth_header)
        assert response.status_code == 409
        assert response.json["skipped_news_item_story_id"] == unlinked_item.story_id

    def test_collection_invalid_batch_is_not_unchanged(self, client, api_header, isolated_commits, monkeypatch):
        from core.model.news_item import NewsItem
        from core.model.news_item_attribute import NewsItemAttribute
        from tests.application.support.builders import build_news_item_payload, create_osint_source

        changed = Mock()
        monkeypatch.setattr("core.api.worker.realtime_publisher.assess_changed", changed)
        response = client.post(f"{self.base_uri}/news-items", json=[{"osint_source_id": "missing"}], headers=api_header)
        assert response.status_code == 400
        assert "error" in response.json
        changed.assert_not_called()

        source = create_osint_source(rank=0)
        incoming = build_news_item_payload(source.id, content="Retained after a later failure")
        oversized = build_news_item_payload(source.id) | {"tags": [{"name": "x" * 256}]}
        response = client.post(f"{self.base_uri}/news-items", json=[incoming, oversized], headers=api_header)
        assert response.status_code == 400
        assert NewsItem.get(incoming["id"]) is None

        missing_source_item = build_news_item_payload(str(uuid.uuid4()))
        response = client.post(f"{self.base_uri}/news-items", json=[incoming, missing_source_item], headers=api_header)
        assert response.status_code == 400
        item = NewsItem.get(response.json["news_item_ids"][0])
        assert item.content == incoming["content"]
        assert response.json["story_ids"] == [item.story_id]
        assert response.json["counts"] == {"created": 1, "updated": 0, "grouped": 0, "unchanged": 0, "stale": 0}
        changed.assert_called_once_with()

        item.story.attributes.append(NewsItemAttribute("rt_id", "protected"))
        isolated_commits.commit()
        assert client.post(f"{self.base_uri}/news-items", json=[incoming], headers=api_header).json["counts"]["unchanged"] == 1
        correction = incoming | {"content": "Another correction"}
        assert client.post(f"{self.base_uri}/news-items", json=[correction], headers=api_header).status_code == 409
        changed.assert_called_once_with()

        monkeypatch.setattr(
            "core.service.collection.refresh_misp_auto_update_jobs", Mock(side_effect=RuntimeError("private failure details"))
        )
        incoming = build_news_item_payload(source.id, content="Committed before scheduling failed")
        response = client.post(f"{self.base_uri}/news-items", json=[incoming], headers=api_header)
        assert response.status_code == 500
        assert response.json["error"] == "Failed to ingest collected news items"
        item = NewsItem.get(response.json["news_item_ids"][0])
        assert item.content == incoming["content"]
        assert response.json["story_ids"] == [item.story_id]
        assert response.json["counts"]["created"] == 1

    @pytest.mark.parametrize("threshold", [85, 86])
    def test_collection_group_threshold_is_inclusive(self, client, api_header, session, auth_header, threshold):
        import fuzzbite

        from core.model.news_item import NewsItem
        from tests.application.support.builders import build_news_item_payload, create_osint_source, create_story

        response = client.patch("/api/settings/settings", json={"settings": {"collection_group_threshold": threshold}}, headers=auth_header)
        assert response.status_code == 200
        source = create_osint_source(rank=0)
        body = NewsItem.normalized_content((Path(__file__).parents[2] / "test_data" / "fuzzy_article.txt").read_text())
        assert fuzzbite.compare(NewsItem.get_fuzzy_hash(body), NewsItem.get_fuzzy_hash(body[497:])) == 85
        create_story(news_items=[build_news_item_payload(source.id, content=body)])
        incoming = build_news_item_payload(source.id, content=body[497:])
        response = client.post(f"{self.base_uri}/news-items", json=[incoming], headers=api_header)
        assert response.status_code == 200
        assert response.json["counts"]["grouped" if threshold == 85 else "created"] == 1

    @pytest.mark.parametrize("lookback_days", [30, 60])
    def test_fuzzy_collection_respects_source_and_time(self, client, api_header, session, auth_header, lookback_days):
        from core.model.news_item import NewsItem
        from tests.application.support.builders import build_news_item_payload, create_osint_source, create_story

        source = create_osint_source(rank=0)
        response = client.patch("/api/settings/settings", json={"settings": {"collection_lookback_days": lookback_days}}, headers=auth_header)
        assert response.status_code == 200
        other_source = create_osint_source(rank=1)
        body = (Path(__file__).parents[2] / "test_data" / "fuzzy_article.txt").read_text()
        old = build_news_item_payload(source.id, content=body)
        old["collected"] = (NewsItem.utcnow() - timedelta(days=31)).isoformat()
        create_story(news_items=[old, build_news_item_payload(other_source.id, content=body)])

        incoming = build_news_item_payload(source.id, content=body)
        response = client.post(f"{self.base_uri}/news-items", json=[incoming], headers=api_header)
        assert response.status_code == 200
        assert response.json["news_item_ids"] == [incoming["id"]]
        assert response.json["counts"]["created" if lookback_days == 30 else "grouped"] == 1

    def test_rss_source_includes_global_entry_limit(self, client, api_header, fake_source, monkeypatch):
        monkeypatch.setattr(
            "core.model.osint_source.Settings.get_settings",
            lambda: {"rss_collector_max_entries": 17},
        )

        response = client.get(f"{self.base_uri}/osint-sources/{fake_source}", headers=api_header)

        assert response.status_code == 200
        assert response.get_json()["rss_collector_max_entries"] == 17

    def test_mastodon_cursor_comes_from_latest_task_result(self, client, api_header, app):
        from core.model.osint_source import OSINTSource
        from core.model.task import Task

        source_id = str(uuid.uuid4())
        task_ids = [f"collect_mastodon_collector_{source_id}", f"cron_osint_source_{source_id}_{uuid.uuid4().hex}"]
        cursor = {
            "timeline": "https://mastodon.example|hashtag|security",
            "last_status_id": "123",
        }
        payload = {
            "id": task_ids[0],
            "task": "collector_task",
            "worker_id": source_id,
            "worker_type": "mastodon_collector",
            "result": {"message": "Collected", "data": {"source_id": source_id, "mastodon_cursor": cursor}},
            "status": "SUCCESS",
        }

        try:
            with app.app_context():
                OSINTSource.add(
                    {
                        "id": source_id,
                        "name": "Mastodon cursor test",
                        "description": "Mastodon cursor test",
                        "type": "mastodon_collector",
                        "parameters": {
                            "INSTANCE_URL": "https://mastodon.example",
                            "TIMELINE": "hashtag",
                            "HASHTAG": "security",
                        },
                    }
                )

            response = client.post("/api/tasks", json=payload, headers=api_header)
            assert response.status_code == 200

            source_response = client.get(f"{self.base_uri}/osint-sources/{source_id}", headers=api_header)
            assert source_response.status_code == 200
            assert source_response.get_json()["mastodon_cursor"] == cursor
            assert "rss_collector_max_entries" not in source_response.get_json()

            malformed = {
                **payload,
                "id": task_ids[1],
                "result": {"message": "Ignored", "data": {"mastodon_cursor": {"last_status_id": 124}}},
            }
            assert client.post("/api/tasks", json=malformed, headers=api_header).status_code == 200

            source_response = client.get(f"{self.base_uri}/osint-sources/{source_id}", headers=api_header)
            assert source_response.status_code == 200
            assert "mastodon_cursor" not in source_response.get_json()
        finally:
            with app.app_context():
                for task_id in task_ids:
                    if Task.get(task_id):
                        Task.delete(task_id)
                if OSINTSource.get(source_id):
                    OSINTSource.delete(source_id)

    def test_bot_story_query_uses_default_lookback_setting(self, client, api_header, monkeypatch):
        captured_filter = {}
        current_time = datetime(2026, 8, 12, 12, 0)

        monkeypatch.setattr("core.api.worker.Settings.get_settings", lambda: {"default_bot_lookback_days": 5})
        monkeypatch.setattr("core.api.worker.Story.utcnow", lambda: current_time)

        def capture_filter(filter_args):
            captured_filter.update(filter_args)
            return [{"id": "story-1"}]

        monkeypatch.setattr("core.api.worker.Story.get_for_worker", capture_filter)

        response = client.get(
            f"{self.base_uri}/stories",
            query_string={"worker": "true", "exclude_attr": "ANALYST_BOT"},
            headers=api_header,
        )

        assert response.status_code == 200
        assert captured_filter["timefrom"] == "2026-08-07T12:00:00"

    def test_zero_bot_lookback_does_not_apply_timefrom(self, client, api_header, monkeypatch):
        captured_filter = {}

        monkeypatch.setattr("core.api.worker.Settings.get_settings", lambda: {"default_bot_lookback_days": 0})

        def capture_filter(filter_args):
            captured_filter.update(filter_args)
            return [{"id": "story-1"}]

        monkeypatch.setattr("core.api.worker.Story.get_for_worker", capture_filter)

        response = client.get(
            f"{self.base_uri}/stories",
            query_string={"worker": "true", "exclude_attr": "ANALYST_BOT"},
            headers=api_header,
        )

        assert response.status_code == 200
        assert "timefrom" not in captured_filter

    def test_non_bot_story_query_does_not_apply_default_lookback(self, client, api_header, monkeypatch):
        captured_filter = {}

        def capture_filter(filter_args):
            captured_filter.update(filter_args)
            return [{"id": "story-1"}]

        monkeypatch.setattr("core.api.worker.Story.get_for_worker", capture_filter)

        response = client.get(
            f"{self.base_uri}/stories",
            query_string={"source": "source-1"},
            headers=api_header,
        )

        assert response.status_code == 200
        assert "timefrom" not in captured_filter

    def test_worker_story_lists_batch_related_data(self, client, stories, api_header):
        from sqlalchemy import event

        from core.managers.db_manager import db

        query_counts = []
        returned_ids = []
        for limit in (1, len(stories)):
            db.session.expire_all()
            statements = []

            def collect(_conn, _cursor, statement, _params, _context, _many, collected=statements):
                if statement.lstrip().upper().startswith("SELECT"):
                    collected.append(statement)

            event.listen(db.engine, "before_cursor_execute", collect)
            try:
                response = client.get(f"{self.base_uri}/stories", headers=api_header, query_string={"story_ids": stories, "limit": limit})
                assert response.status_code == 200
                payload = response.get_json()
                assert len(payload) == limit
                returned_ids.append([item["id"] for item in payload])
                query_counts.append(len(statements))
            finally:
                event.remove(db.engine, "before_cursor_execute", collect)

        assert set(returned_ids[1]) == set(stories)
        assert returned_ids[0] == returned_ids[1][:1]
        assert query_counts[1] <= query_counts[0] + 1, query_counts

    def test_post_collection_bots_forwards_user_id(self, client, api_header, monkeypatch):
        captured = {}

        def fake_post_collection_bots(source_id, user_id=None, story_ids=None):
            captured["source_id"] = source_id
            captured["user_id"] = user_id
            captured["story_ids"] = story_ids
            return {"message": "scheduled"}, 200

        monkeypatch.setattr("core.api.worker.queue_manager.queue_manager.post_collection_bots", fake_post_collection_bots)

        response = client.put(
            f"{self.base_uri}/post-collection-bots",
            json={"source_id": "source-1", "user_id": "user-1", "story_ids": ["changed-story"]},
            headers=api_header,
        )

        assert response.status_code == 200
        assert captured == {"source_id": "source-1", "user_id": "user-1", "story_ids": ["changed-story"]}
        for invalid in (None, "changed-story", [1], [""]):
            response = client.put(
                f"{self.base_uri}/post-collection-bots", json={"source_id": "source-1", "story_ids": invalid}, headers=api_header
            )
            assert response.status_code == 400

    @pytest.mark.parametrize(
        "result_payload",
        [
            {"message": "", "reason": None, "retryable": False, "data": []},
            {"message": "Preview finished", "reason": None, "retryable": False, "data": False},
            {"message": "Preview finished", "reason": None, "retryable": False, "data": 0},
        ],
    )
    def test_worker_task_results_preserves_falsy_result_fields(self, client, api_header, app, result_payload):
        from core.model.task import Task

        task_id = f"task-result-{uuid.uuid4().hex}"

        payload = {"id": task_id, "task": "collector_preview", "result": result_payload, "status": "SUCCESS"}

        try:
            response = client.post("/api/tasks", json=payload, headers=api_header)

            assert response.status_code == 200
            assert response.get_json()["task"] == "collector_preview"
            assert response.get_json()["result"] == result_payload

            with app.app_context():
                stored = Task.get(task_id)
                assert stored is not None
                assert stored.to_dict()["result"] == result_payload
                assert stored.task == "collector_preview"
        finally:
            with app.app_context():
                if Task.get(task_id):
                    Task.delete(task_id)

    @pytest.mark.parametrize("status", ["PREVIEW", "FAILURE"])
    def test_worker_preview_terminal_result_publishes_realtime_event(self, client, api_header, app, fake_source, monkeypatch, status):
        from core.model.task import Task

        source_id = fake_source
        user_id = str(uuid.uuid4())
        task_id = f"source_preview_{source_id}"
        publish = Mock(return_value=True)
        monkeypatch.setattr("core.service.task.realtime_publisher.osint_source_preview_finished", publish)

        payload = {
            "id": task_id,
            "task": "collector_preview",
            "user_id": user_id,
            "result": {"message": "Preview finished", "reason": None, "retryable": False, "data": []},
            "status": status,
        }

        try:
            response = client.post("/api/tasks", json=payload, headers=api_header)

            assert response.status_code == 200
            publish.assert_called_once_with(source_id, user_id, status)
        finally:
            with app.app_context():
                if Task.get(task_id):
                    Task.delete(task_id)

    def test_worker_story_update(self, client, stories, cleanup_story_update_data, api_header):
        """
        This test queries the story update authenticated.
        It expects a valid data and a valid status-code
        """

        story_1_id = stories[0]
        response = client.get(
            f"{self.base_uri}/stories",
            headers=api_header,
            query_string={"story_id": story_1_id},
        )

        story_1 = response.get_json()[0]
        assert story_1.get("attributes", {}).get("TLP", {}).get("value", "no TLP attribute") == "clear", (
            "TLP attribute should be clear on preseed"
        )

        update_story_data = cleanup_story_update_data
        update_story_data["id"] = story_1_id

        response = client.post(
            f"{self.base_uri}/stories",
            json=update_story_data,
            headers=api_header,
        )

        assert response.status_code == 200
        result = response.get_json()
        assert result.get("message") == "Story updated successfully"
        assert result.get("id") == story_1_id

        response = client.get(f"{self.base_uri}/stories", headers=api_header, query_string={"story_id": story_1_id})

        assert response.status_code == 200
        assert response.get_json()[0].get("title") == update_story_data["title"]
        assert response.get_json()[0].get("id") == story_1_id
        assert response.get_json()[0].get("attributes", {}).get("TLP", {}).get("value", "no TLP attribute") == "clear", (
            "TLP attribute should be kept after update"
        )
        assert len(response.get_json()[0].get("attributes")) == 3

    def test_worker_story_update_with_new_news_item(self, client, stories, cleanup_story_update_data, cleanup_news_item, api_header):
        """
        This test updates the same story as before (using the story_id from the previous test)
        by including new news items and adding an extra attribute.
        It verifies that the total number of news_items in the story increases as expected.
        """
        from core.model.news_item import NewsItem
        from core.model.story import Story

        story_1_id = stories[0]

        # Get the current state of the story to know the original number of news items.
        response = client.get(
            f"{self.base_uri}/stories",
            headers=api_header,
            query_string={"story_id": story_1_id},
        )
        assert response.status_code == 200
        original_story = response.get_json()[0]
        original_news_items = original_story.get("news_items", [])
        assert len(original_news_items) == 1
        assert len(original_story.get("attributes", {})) == 3, "Number of expected attributes is 3"

        update_data = cleanup_story_update_data.copy()
        update_data["id"] = story_1_id  # reuse the story id from the previous test
        expected_tags = [{"name": "tag1", "tag_type": "misc"}, {"name": "tag2", "tag_type": "misc"}]
        update_data["news_items"] = [{**cleanup_news_item, "tags": expected_tags}]
        update_data["attributes"].append({"key": "status", "value": "updated"})

        revision = original_story["revision"]
        for invalid, status in (({"revision": revision - 1}, 409), ({"misp_auto_update": True}, 403)):
            response = client.post(f"{self.base_uri}/stories", json=update_data | invalid, headers=api_header)
            assert response.status_code == status
            assert NewsItem.get(cleanup_news_item["id"]) is None
            assert Story.get(story_1_id).revision == revision

        update_data["revision"] = revision
        response = client.post(
            f"{self.base_uri}/stories",
            json=update_data,
            headers=api_header,
        )
        assert response.status_code == 200
        result = response.get_json()
        assert result.get("message") == "Story updated successfully"
        assert result.get("id") == story_1_id

        response = client.get(f"{self.base_uri}/stories", headers=api_header, query_string={"story_id": story_1_id})
        assert response.status_code == 200
        updated_story = response.get_json()[0]
        assert updated_story.get("title") == update_data["title"]
        assert updated_story.get("id") == story_1_id

        updated_news_items = updated_story.get("news_items", [])
        assert len(updated_news_items) == 2, f"Expected 2 news items, but got {len(updated_news_items)}"

        for new_item in update_data["news_items"]:
            assert any(item.get("id") == new_item["id"] for item in updated_news_items), (
                f"News item {new_item['id']} was not found in the updated story."
            )

        attributes_in_story = updated_story.get("attributes", {})
        assert "status" in attributes_in_story, "Updated attribute key 'status' not found in the story."
        assert attributes_in_story["status"].get("value") == "updated", (
            f"Expected 'updated' but got '{attributes_in_story['status'].get('value')}'"
        )
        assert _tag_names(updated_story.get("tags", {})) == _tag_names(expected_tags)

        deletion = {"id": story_1_id, "news_items_to_delete": [cleanup_news_item["id"]]}
        assert client.post(f"{self.base_uri}/stories", json=deletion, headers=api_header).status_code == 200
        assert NewsItem.get(cleanup_news_item["id"]) is None
        assert client.post(f"{self.base_uri}/stories", json=deletion, headers=api_header).status_code == 200
        deletion["news_items_to_delete"] = [Story.get(stories[1]).news_items[0].id]
        assert client.post(f"{self.base_uri}/stories", json=deletion, headers=api_header).status_code == 409

    def test_rt_ticket_import_keeps_attachments_distinct_across_updates(self, client, api_header, session):
        from core.model.osint_source import OSINTSource
        from core.model.story import Story

        source = OSINTSource(name="RT tickets", description="", type="RT_COLLECTOR", enabled=False)
        session.add(source)
        session.commit()
        article = {"osint_source_id": source.id, "title": "attachment", "link": "https://rt.example/Ticket/Display.html?id=7"}
        first = article | {"content": "Message", "attributes": [{"key": "rt_attachment_id", "value": "11"}]}
        second = article | {"content": "Reply", "attributes": [{"key": "rt_attachment_id", "value": "12"}]}
        ticket = {
            "id": str(uuid.uuid4()),
            "title": "Ticket",
            "news_items": [article | {"content": "Message"}, article | {"content": "Reply"}],
        }
        endpoint = f"{self.base_uri}/stories"
        assert client.post(endpoint, json=ticket, headers=api_header).status_code == 200
        story = Story.get(ticket["id"])
        original = {item.content: item.id for item in story.news_items}
        assert original.keys() == {"Message", "Reply"}

        ticket["news_items"] = [first, second]
        assert client.post(endpoint, json=ticket, headers=api_header).status_code == 200
        assert {item.content: item.id for item in story.news_items} == original

        third = article | {"content": "Reply", "attributes": [{"key": "rt_attachment_id", "value": "13"}]}
        ticket["news_items"] = [second, first | {"content": "Edited"}, third]
        for _ in range(2):
            assert client.post(endpoint, json=ticket, headers=api_header).status_code == 200
            assert len(story.news_items) == 3
            by_id = {item.id: item.content for item in story.news_items}
            assert by_id[original["Message"]] == "Edited"
            assert by_id[original["Reply"]] == "Reply"

    def test_story_import_matches_by_hash_and_preserves_newer_source_changes(self, client, api_header, session):
        from core.model.news_item import NewsItem
        from core.model.news_item_attribute import NewsItemAttribute
        from core.model.story import Story
        from tests.application.support.builders import build_news_item_payload, create_osint_source

        source = create_osint_source(rank=0)
        first = build_news_item_payload(source.id)
        second = build_news_item_payload(source.id) | {"link": ""}
        incoming = {"id": str(uuid.uuid4()), "title": "Source story", "news_items": [first, second]}
        endpoint = f"{self.base_uri}/stories"
        assert client.post(endpoint, json=incoming, headers=api_header).status_code == 200
        story = Story.get(incoming["id"])
        revision = story.revision
        article = NewsItem.get(first["id"])
        article.review = "Keep this review"
        story.upsert_attribute(NewsItemAttribute("SUMMARY_BOT", "completed"))
        session.commit()

        corrected = first | {"id": second["id"], "title": "Correction", "content": "Updated text"}
        update = {"id": story.id, "revision": revision, "news_items": [corrected]}
        assert client.post(endpoint, json=update, headers=api_header).status_code == 200
        assert story.revision == revision + 1
        assert story.find_attribute_by_key("SUMMARY_BOT") is None
        assert NewsItem.get(second["id"]).content == second["content"]
        assert (article.title, article.content, article.review) == ("Correction", "Updated text", "Keep this review")

        story.upsert_attribute(NewsItemAttribute("SUMMARY_BOT", "completed-again"))
        session.commit()
        latest = article.published + timedelta(hours=2)
        update = {"id": story.id, "news_items": [corrected | {"published": latest.isoformat()}], "attributes": {}}
        assert client.post(endpoint, json=update, headers=api_header).status_code == 200
        assert article.published == latest
        assert story.find_attribute_by_key("SUMMARY_BOT").value == "completed-again"

        distinct = second | {"id": str(uuid.uuid4()), "content": "Another article with the same headline"}
        update = {"id": story.id, "news_items": [distinct], "attributes": {"SUMMARY_BOT": "stale"}}
        assert client.post(endpoint, json=update, headers=api_header).status_code == 200
        assert {item.id for item in story.news_items} == {first["id"], second["id"], distinct["id"]}
        assert story.find_attribute_by_key("SUMMARY_BOT") is None

        stale = first | {"published": (latest - timedelta(hours=1)).isoformat()}
        response = client.post(endpoint, json={"id": story.id, "news_items": [stale]}, headers=api_header)
        assert response.status_code == 409
        assert response.json["error"] == "A newer article is already stored."

    def test_worker_story_update_including_existing_news_items(
        self, client, stories, cleanup_news_item_2, cleanup_story_update_data, api_header
    ):
        story_1_id = stories[0]
        response = client.get(
            f"{self.base_uri}/stories",
            headers=api_header,
            query_string={"story_id": story_1_id},
        )
        assert response.status_code == 200
        original_story = response.get_json()[0]
        original_news_items = original_story.get("news_items", [])
        expected_tags = [{"name": "tag1", "tag_type": "misc"}, {"name": "tag2", "tag_type": "misc"}]
        new_news_item = {**cleanup_news_item_2, "tags": expected_tags}

        update_data = cleanup_story_update_data.copy()
        update_data["id"] = story_1_id
        update_data["news_items"] = [*original_news_items, new_news_item]

        response = client.post(
            f"{self.base_uri}/stories",
            json=update_data,
            headers=api_header,
        )
        result = response.get_json()

        assert response.status_code == 200
        assert result.get("message") == "Story updated successfully"
        assert result.get("id") == story_1_id

        response = client.get(
            f"{self.base_uri}/stories",
            headers=api_header,
            query_string={"story_id": story_1_id},
        )

        assert response.status_code == 200
        assert response.get_json()[0].get("title") == update_data["title"]
        assert len(response.get_json()[0].get("news_items", [])) == len(update_data["news_items"])
        assert _tag_names(response.get_json()[0].get("tags", {})) == _tag_names(expected_tags)

    def test_worker_story_update_with_conflict(self, client, stories, news_items, cleanup_story_update_data, api_header):
        story_2_id = stories[1]

        response = client.get(
            f"{self.base_uri}/stories",
            headers=api_header,
            query_string={"story_id": story_2_id},
        )
        assert response.status_code == 200
        original_story = response.get_json()[0]
        original_news_items = original_story.get("news_items", [])

        updated_news_items = original_news_items.copy()
        updated_news_items.append(news_items[0])

        update_data = cleanup_story_update_data.copy()
        update_data["id"] = story_2_id
        update_data["news_items"] = updated_news_items

        response = client.post(
            f"{self.base_uri}/stories",
            json=update_data,
            headers=api_header,
        )
        result = response.get_json()
        assert response.status_code == 409
        assert "conflicts_number" in result.get("error")

        response = client.get(
            f"{self.base_uri}/stories",
            headers=api_header,
            query_string={"story_id": story_2_id},
        )
        assert response.status_code == 200
        updated_story = response.get_json()[0]

        assert updated_story.get("title") == original_story["title"]
        assert len(updated_story.get("news_items", [])) == len(original_story.get("news_items", []))

    def test_worker_create_full_story(self, client, full_story: list[dict], api_header):
        response = client.post(
            f"{self.base_uri}/stories",
            json=full_story[0],
            headers=api_header,
        )

        assert response.status_code == 200
        result = response.get_json()
        new_story_id = result.get("story_id", "t<story_id>")
        assert result.get("message") == "Story added successfully"
        assert result.get("news_item_ids")[0] == full_story[0].get("news_items", [])[0].get("id", "<news_item_id>")
        assert new_story_id == full_story[0].get("id")

        response = client.get(
            f"{self.base_uri}/stories",
            headers=api_header,
            query_string={"story_id": new_story_id},
        )
        assert response.status_code == 200
        story = response.get_json()[0]
        assert story.get("id") == new_story_id
        assert story.get("title") == full_story[0].get("title")
        assert len(story.get("news_items", [])) == len(full_story[0].get("news_items", []))
        assert _tag_names(story.get("tags", [])) == _expected_story_tag_names(full_story[0])
        for news_item in story.get("news_items", []):
            expected_item = next(item for item in full_story[0].get("news_items", []) if item["id"] == news_item["id"])
            assert _tag_names(news_item.get("tags", [])) == _tag_names(expected_item.get("tags", []))
        assert len(story.get("attributes", {})) == len(full_story[0].get("attributes", [])) + 1  # TLP is automatically added

    def test_worker_post_to_misp_endpoint(self, client, story_payload_factory, api_header):
        """MISP retains the producer hash even when a linkless article changes."""
        event = story_payload_factory(index=0)
        event["attributes"]["SUMMARY_BOT"] = "completed"
        story_id = event["id"]
        first = event["news_items"][0]
        first["link"] = ""
        endpoint = f"{self.base_uri}/misp/stories"
        response = client.post(endpoint, json=[event], headers=api_header)
        assert response.status_code == 200
        result = response.get_json()
        assert result.get("message") == "Stories added or updated successfully"
        assert result.get("details").get("story_ids")[0] == story_id
        created = client.get(f"{self.base_uri}/stories", headers=api_header, query_string={"story_id": story_id})
        assert "SUMMARY_BOT" not in created.json[0]["attributes"]

        second = first | {"id": str(uuid.uuid4()), "hash": "b" * 64, "content": "Another article"}
        event["news_items"] = [first | {"content": "Correction"}, second]
        assert client.post(endpoint, json=[event], headers=api_header).status_code == 200
        assert client.post(endpoint, json=[event], headers=api_header).status_code == 200
        invalid = event | {"news_items": [first | {"hash": "invalid"}]}
        assert client.post(endpoint, json=[invalid], headers=api_header).status_code == 400

        response = client.get(
            f"{self.base_uri}/stories",
            headers=api_header,
            query_string={"story_id": story_id},
        )
        assert response.status_code == 200
        story = response.get_json()[0]
        assert story.get("id") == story_id
        assert story.get("title") == event.get("title")
        assert _tag_names(story.get("tags", [])) == _expected_story_tag_names(event)
        assert {item["id"]: (item["hash"], item["content"]) for item in story["news_items"]} == {
            item["id"]: (item["hash"], item["content"]) for item in event["news_items"]
        }
        for news_item in story["news_items"]:
            assert _tag_names(news_item["tags"]) == _tag_names(first["tags"])
        assert "SUMMARY_BOT" not in story["attributes"]
        assert len(story["attributes"]) == len(event["attributes"])  # TLP replaces the imported bot marker.

    def test_worker_put_tags(self, client, stories, api_header, monkeypatch):
        story_1_id = stories[0]
        tags = ["tag3", "tag4"]
        refreshed = []
        monkeypatch.setattr("core.service.news_item.refresh_misp_auto_update_jobs", refreshed.append)
        story_response = client.get(f"{self.base_uri}/stories", headers=api_header, query_string={"story_id": story_1_id})
        news_item_id = story_response.get_json()[0]["news_items"][0]["id"]

        response = client.put(f"{self.base_uri}/tags", json={news_item_id: tags}, headers=api_header)

        assert response.status_code == 200
        assert response.get_json().get("message") == "Tags updated"

        updated_story_response = client.get(f"{self.base_uri}/stories", headers=api_header, query_string={"story_id": story_1_id})
        assert updated_story_response.status_code == 200

        updated_story = updated_story_response.get_json()[0]
        updated_news_item = next(news_item for news_item in updated_story.get("news_items", []) if news_item["id"] == news_item_id)

        updated_tags = updated_news_item.get("tags", [])
        assert [tag.get("name") for tag in updated_tags] == tags
        assert all(tag.get("tag_type") == "misc" for tag in updated_tags)
        assert refreshed == [[story_1_id]]

        revision = updated_story["revision"]
        response = client.put(f"{self.base_uri}/tags?replace=false", json={news_item_id: {"Microsoft": "ORG"}}, headers=api_header)
        assert response.status_code == 200
        appended = client.get(f"{self.base_uri}/stories", headers=api_header, query_string={"story_id": story_1_id}).json[0]
        item = next(item for item in appended["news_items"] if item["id"] == news_item_id)
        assert {tag["name"]: tag["tag_type"] for tag in item["tags"]} == {"tag3": "misc", "tag4": "misc", "Microsoft": "ORG"}
        assert appended["revision"] == revision + 1

    def test_worker_put_tags_invalid_cases(self, client, stories, api_header):
        story_1_id = stories[0]
        story_response = client.get(f"{self.base_uri}/stories", headers=api_header, query_string={"story_id": story_1_id})
        news_item_id = story_response.get_json()[0]["news_items"][0]["id"]

        # Empty list
        response = client.put(f"{self.base_uri}/tags", json={news_item_id: []}, headers=api_header)
        assert response.status_code == 207
        assert "errors" in response.get_json()

        # Tags not a list
        response = client.put(f"{self.base_uri}/tags", json={news_item_id: "notalist"}, headers=api_header)
        assert response.status_code == 207
        assert "message" in response.get_json()

        response = client.put(f"{self.base_uri}/tags", json={news_item_id: ["x" * 256]}, headers=api_header)
        assert response.status_code == 207
        assert "errors" in response.get_json()

        # Missing news item id
        response = client.put(f"{self.base_uri}/tags", json={"not_a_news_item_id": ["tag1"]}, headers=api_header)
        assert response.status_code == 207
        assert "errors" in response.get_json()

        # Tags list contains non-string elements
        response = client.put(f"{self.base_uri}/tags", json={news_item_id: [123, None]}, headers=api_header)
        assert response.status_code == 207
        assert "errors" in response.get_json()

        # News item ID is not a string
        response = client.put(f"{self.base_uri}/tags", json={123: ["tag1"]}, headers=api_header)
        assert response.status_code == 207
        assert "errors" in response.get_json()

        # Payload is not a dict
        response = client.put(f"{self.base_uri}/tags", json=["not", "a", "dict"], headers=api_header)
        assert response.status_code == 400
        assert "error" in response.get_json()

        # Empty payload
        response = client.put(f"{self.base_uri}/tags", json={}, headers=api_header)
        assert response.status_code == 400
        assert "error" in response.get_json()

        response = client.put(f"{self.base_uri}/tags?replace=invalid", json={news_item_id: ["tag1"]}, headers=api_header)
        assert response.status_code == 400

    def test_worker_story_roundtrip_preserves_news_item_tag_distribution(self, client, full_story_with_multiple_items_id, api_header):
        story_id, _ = full_story_with_multiple_items_id
        response = client.get(f"{self.base_uri}/stories", headers=api_header, query_string={"story_id": story_id})
        assert response.status_code == 200
        story = response.get_json()[0]
        news_items = story["news_items"]
        assert len(news_items) == 2

        first_item_id = news_items[0]["id"]
        second_item_id = news_items[1]["id"]
        tag_payload = {
            first_item_id: [{"name": "roundtrip-first", "tag_type": "specific"}],
            second_item_id: [{"name": "roundtrip-second", "tag_type": "specific"}],
        }
        response = client.put(f"{self.base_uri}/tags", json=tag_payload, headers=api_header)
        assert response.status_code == 200

        response = client.get(f"{self.base_uri}/stories", headers=api_header, query_string={"story_id": story_id})
        assert response.status_code == 200
        roundtrip_payload = response.get_json()[0]
        response = client.post(f"{self.base_uri}/stories", json=roundtrip_payload, headers=api_header)
        assert response.status_code == 200

        response = client.get(f"{self.base_uri}/stories", headers=api_header, query_string={"story_id": story_id})
        assert response.status_code == 200
        updated_story = response.get_json()[0]
        updated_tags = {item["id"]: {tag["name"] for tag in item["tags"]} for item in updated_story["news_items"]}

        assert updated_tags[first_item_id] == {"roundtrip-first"}
        assert updated_tags[second_item_id] == {"roundtrip-second"}

    def test_worker_get_tags(self, client, api_header, stories):
        from core.model.news_item_tag import NewsItemTag
        from core.model.story import Story

        expected_tags = {f"worker-tag-{index}" for index in range(5)}
        clear_result, clear_status = NewsItemTag.delete_all()
        assert clear_status == 200, clear_result

        story = Story.get(stories[0])
        assert story is not None
        update_result, update_status = story.news_items[0].set_tags(sorted(expected_tags))
        assert update_status == 200, update_result

        response = client.get(f"{self.base_uri}/tags", headers=api_header)

        assert response.status_code == 200
        assert isinstance(response.get_json(), dict)
        assert set(response.get_json()) == expected_tags


class TestWorkerTaskResults:
    base_uri = "/api/tasks"

    @pytest.mark.parametrize(
        ("payload", "expected_error"),
        [
            ({"status": "SUCCESS", "result": {"message": "ok", "retryable": False}}, "id"),
            ({"id": "task-1", "result": {"message": "ok", "retryable": False}}, "status"),
            ({"id": 123, "status": "SUCCESS", "result": {"message": "ok", "retryable": False}}, "id"),
            ({"id": "task-1", "status": 123, "result": {"message": "ok", "retryable": False}}, "status"),
            ({"id": "task-1", "status": "SUCCESS"}, "result"),
            ({"id": "task-1", "status": "SUCCESS", "kwargs": {}}, "result"),
            ({"id": "task-1", "status": "SUCCESS", "result": {"retryable": False}}, "message"),
        ],
    )
    def test_worker_task_results_rejects_missing_or_invalid_required_fields(self, client, api_header, payload, expected_error):
        response = client.post(self.base_uri, json=payload, headers=api_header)

        assert response.status_code == 400
        assert expected_error in response.get_json()["error"]

    def test_worker_task_results_rejects_invalid_task_field(self, client, api_header):
        response = client.post(
            self.base_uri,
            json={"id": "task-1", "task": ["bad"], "result": {"message": "ok", "retryable": False}, "status": "SUCCESS"},
            headers=api_header,
        )

        assert response.status_code == 400
        assert "task" in response.get_json()["error"]

    def test_worker_task_results_updates_product_render(self, client, api_header, auth_header, app, cleanup_product):
        from core.managers.db_manager import db
        from core.model.product import Product
        from core.model.task import Task

        product_id = str(uuid.uuid7())
        task_id = f"presenter-job-{uuid.uuid4().hex}"
        render_result = "YmFzZTY0"

        with app.app_context():
            product = Product.add({**cleanup_product, "id": product_id})
            render_revision = product.to_worker_dict()["render_revision"]

        payload = {
            "id": task_id,
            "task": "presenter_task",
            "result": {
                "message": "ok",
                "retryable": False,
                "data": {"product_id": product_id, "render_result": render_result, "render_revision": render_revision},
            },
            "status": "SUCCESS",
        }

        try:
            response = client.post(self.base_uri, json=payload, headers=api_header)

            assert response.status_code == 200
            with app.app_context():
                product = Product.get(product_id)
                assert product is not None
                assert product.render_result == render_result

            # The render lives on the Product, whose endpoints hide restricted renders; task history never returns it.
            expected_data = {"product_id": product_id, "render_revision": render_revision}
            assert response.get_json()["result"]["data"] == expected_data
            task_response = client.get(f"{self.base_uri}/{task_id}", headers=auth_header)
            assert task_response.status_code == 200
            assert task_response.get_json()["result"]["data"] == expected_data
            with app.app_context():
                task = Task.get(task_id)
                assert task is not None
                assert render_result not in (task.result or "")
                # Results stored before renders were dropped on write still hide them on read.
                task.result = json.dumps({**payload["result"], "data": {**expected_data, "render_result": render_result}})
                db.session.commit()
            assert client.get(f"{self.base_uri}/{task_id}", headers=auth_header).get_json()["result"]["data"] == expected_data
        finally:
            with app.app_context():
                if Task.get(task_id):
                    Task.delete(task_id)
                if Product.get(product_id):
                    Product.delete(product_id)

    def test_worker_task_results_only_apply_to_matching_product_revision(self, client, api_header, app, cleanup_product):
        from core.managers.db_manager import db
        from core.model.product import Product
        from core.model.task import Task

        product_id = str(uuid.uuid7())
        task_id = f"presenter-job-{uuid.uuid4().hex}"

        with app.app_context():
            product = Product.add({**cleanup_product, "id": product_id})
            stale_revision = product.to_worker_dict()["render_revision"]
            product.title = "Updated while rendering"
            db.session.commit()

        payload = {
            "id": task_id,
            "task": "presenter_task",
            "result": {
                "message": "ok",
                "retryable": False,
                "data": {"product_id": product_id, "render_result": "YmFzZTY0", "render_revision": stale_revision},
            },
            "status": "SUCCESS",
        }

        try:
            response = client.post(self.base_uri, json=payload, headers=api_header)

            assert response.status_code == 200
            with app.app_context():
                product = Product.get(product_id)
                assert product is not None
                assert product.render_result is None
                assert product.last_rendered is None
        finally:
            with app.app_context():
                if Task.get(task_id):
                    Task.delete(task_id)
                if Product.get(product_id):
                    Product.delete(product_id)

    def test_worker_presenter_failure_is_reported_until_next_render(self, client, api_header, auth_header, app, cleanup_product, monkeypatch):
        from core.managers import queue_manager
        from core.managers.db_manager import db
        from core.model.product import Product
        from core.model.report_item import ReportItem
        from core.model.task import Task

        product_id = str(uuid.uuid7())
        failed_task_id = f"presenter_task_{product_id}_1"
        user_id = str(uuid.uuid4())
        publish = Mock(return_value=True)
        monkeypatch.setattr("core.service.task.realtime_publisher.product_rendered", publish)
        monkeypatch.setattr(queue_manager.queue_manager, "enqueue_task", Mock(return_value=Mock()))
        detail_url = f"/api/publish/products/{product_id}"

        with app.app_context():
            report = ReportItem(title="Render failure report", report_item_type_id=None)
            db.session.add(report)
            product = Product.add({**cleanup_product, "id": product_id})
            product.update_render("b2xkIHJlbmRlcg==")
            report_id = report.id

        failure = {
            "id": failed_task_id,
            "task": "presenter_task",
            "user_id": user_id,
            "worker_id": product_id,
            "result": {"message": "Template error: secret detail", "reason": "presenter_empty_result", "retryable": False},
            "status": "FAILURE",
        }

        try:
            assert client.post(self.base_uri, json=failure, headers=api_header).status_code == 200
            publish.assert_called_once_with(product_id, user_id, "failed")
            # Templates may need a report, so a failure without linked reports is not reported.
            assert client.get(detail_url, headers=auth_header).get_json()["render_error"] is None

            with app.app_context():
                product = Product.get(product_id)
                product.report_items = [ReportItem.get(report_id)]
                db.session.commit()
            detail = client.get(detail_url, headers=auth_header).get_json()
            # The previous render stays available next to the static failure message.
            assert detail["render_result"] == "b2xkIHJlbmRlcg=="
            assert detail["render_error"] == Product.RENDER_FAILED_MESSAGE

            # Saving queues a new render, so its response drops the error; later reads keep it until a new result arrives.
            update = {"title": "Updated product", "product_type_id": cleanup_product["product_type_id"], "report_items": [report_id]}
            response = client.put(detail_url, json=update, headers=auth_header)
            assert response.status_code == 200
            assert response.get_json()["product"]["render_error"] is None
            assert client.get(detail_url, headers=auth_header).get_json()["render_error"] == Product.RENDER_FAILED_MESSAGE
            # Without a queued render, the failure still applies.
            with monkeypatch.context() as failed_enqueue:
                failed_enqueue.setattr(queue_manager.queue_manager, "enqueue_task", Mock(return_value=None))
                response = client.put(detail_url, json=update, headers=auth_header)
            assert response.get_json()["product"]["render_error"] == Product.RENDER_FAILED_MESSAGE
            with app.app_context():
                render_revision = Product.get(product_id).to_worker_dict()["render_revision"]

            success = {
                **failure,
                "id": f"presenter_task_{product_id}",
                "result": {
                    "message": "ok",
                    "retryable": False,
                    "data": {"product_id": product_id, "render_result": "bmV3IHJlbmRlcg==", "render_revision": render_revision},
                },
                "status": "SUCCESS",
            }
            assert client.post(self.base_uri, json=success, headers=api_header).status_code == 200
            detail = client.get(detail_url, headers=auth_header).get_json()
            assert detail["render_result"] == "bmV3IHJlbmRlcg=="
            assert detail["render_error"] is None
        finally:
            with app.app_context():
                for task_id in (failed_task_id, f"presenter_task_{product_id}"):
                    if Task.get(task_id):
                        Task.delete(task_id)
                if Product.get(product_id):
                    Product.delete(product_id)
                if ReportItem.get(report_id):
                    ReportItem.delete(report_id)

    def test_worker_task_results_apply_bot_tags(self, client, stories, auth_header, api_header, app, wordlist_bot_result, monkeypatch):
        from core.model.task import Task

        refreshed = []
        monkeypatch.setattr("core.service.task.refresh_misp_auto_update_jobs", refreshed.append)
        task_id = f"cron-bot-wordlist-{uuid.uuid4().hex}"
        payload = {
            "id": task_id,
            "task": f"bot_{wordlist_bot_result['worker_id']}",
            "worker_id": wordlist_bot_result["worker_id"],
            "worker_type": wordlist_bot_result["worker_type"],
            "result": wordlist_bot_result["result"],
            "status": "SUCCESS",
        }

        try:
            response = client.post(self.base_uri, json=payload, headers=api_header)

            assert response.status_code == 200
            assert refreshed == [set(stories)]

            for story_id in stories:
                story_response = client.get(f"/api/assess/story/{story_id}", headers=auth_header)
                assert story_response.status_code == 200

                story_data = story_response.get_json()
                structured_tags = {tag["name"]: tag["tag_type"] for tag in story_data.get("tags", [])}
                expected_tags = {}
                for news_item in story_data.get("news_items", []):
                    expected_tags |= wordlist_bot_result["result"]["data"]["result"].get(news_item["id"], {})

                assert structured_tags == expected_tags
                attr_by_key = {attribute.get("key"): attribute.get("value") for attribute in story_data.get("attributes", [])}
                assert attr_by_key["WORDLIST_BOT"].startswith(f"worker_id={wordlist_bot_result['worker_id']}")
        finally:
            with app.app_context():
                if Task.get(task_id):
                    Task.delete(task_id)

    def test_task_submission_accepts_task_id_alias(self, client, api_header, app):
        from core.model.task import Task

        task_id = f"alias-task-{uuid.uuid4().hex}"
        payload = {
            "task_id": task_id,
            "task": "collector_task",
            "result": {"message": "ok", "retryable": False, "data": {"source_id": "source-1"}},
            "status": "SUCCESS",
        }

        try:
            response = client.post(self.base_uri, json=payload, headers=api_header)
            assert response.status_code == 200
            assert response.get_json()["job_id"] == task_id
        finally:
            with app.app_context():
                if Task.get(task_id):
                    Task.delete(task_id)

    def test_task_submission_persists_user_id(self, client, api_header, app):
        from core.model.task import Task

        task_id = f"user-task-{uuid.uuid4().hex}"
        payload = {
            "id": task_id,
            "task": "collector_task",
            "user_id": "user-123",
            "worker_id": "source-1",
            "worker_type": "rss_collector",
            "result": {"message": "ok", "retryable": False, "data": {"source_id": "source-1"}},
            "status": "SUCCESS",
        }

        try:
            response = client.post(self.base_uri, json=payload, headers=api_header)
            assert response.status_code == 200
            assert response.get_json()["user_id"] == "user-123"

            with app.app_context():
                stored = Task.get(task_id)
                assert stored is not None
                assert stored.user_id == "user-123"
        finally:
            with app.app_context():
                if Task.get(task_id):
                    Task.delete(task_id)

    def test_gather_word_list_success_result_replays_with_canonical_result_data(self, client, api_header, app, monkeypatch):
        from core.model.task import Task
        from core.model.word_list import WordList

        task_id = f"gather-word-list-{uuid.uuid4().hex}"
        update_word_list = Mock(return_value=None)
        monkeypatch.setattr(WordList, "update_word_list", update_word_list)

        payload = {
            "id": task_id,
            "task": "gather_word_list",
            "worker_id": "word-list-1",
            "worker_type": "gather_word_list",
            "result": {
                "message": "Successfully updated wordlist",
                "reason": None,
                "retryable": False,
                "data": {
                    "word_list_id": "word-list-1",
                    "content": "alpha,beta",
                    "content_type": "text/csv",
                },
            },
            "status": "SUCCESS",
        }

        try:
            response = client.post(self.base_uri, json=payload, headers=api_header)

            assert response.status_code == 200
            update_word_list.assert_called_once_with(
                word_list_id="word-list-1",
                content="alpha,beta",
                content_type="text/csv",
            )
            assert "message" not in response.get_json()["result"]["data"]
        finally:
            with app.app_context():
                if Task.get(task_id):
                    Task.delete(task_id)

    def test_tasks_get_returns_strict_canonical_rows_only(self, client, api_header, app):
        from core.model.task import Task

        task_id = f"strict-task-{uuid.uuid4().hex}"
        payload = {
            "id": task_id,
            "task": "collector_task",
            "worker_id": "source-1",
            "worker_type": "rss_collector",
            "result": {
                "message": "Collected 1 item",
                "reason": None,
                "retryable": False,
                "data": {"source_id": "source-1"},
            },
            "status": "SUCCESS",
        }

        try:
            create_response = client.post(self.base_uri, json=payload, headers=api_header)
            assert create_response.status_code == 200

            history_response = client.get(self.base_uri, headers=api_header)
            assert history_response.status_code == 200

            history = history_response.get_json()
            task_row = next(item for item in history["items"] if item["job_id"] == task_id)
            assert task_row["result"] == payload["result"]

            detail_response = client.get(f"{self.base_uri}/{task_id}", headers=api_header)
            assert detail_response.status_code == 200
            assert detail_response.get_json()["result"] == payload["result"]
        finally:
            with app.app_context():
                if Task.get(task_id):
                    Task.delete(task_id)

    @pytest.mark.parametrize(
        ("status", "result_message"),
        [
            ("FAILURE", "Error: feed retrieval failed"),
        ],
    )
    def test_collector_non_success_result_invalidates_only_osint_source_cache(
        self, client, api_header, app, monkeypatch, status, result_message
    ):
        import fakeredis

        from core.model.task import Task
        from core.service import cache_invalidation as cache_invalidation_module

        source_id = f"source-{uuid.uuid4().hex}"
        task_id = f"collect_rss_collector_{source_id}"
        redis_client = fakeredis.FakeRedis(decode_responses=True)
        cached_keys = {
            "taranis_frontend:user:alice:model:osint_source:list:default",
            f"taranis_frontend:user:alice:model:osint_source:detail:{source_id}",
            "taranis_frontend:user:alice:model:osint_source:detail:other-source",
            f"taranis_frontend:user:alice:model:task:detail:{task_id}",
            "taranis_frontend:user:alice:model:job:list:default",
            "taranis_frontend:user:alice:model:task_history_response:detail:singleton",
            "taranis_frontend:user:alice:model:admin_menu_badges:detail:singleton",
            "taranis_frontend:user:alice:model:active_job:list:default",
            "taranis_frontend:user:alice:model:failed_job:list:default",
            "taranis_frontend:user:alice:model:queue_status:list:default",
            "taranis_frontend:user:alice:model:worker_stats:detail:singleton",
            "taranis_frontend:user:alice:model:story:list:default",
        }
        redis_client.mset(dict.fromkeys(cached_keys, "1"))

        service = cache_invalidation_module.FrontendCacheInvalidationService()
        service._client = redis_client
        monkeypatch.setattr(cache_invalidation_module, "cache_invalidation_service", service)
        monkeypatch.setattr(cache_invalidation_module.Config, "CACHE_ENABLED", True)
        monkeypatch.setattr(cache_invalidation_module.Config, "CACHE_KEY_PREFIX", "taranis_frontend")

        payload = {
            "id": task_id,
            "task": "collector_task",
            "worker_id": source_id,
            "worker_type": "rss_collector",
            "result": {
                "message": result_message,
                "reason": "collection_failed" if status == "FAILURE" else None,
                "retryable": False,
                "data": {"source_id": source_id},
            },
            "status": status,
        }

        try:
            response = client.post(self.base_uri, json=payload, headers=api_header)

            assert response.status_code == 200
            assert response.get_json()["status"] == status
            expected_keys = {
                "taranis_frontend:user:alice:model:osint_source:detail:other-source",
                f"taranis_frontend:user:alice:model:task:detail:{task_id}",
                "taranis_frontend:user:alice:model:job:list:default",
                "taranis_frontend:user:alice:model:task_history_response:detail:singleton",
                "taranis_frontend:user:alice:model:active_job:list:default",
                "taranis_frontend:user:alice:model:failed_job:list:default",
                "taranis_frontend:user:alice:model:queue_status:list:default",
                "taranis_frontend:user:alice:model:worker_stats:detail:singleton",
                "taranis_frontend:user:alice:model:story:list:default",
            }
            assert set(redis_client.scan_iter(match="*")) == expected_keys
        finally:
            with app.app_context():
                if Task.get(task_id):
                    Task.delete(task_id)

    def test_collector_success_result_restores_full_cache_invalidation(self, client, api_header, app, monkeypatch):
        import fakeredis

        from core.model.task import Task
        from core.service import cache_invalidation as cache_invalidation_module

        source_id = f"source-{uuid.uuid4().hex}"
        task_id = f"collect_rss_collector_{source_id}"
        redis_client = fakeredis.FakeRedis(decode_responses=True)
        cached_keys = {
            "taranis_frontend:user:alice:model:osint_source:list:default",
            f"taranis_frontend:user:alice:model:osint_source:detail:{source_id}",
            "taranis_frontend:user:alice:model:osint_source:detail:other-source",
            f"taranis_frontend:user:alice:model:task:detail:{task_id}",
            "taranis_frontend:user:alice:model:job:list:default",
            "taranis_frontend:user:alice:model:task_history_response:detail:singleton",
            "taranis_frontend:user:alice:model:active_job:list:default",
            "taranis_frontend:user:alice:model:failed_job:list:default",
            "taranis_frontend:user:alice:model:queue_status:list:default",
            "taranis_frontend:user:alice:model:worker_stats:detail:singleton",
            "taranis_frontend:user:alice:model:story:list:default",
        }
        redis_client.mset(dict.fromkeys(cached_keys, "1"))

        service = cache_invalidation_module.FrontendCacheInvalidationService()
        service._client = redis_client
        monkeypatch.setattr(cache_invalidation_module, "cache_invalidation_service", service)
        monkeypatch.setattr(cache_invalidation_module.Config, "CACHE_ENABLED", True)
        monkeypatch.setattr(cache_invalidation_module.Config, "CACHE_KEY_PREFIX", "taranis_frontend")

        payload = {
            "id": task_id,
            "task": "collector_task",
            "worker_id": source_id,
            "worker_type": "rss_collector",
            "result": {
                "message": "Collected 3 new items",
                "retryable": False,
                "data": {"source_id": source_id},
            },
            "status": "SUCCESS",
        }

        try:
            response = client.post(self.base_uri, json=payload, headers=api_header)

            assert response.status_code == 200
            assert response.get_json()["status"] == "SUCCESS"
            assert set(redis_client.scan_iter(match="*")) == set()
        finally:
            with app.app_context():
                if Task.get(task_id):
                    Task.delete(task_id)

    @pytest.mark.parametrize("status, counter", [("NOT_MODIFIED", "successes"), ("WARNING", "warnings")])
    def test_collector_completed_updates_last_success_and_task_statistics(self, client, api_header, app, fake_source, status, counter):
        from core.model.osint_source import CollectorHTTPState
        from core.model.task import Task

        source_id = fake_source
        task_id = f"collect_rss_collector_{source_id}"
        validators = {
            "url": "https://example.com/feed",
            "etag": 'W/"opaque-etag"',
            "last_modified": "Tue, 11 Aug 2026 09:07:03 GMT",
        }
        payload = {
            "id": task_id,
            "task": "collector_task",
            "worker_id": source_id,
            "worker_type": "rss_collector",
            "result": {
                "message": "No changes: feed was not modified",
                "reason": "collector_not_modified",
                "retryable": False,
                "data": {"source_id": source_id, "http_validators": validators},
            },
            "status": status,
        }

        try:
            response = client.post(self.base_uri.replace("/worker", "/tasks"), json=payload, headers=api_header)
            assert response.status_code == 200

            with app.app_context():
                stored = Task.get(task_id)
                assert stored is not None
                assert stored.status == status
                assert stored.last_run is not None
                assert stored.last_success is not None
                state = CollectorHTTPState.query.get(source_id)
                assert state is not None
                assert state.to_worker_dict() == validators

            source_response = client.get(f"/api/worker/osint-sources/{source_id}", headers=api_header)
            assert source_response.status_code == 200
            assert source_response.get_json()["http_validators"] == validators

            history_response = client.get("/api/tasks", headers=api_header)
            assert history_response.status_code == 200

            history = history_response.get_json()
            collector_stats = history["task_stats"]["rss_collector"]
            assert collector_stats[counter] >= 1
            assert collector_stats["total"] >= collector_stats[counter]
            assert history["totals"][counter] >= 1
        finally:
            with app.app_context():
                if Task.get(task_id):
                    Task.delete(task_id)

    def test_synthetic_cron_collector_failure_updates_source_status_last_run(self, client, api_header, app):
        from core.model.osint_source import OSINTSource
        from core.model.task import Task

        source_id = str(uuid.uuid7())
        source = {
            "id": source_id,
            "name": f"Cron Failure Source {source_id}",
            "description": "Cron failure source",
            "parameters": {"FEED_URL": "https://example.invalid/cron-failure.xml"},
            "type": "rss_collector",
        }
        with app.app_context():
            OSINTSource.add(source)
            persisted_source = OSINTSource.get(source_id)
            assert persisted_source is not None
            cron_task_id = f"cron_osint_source_{persisted_source.id}_1777459628"
        payload = {
            "id": cron_task_id,
            "task": "collector_task",
            "worker_id": source_id,
            "worker_type": "collector_task",
            "result": {
                "message": "Collector worker was killed",
                "reason": "work_horse_killed",
                "retryable": True,
                "data": {"source_id": source_id, "retpid": 456, "ret_val": 9},
            },
            "status": "FAILURE",
        }

        try:
            response = client.post(self.base_uri.replace("/worker", "/tasks"), json=payload, headers=api_header)
            assert response.status_code == 200

            with app.app_context():
                stored = Task.get(cron_task_id)
                assert stored is not None
                assert stored.status == "FAILURE"
                assert stored.last_run is not None
                assert stored.last_success is None

                refreshed_source = OSINTSource.get(source_id)
                assert refreshed_source is not None
                assert refreshed_source.status is not None
                assert refreshed_source.status["job_id"] == cron_task_id
                assert refreshed_source.status["status"] == "FAILURE"
                assert refreshed_source.status["last_run"] is not None
        finally:
            with app.app_context():
                if Task.get(cron_task_id):
                    Task.delete(cron_task_id)
                if OSINTSource.get(source_id):
                    OSINTSource.delete(source_id)

    def test_collector_not_modified_clears_admin_badges_cache_after_failure(self, client, api_header, app, monkeypatch):
        import fakeredis

        from core.model.task import Task
        from core.service import cache_invalidation as cache_invalidation_module

        source_id = f"source-{uuid.uuid4().hex}"
        task_id = f"collect_rss_collector_{source_id}"
        previous_failure_id = f"{task_id}-failed"
        redis_client = fakeredis.FakeRedis(decode_responses=True)
        cached_keys = {
            "taranis_frontend:user:alice:model:admin_menu_badges:detail:singleton",
            f"taranis_frontend:user:alice:model:osint_source:detail:{source_id}",
            "taranis_frontend:user:alice:model:osint_source:detail:other-source",
        }
        redis_client.mset(dict.fromkeys(cached_keys, "1"))

        service = cache_invalidation_module.FrontendCacheInvalidationService()
        service._client = redis_client
        monkeypatch.setattr(cache_invalidation_module, "cache_invalidation_service", service)
        monkeypatch.setattr(cache_invalidation_module.Config, "CACHE_ENABLED", True)
        monkeypatch.setattr(cache_invalidation_module.Config, "CACHE_KEY_PREFIX", "taranis_frontend")

        try:
            with app.app_context():
                Task.add(
                    {
                        "id": previous_failure_id,
                        "task": "collector_task",
                        "worker_id": source_id,
                        "worker_type": "rss_collector",
                        "status": "FAILURE",
                        "result": {"message": "boom", "reason": "collection_failed", "retryable": False, "data": {"source_id": source_id}},
                    }
                )

            response = client.post(
                self.base_uri,
                json={
                    "id": task_id,
                    "task": "collector_task",
                    "worker_id": source_id,
                    "worker_type": "rss_collector",
                    "result": {
                        "message": "No changes: feed was not modified",
                        "reason": "collector_not_modified",
                        "retryable": False,
                        "data": {"source_id": source_id},
                    },
                    "status": "NOT_MODIFIED",
                },
                headers=api_header,
            )

            assert response.status_code == 200
            assert "taranis_frontend:user:alice:model:admin_menu_badges:detail:singleton" not in set(redis_client.scan_iter(match="*"))
        finally:
            with app.app_context():
                if Task.get(task_id):
                    Task.delete(task_id)
                if Task.get(previous_failure_id):
                    Task.delete(previous_failure_id)

    def test_tasks_get_allows_jwt_auth(self, client, auth_header):
        response = client.get(self.base_uri, headers=auth_header)
        assert response.status_code == 200
        payload = response.get_json()
        assert isinstance(payload, dict)
        assert "items" in payload
        assert "task_stats" in payload
        assert "totals" in payload

    def test_tasks_get_allows_api_key_auth(self, client, api_header):
        response = client.get(self.base_uri, headers=api_header)
        assert response.status_code == 200

    def test_tasks_delete_allows_jwt_auth_and_invalidates_worker_status_caches(self, client, auth_header, app, monkeypatch):
        import fakeredis

        from core.model.task import Task
        from core.service import cache_invalidation as cache_invalidation_module

        task_id = f"delete-task-{uuid.uuid4().hex}"
        source_id = f"source-{uuid.uuid4().hex}"
        redis_client = fakeredis.FakeRedis(decode_responses=True)
        cached_keys = {
            "taranis_frontend:user:alice:model:admin_menu_badges:detail:singleton",
            "taranis_frontend:user:alice:model:bot:list:default",
            "taranis_frontend:user:alice:model:osint_source:list:default",
            f"taranis_frontend:user:alice:model:osint_source:detail:{source_id}",
            "taranis_frontend:user:alice:model:osint_source:detail:other-source",
        }
        redis_client.mset(dict.fromkeys(cached_keys, "1"))

        service = cache_invalidation_module.FrontendCacheInvalidationService()
        service._client = redis_client
        monkeypatch.setattr(cache_invalidation_module, "cache_invalidation_service", service)
        monkeypatch.setattr(cache_invalidation_module.Config, "CACHE_ENABLED", True)
        monkeypatch.setattr(cache_invalidation_module.Config, "CACHE_KEY_PREFIX", "taranis_frontend")

        try:
            with app.app_context():
                Task.add(
                    {
                        "id": task_id,
                        "task": "collector_task",
                        "worker_id": source_id,
                        "worker_type": "rss_collector",
                        "result": {"message": "failed", "retryable": False, "data": {"source_id": source_id}},
                        "status": "FAILURE",
                    }
                )

            response = client.delete(f"{self.base_uri}/{task_id}", headers=auth_header)

            assert response.status_code == 200
            with app.app_context():
                assert Task.get(task_id) is None
            assert set(redis_client.scan_iter(match="*")) == {
                "taranis_frontend:user:alice:model:bot:list:default",
                "taranis_frontend:user:alice:model:osint_source:detail:other-source",
            }
        finally:
            with app.app_context():
                if Task.get(task_id):
                    Task.delete(task_id)


class TestConnector:
    base_uri = "/api/worker"

    def test_connector(self, client, stories, api_header):
        import types

        class _StubLogger:
            def warning(self, *_, **__):
                return None

            def debug(self, *_, **__):
                return None

        class _StubBaseMispObject:
            def __init__(self, *_, **__):
                return None

        class _StubMISPEvent:
            def __init__(self, *_, **__):
                return None

        pymisp = types.ModuleType("pymisp")
        pymisp.MISPEvent = _StubMISPEvent

        worker_module = types.ModuleType("worker")
        worker_connectors = types.ModuleType("worker.connectors")
        worker_connectors_definitions = types.ModuleType("worker.connectors.definitions")
        worker_connectors_misp_objects = types.ModuleType("worker.connectors.definitions.misp_objects")
        worker_log = types.ModuleType("worker.log")

        worker_log.logger = _StubLogger()
        worker_connectors_misp_objects.BaseMispObject = _StubBaseMispObject

        sys.modules["pymisp"] = pymisp
        sys.modules["worker"] = worker_module
        sys.modules["worker.connectors"] = worker_connectors
        sys.modules["worker.connectors.definitions"] = worker_connectors_definitions
        sys.modules["worker.connectors.definitions.misp_objects"] = worker_connectors_misp_objects
        sys.modules["worker.log"] = worker_log

        file_path = Path(__file__).resolve().parents[4] / "worker" / "worker" / "connectors" / "base_misp_builder.py"

        spec = importlib.util.spec_from_file_location("base_misp_builder", file_path)
        assert spec is not None and spec.loader is not None

        base_misp_builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(base_misp_builder)

        response = client.get(f"{self.base_uri}/stories", headers=api_header)
        story = response.get_json()[0]
        story_id = story.get("id")

        story["attributes"] = {
            "TLP": {"key": "TLP", "value": "clear"},
            "test": {"key": "test", "value": "test"},
        }
        news_item_id = story["news_items"][0]["id"]
        story.pop("tags", None)
        for news_item in story.get("news_items", []):
            news_item.pop("tags", None)

        client.post(f"{self.base_uri}/stories", json=story, headers=api_header)
        tag_response = client.put(
            f"{self.base_uri}/tags", json={news_item_id: [{"name": "test_tag", "tag_type": "misc"}]}, headers=api_header
        )
        assert tag_response.status_code == 200

        response = client.get(f"{self.base_uri}/stories", headers=api_header, query_string={"story_id": story_id})
        updated_story = response.get_json()[0]

        attribute_list = base_misp_builder.add_attributes_from_story(updated_story)
        object_data = base_misp_builder.get_story_object_dict(updated_story)
        tag_list = object_data.get("tags", [])

        assert attribute_list == [
            '{"key": "TLP", "value": "clear"}',
            '{"key": "test", "value": "test"}',
            f'{{"key": "misp_event_uuid", "value": "{story_id}"}}',
        ], f"Expected attributes {updated_story['attributes']}, but got {attribute_list}"

        assert tag_list == ['{"name": "test_tag", "tag_type": "misc"}'], f"Expected tags {updated_story['tags']}, but got {tag_list}"


class TestOSINTSourceScheduling:
    base_uri = "/api/worker"

    PER_SOURCE = "per-source"
    DEFAULT = "default"
    NONE = "none"

    @pytest.mark.parametrize(
        "row, per_source_proxy_set, default_proxy_set, use_global, expected",
        [
            # Row, per-source, default, use_global, expected result
            (1, False, False, False, NONE),
            (2, True, False, False, PER_SOURCE),
            (3, False, True, False, NONE),
            (4, True, True, False, PER_SOURCE),
            (5, False, False, True, NONE),
            (6, True, False, True, NONE),
            (7, False, True, True, DEFAULT),
            (8, True, True, True, DEFAULT),
        ],
        ids=[f"row-{i}" for i in range(1, 9)],
    )
    def test_proxy_selection_matrix(
        self, app, client, auth_header, api_header, row, per_source_proxy_set, default_proxy_set, use_global, expected
    ):
        """
        Verifies that PROXY_SERVER in the worker payload follows the 2x2x2 matrix:

        - use_global = true  -> PROXY_SERVER should be the default proxy (or empty if not set)
        - use_global = false -> PROXY_SERVER should be the per-source proxy if set; otherwise absent/empty
        """
        per_proxy = "http://per-source:1234"
        default_proxy = "http://default-proxy:9999"
        settings_payload = {
            "settings": {
                "default_collector_proxy": default_proxy if default_proxy_set else "",
                "default_collector_interval": "5 5 * * *",
                "default_tlp_level": "clear",
            }
        }

        response = client.put("/api/settings/settings", json=settings_payload, headers=auth_header)
        assert response.status_code == 200, f"Failed to set settings for row {row}: {response}"

        source_id = "test_id"
        with app.app_context():
            from core.model.osint_source import OSINTSource

            params = {
                "FEED_URL": "https://example.org/feed.xml",
                "USE_GLOBAL_PROXY": "true" if use_global else "false",
            }
            if per_source_proxy_set:
                params["PROXY_SERVER"] = per_proxy

            source_data = {
                "id": source_id,
                "description": f"Matrix test row {row}",
                "name": f"Matrix Test {row}",
                "parameters": params,
                "type": "rss_collector",
            }

            if OSINTSource.get(source_id):
                OSINTSource.delete(source_id)
            OSINTSource.add(source_data)

        try:
            response = client.get(f"{self.base_uri}/osint-sources/{source_id}", headers=api_header)
            assert response.status_code == 200, f"Worker GET failed for row {row}: {response}"
            payload = response.get_json()
            params = payload.get("parameters", {})

            effective_proxy = params.get("PROXY_SERVER", None)

            if expected == self.PER_SOURCE:
                assert effective_proxy == per_proxy, f"Row {row}: expected per-source proxy, got {effective_proxy!r}"
            elif expected == self.DEFAULT:
                assert effective_proxy == default_proxy, f"Row {row}: expected default proxy, got {effective_proxy!r}"
            else:
                assert not effective_proxy, f"Row {row}: expected no proxy, got {effective_proxy!r}"

        finally:
            with app.app_context():
                from core.model.osint_source import OSINTSource

                OSINTSource.delete(source_id)


def _image_capture(color=0, fmt="PNG"):
    buf = BytesIO()
    Image.new("RGB", (2, 3), (0, 0, color)).save(buf, format=fmt)
    return {"source_url": f"https://example.org/{color}", "data": b64encode(buf.getvalue()).decode()}


def test_bad_capture_does_not_interrupt_collection(client, isolated_commits, api_header, caplog):
    from core.model.news_item import NewsItem
    from tests.application.support.builders import build_news_item_payload, create_osint_source

    source = create_osint_source(rank=0)
    first = build_news_item_payload(source.id)
    second = build_news_item_payload(source.id)
    valid = _image_capture()
    png = b64decode(valid["data"])
    # Leave the PNG header intact and truncate the pixel data.
    broken = {
        "source_url": "https://example.org/broken.png?token=private-token",
        "data": b64encode(png[: png.index(b"IDAT") + 5]).decode(),
    }
    first["captured_images"] = [broken, valid]
    response = client.post("/api/worker/news-items", json=[first, second], headers=api_header)
    assert response.status_code == 200
    assert response.json["skipped_images"] == 1
    first_id, second_id = response.json["news_item_ids"]
    assert [image.data for image in NewsItem.get(first_id).attachments] == [png]
    assert NewsItem.get(second_id).link == second["link"]
    assert "https://example.org/broken.png" in caplog.text
    assert "private-token" not in caplog.text


def test_image_captions_share_a_revision_and_preserve_story_publication_date(client, isolated_commits, api_header, auth_header):
    from core.model.bot import Bot
    from core.model.news_item_attachment import NewsItemAttachment
    from core.model.story import Story
    from core.model.task import Task
    from tests.application.support.builders import build_news_item_payload, create_osint_source

    article = build_news_item_payload(create_osint_source(rank=0).id)
    article["published"] = "2020-01-01"
    article["captured_images"] = [_image_capture(), _image_capture(1)]
    response = client.post("/api/worker/news-items", json=[article], headers=api_header)
    assert response.status_code == 200
    story = Story.get(response.json["story_ids"][0])
    created = story.created
    article.pop("published")
    assert client.post("/api/worker/news-items", json=[article], headers=api_header).json["counts"]["unchanged"] == 1
    revision = story.revision
    captions = {image.id: f"Case counts {i}" for i, image in enumerate(story.news_items[0].attachments)}
    updated = story.updated

    bot = Bot(name="Caption bot", type="image2text_bot")
    document = NewsItemAttachment(b"original document", "application/pdf", filename="report.pdf")
    story.news_items[0].attachments.append(document)
    isolated_commits.add(bot)
    isolated_commits.commit()
    stage = {
        "bot_type": bot.type.name,
        "bot_id": bot.id,
        "story_ids": [story.id],
        "result": {"changes": {"image_descriptions": captions}},
    }
    task = {
        "id": str(uuid.uuid4()),
        "task": bot.task_id,
        "status": "SUCCESS",
        "result": {
            "message": "Described image",
            "data": {"result": stage["result"], "bot_stages": [stage], "story_revisions": {story.id: revision}},
        },
    }
    captions[document.id] = "Invalid caption"
    assert client.post("/api/tasks", json=task, headers=api_header).status_code == 400
    assert story.revision == revision and document.description is None
    del captions[document.id]
    response = client.post("/api/tasks", json=task, headers=api_header)
    assert response.status_code == 200
    assert story.created == created and story.updated > updated
    assert story.revision == revision + 2  # Captions and the stage completion marker.
    snapshot = client.get(f"/api/assess/stories/{story.id}/revisions/{revision + 1}", headers=auth_header).json
    files = snapshot["data"]["news_items"][0]["attachments"]
    assert {file["id"]: file["description"] for file in files} == captions | {document.id: None}
    assert files[-1]["filename"] == "report.pdf" and all("data" not in file for file in files)
    download = client.get(f"/api/assess/attachments/{document.id}", headers=auth_header)
    assert download.data == b"original document"
    assert download.headers["Content-Disposition"] == "attachment; filename=report.pdf"
    assert client.get(f"/api/worker/images/{document.id}", headers=api_header).status_code == 404
    worker = client.get("/api/worker/stories", query_string={"story_id": story.id}, headers=api_header)
    assert {image["id"] for image in worker.json[0]["news_items"][0]["images"]} == set(captions)
    missing = {"story_id": story.id, "missing_image_description": True}
    assert client.get("/api/worker/stories", query_string=missing, headers=api_header).status_code == 404
    assert client.get(f"/api/assess/stories/{story.id}", headers=auth_header).json["image_count"] == 2
    saved = Task.get(task["id"])
    assert saved and saved.result and "Case counts" not in saved.result
    assert b"Case counts" not in response.data

    # Older standalone runs stored the same caption in both the output and the stage.
    saved.result = json.dumps(task["result"])
    isolated_commits.commit()
    history = client.get(f"/api/tasks/{saved.id}", headers=auth_header)
    assert history.status_code == 200
    assert history.json["result"]["message"] == "Described image"
    assert b"Case counts" not in history.data


def test_capture_retains_distinct_images_and_checks_access(client, isolated_commits, api_header, auth_header, auth_header_user_permissions):
    import struct
    from unittest.mock import patch

    from PIL import PngImagePlugin, WebPImagePlugin

    from core.model.news_item_attribute import NewsItemAttribute
    from core.model.osint_source import OSINTSource
    from core.model.role import Role, TLPLevel
    from core.model.role_based_access import ItemType
    from core.model.story import Story
    from tests.application.support.builders import build_news_item_payload, create_osint_source
    from tests.application.support.rbac import grant_acl

    source = create_osint_source(rank=0)
    article = build_news_item_payload(source.id, content="First\nSecond") | {"published": "2020-01-01"}
    captures = [_image_capture(color) for color in range(9)]

    def ingest(images, defer_images=False, **changes):
        url = "/api/worker/news-items/prepare" if defer_images else "/api/worker/news-items"
        response = client.post(url, json=[article | {"captured_images": images} | changes], headers=api_header)
        assert response.status_code == 200
        return response.json

    assert ingest([], defer_images=True)["needs_images"] == [0]
    with patch.object(WebPImagePlugin.WebPImageFile, "load", side_effect=struct.error):
        initial = ingest(
            [
                captures[0],
                captures[0] | {"alt_text": "  Source caption  "},
                {"source_url": "https://example.org/invalid", "data": "AAAA"},
                _image_capture(fmt="WEBP"),
            ]
        )
    assert initial["skipped_images"] == 2
    story = Story.get(initial["story_ids"][0])
    item = story.news_items[0]
    original = item.attachments[0]
    assert original.description == "Source caption"
    with patch.object(PngImagePlugin.PngImageFile, "load", side_effect=AssertionError("Decoded an unchanged article's image")):
        assert ingest([captures[8]])["counts"]["unchanged"] == 1
        assert ingest([], defer_images=True)["counts"]["unchanged"] == 1
    assert ingest(captures[:2], published="2000-01-01")["counts"]["stale"] == 1
    story.read = True
    isolated_commits.commit()
    assert ingest(captures[:2], content="First Second")["counts"]["unchanged"] == 1
    assert story.read and len(item.attachments) == 1
    article["content"] = "First Second, with a correction."
    assert ingest([], defer_images=True)["needs_images"] == [0]
    assert item.content != article["content"]
    assert ingest(captures[:2])["counts"]["updated"] == 1
    assert not story.read and item.content == article["content"]
    article["content"] += " A figure is now captioned."
    captioned = [
        captures[0] | {"alt_text": "Different caption"},
        captures[1] | {"source_url": "https://example.org/copy", "alt_text": "Second figure"},
    ]
    result = ingest([*captioned, captures[8] | {"alt_text": ["invalid"]}])
    assert result["skipped_images"] == 1
    assert result["counts"]["updated"] == 1
    assert ingest(captioned)["counts"]["unchanged"] == 1
    before = client.get(f"/api/assess/stories/{story.id}/revisions/{story.revision - 1}", headers=auth_header)
    assert before.json["data"]["news_items"][0]["attachments"][1]["description"] is None
    assert [image.description for image in item.attachments] == ["Source caption", "Second figure"]
    worker_url = f"/api/worker/images/{original.id}"
    assert client.get(worker_url).status_code == 401
    assert b64encode(client.get(worker_url, headers=api_header).data).decode() == captures[0]["data"]

    assert client.patch("/api/settings/settings", json={"settings": {"default_tlp_level": "red"}}, headers=auth_header).status_code == 200
    assert client.get(worker_url, headers=api_header).status_code == 404
    source.parameters = source.parameters | {"TLP_LEVEL": "green"}
    isolated_commits.commit()
    assert client.get(worker_url, headers=api_header).status_code == 200
    source.parameters = source.parameters | {"TLP_LEVEL": "red"}
    isolated_commits.commit()
    assert story.to_worker_dict()["tlp_level"] == "red"
    story_filter = {"story_id": story.id, "image_max_tlp": "green"}
    assert client.get("/api/worker/stories", query_string=story_filter, headers=api_header).status_code == 404
    assert client.get(worker_url, headers=api_header).status_code == 404
    role = Role.filter_by_name("User")
    role.tlp_level = TLPLevel.CLEAR
    acl = grant_acl(role, ItemType.OSINT_SOURCE, source.id, read_only=True)
    detail_url = f"/api/assess/stories/{story.id}"
    caption_search = {"search": "Second figure", "source": source.id}
    assert client.get(detail_url, headers=auth_header_user_permissions).status_code == 404
    assert client.get("/api/assess/stories", query_string=caption_search, headers=auth_header_user_permissions).json["items"] == []
    news = client.get("/api/assess/news-items", query_string={"search": item.title}, headers=auth_header_user_permissions).json["items"]
    assert news and all("attachments" not in entry for entry in news)
    item.attributes.append(NewsItemAttribute("TLP", "clear"))
    isolated_commits.commit()
    assert client.get("/api/worker/stories", query_string=story_filter, headers=api_header).status_code == 200
    assert client.get(worker_url, headers=api_header).status_code == 200
    assert (
        client.get(detail_url, headers=auth_header_user_permissions).json["news_items"][0]["attachments"][1]["description"] == "Second figure"
    )
    assert (
        client.get("/api/assess/stories", query_string=caption_search, headers=auth_header_user_permissions).json["items"][0]["id"]
        == story.id
    )
    overview = client.get("/api/assess/stories", query_string={"story_ids": story.id}, headers=auth_header_user_permissions).json["items"][0]
    assert overview["image_count"] == 2
    assert "attachments" not in overview["news_items"][0]
    url = f"/api/assess/attachments/{original.id}"
    inline = client.get(url, headers=auth_header_user_permissions)
    assert inline.mimetype == "image/png" and inline.headers["Content-Disposition"] == "inline"
    acl.item_id = "unrelated-source"
    isolated_commits.commit()
    assert client.get(url, headers=auth_header_user_permissions).status_code == 404
    acl.item_id = source.id
    story.upsert_attribute(NewsItemAttribute("tlp_override", "red"))
    story.refresh_tlp()
    isolated_commits.commit()
    assert client.get(url, headers=auth_header_user_permissions).status_code == 404
    # Imported stories can carry conflicting TLP attributes.
    story.attributes.append(NewsItemAttribute("TLP", "clear"))
    isolated_commits.commit()
    assert client.get(url, headers=auth_header_user_permissions).status_code == 404
    assert story.to_worker_dict()["tlp_level"] == "red"
    assert client.get(worker_url, headers=api_header).status_code == 404
    assert client.get(worker_url, query_string={"image_max_tlp": "red"}, headers=api_header).mimetype == "image/png"
    assert client.get("/api/worker/stories", query_string=story_filter, headers=api_header).status_code == 404
    article["content"] += " Additional figures."
    filled = ingest(captures[2:])
    assert filled["counts"]["updated"] == 1
    assert filled["images_at_capacity"] == 1
    assert [image.source_url for image in item.attachments] == [capture["source_url"] for capture in captures[:8]]
    replaced = captures[8] | {"source_url": captures[7]["source_url"], "alt_text": "A different image"}
    article["content"] += " Corrected figure."
    assert ingest([replaced])["images_at_capacity"] == 1
    assert item.attachments[7].description is None
    assert client.patch("/api/settings/settings", json={"settings": {"news_item_image_limit": 3}}, headers=auth_header).status_code == 200
    repeat = ingest(captures[2:])
    assert repeat["counts"]["unchanged"] == 1 and "images_at_capacity" not in repeat
    assert repeat["story_ids"] == [] and len(item.attachments) == 8
    another = build_news_item_payload(create_osint_source(rank=1).id)
    other = ingest([captures[0] | {"alt_text": "Other source"}, *captures[1:8]], **another)
    assert other["images_at_capacity"] == 5
    attachment = Story.get(other["story_ids"][0]).news_items[0].attachments[0]
    assert attachment.id != original.id and attachment.description == "Other source"
    retained_url = f"/api/worker/images/{item.attachments[-1].id}"
    assert client.get(retained_url, query_string={"image_max_tlp": "red"}, headers=api_header).status_code == 200
    item.delete_item()
    isolated_commits.commit()
    assert client.get(retained_url, query_string={"image_max_tlp": "red"}, headers=api_header).status_code == 404

    response = client.get(f"/api/worker/images/{attachment.id}", query_string={"image_max_tlp": "red"}, headers=api_header)
    assert b64encode(response.data).decode() == captures[0]["data"]

    manual = build_news_item_payload(OSINTSource.get_manual().id)
    original_manual = ingest([captures[0]], **manual)
    assert ingest([], defer_images=True, **manual)["counts"]["unchanged"] == 1
    duplicate = ingest([captures[1], captures[2] | {"data": "AAAA"}], **manual)
    assert duplicate["counts"]["unchanged"] == duplicate["images_on_duplicates"] == 1
    assert duplicate["skipped_images"] == 1
    assert duplicate["story_ids"] == []
    assert len(Story.get(original_manual["story_ids"][0]).news_items[0].attachments) == 1
