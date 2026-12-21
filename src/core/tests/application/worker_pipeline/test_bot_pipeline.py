"""Bot DAG transaction and retry behavior at the worker API boundary."""

import uuid

from sqlalchemy import select

from tests.application.support.builders import build_news_item_payload, create_osint_source, create_story


def test_bot_pipeline_uses_one_snapshot_and_commits_only_complete_runs(app, client, api_header, isolated_commits, monkeypatch):
    with app.app_context():
        from core.managers.realtime_publisher import realtime_publisher
        from core.model.bot import Bot
        from core.model.news_item import NewsItem
        from core.model.news_item_attachment import NewsItemAttachment
        from core.model.story import Story
        from core.model.task import Task
        from core.model.token_usage import TokenUsage

        completed = []
        task_changes = []
        monkeypatch.setattr(realtime_publisher, "story_bot_finished", lambda *args: completed.append(args))
        monkeypatch.setattr(realtime_publisher, "task_changed", task_changes.extend)

        source = create_osint_source(rank=0)
        first_payload = build_news_item_payload(source.id, title="First story")
        first = create_story(news_items=[first_payload])
        second = create_story(news_items=[build_news_item_payload(source.id, title="Second story")])
        third = create_story(news_items=[build_news_item_payload(source.id, title="Third story")])
        other_source = create_osint_source(rank=1)
        unrelated = create_story(news_items=[build_news_item_payload(other_source.id, title="Unrelated source story")])
        first_item_id = first.news_items[0].id
        first_item_actor = first.news_items[0].last_change
        second_item_id = second.news_items[0].id
        third_item_id = third.news_items[0].id
        bot_ids = {bot_type: Bot.filter_by_type(bot_type.lower()).id for bot_type in ("NLP_BOT", "STORY_BOT", "SUMMARY_BOT", "IOC_BOT")}
        caption_bot = Bot(name="Caption bot", type="image2text_bot")
        image = NewsItemAttachment(source_url="https://example.org/image", mime_type="image/png", data=b"image")
        second.news_items[0].attachments.append(image)
        isolated_commits.add(caption_bot)
        bot_ids[caption_bot.type.name] = caption_bot.id
        nlp_bot = Bot.get(bot_ids["NLP_BOT"])
        previous = Task(
            id=f"old-{uuid.uuid4()}",
            task=nlp_bot.task_id,
            worker_id=nlp_bot.id,
            worker_type="NLP_BOT",
            status="FAILURE",
            result={"message": "Previous run failed"},
        )
        isolated_commits.add(previous)
        isolated_commits.commit()
        assert nlp_bot.status["status"] == "FAILURE"

        filters = {
            bot_id: {"source": [source.id], "story_ids": [first.id, second.id, third.id], "worker": True, "exclude_attr": bot_type}
            for bot_type, bot_id in bot_ids.items()
        }
        filters[bot_ids["NLP_BOT"]].update(
            {"read": "false", "important": "true", "language": "en", "timeto": "2000-01-01", "offset": "999", "relevant": "true"}
        )
        invalid = client.post("/api/worker/bot-pipeline/stories", json={"filters": {"bot": []}}, headers=api_header)
        assert invalid.status_code == 400
        snapshot_response = client.post("/api/worker/bot-pipeline/stories", json={"filters": filters}, headers=api_header)
        assert snapshot_response.status_code == 200
        snapshot = snapshot_response.json
        assert {story["id"] for story in snapshot["stories"]} == {first.id, second.id, third.id}
        assert all(set(ids) == {first.id, second.id, third.id} for ids in snapshot["selected"].values())
        limited = client.post(
            "/api/worker/bot-pipeline/stories",
            json={
                "filters": {
                    bot_ids["STORY_BOT"]: {"source": source.id, "sort": "id_asc", "limit": "1", "worker": True},
                    bot_ids["SUMMARY_BOT"]: {"story_ids": [unrelated.id]},
                }
            },
            headers=api_header,
        )
        assert limited.status_code == 200
        limited_story_id = min(first.id, second.id, third.id)
        assert limited.json["selected"] == {bot_ids["STORY_BOT"]: [limited_story_id], bot_ids["SUMMARY_BOT"]: [unrelated.id]}
        assert {story["id"] for story in limited.json["stories"]} == {limited_story_id, unrelated.id}
        assert set(limited.json["revisions"]) == {limited_story_id, unrelated.id}

        stages = [
            {
                "bot_id": bot_ids["NLP_BOT"],
                "bot_type": "NLP_BOT",
                "story_ids": [first.id, second.id],
                "result": {first_item_id: {"CVE-2026-1234": "cves"}, second_item_id: {"CVE-2026-5678": "cves"}},
                # Workers before llm_endpoint_id omit the key.
                "token_usage": {"endpoint_name": "NER", "model": "ner-model", "api_format": "responses", "calls": [{}]},
            },
            {
                "bot_id": bot_ids["STORY_BOT"],
                "bot_type": "STORY_BOT",
                "story_ids": [first.id, second.id, third.id],
                "result": {"message": "Grouped", "changes": {"groups": [[first.id, second.id], [first.id, third.id]]}},
            },
            {
                "bot_id": bot_ids["SUMMARY_BOT"],
                "bot_type": "SUMMARY_BOT",
                "story_ids": [first.id],
                "result": {
                    "message": "Summarized",
                    "changes": {
                        "story_updates": {first.id: {"summary": "Combined summary", "title": "Combined title"}},
                        "item_attributes": {first_item_id: [{"key": "sentiment_category", "value": "positive"}]},
                    },
                },
                "token_usage": {
                    "llm_endpoint_id": "endpoint-1",
                    "endpoint_name": "Provider",
                    "model": "summary-model",
                    "api_format": "chat_completions",
                    "calls": [{"prompt_tokens": 120, "completion_tokens": 30}, None],
                },
            },
            {
                "bot_id": bot_ids["IOC_BOT"],
                "bot_type": "IOC_BOT",
                "story_ids": [first.id],
                "result": {},
                # A bot without an LLM feature in Core ignores well-formed usage.
                "token_usage": {"llm_endpoint_id": None, "endpoint_name": "Provider", "model": "m", "api_format": "responses", "calls": [{}]},
            },
            {
                "bot_id": caption_bot.id,
                "bot_type": caption_bot.type.name,
                "story_ids": [first.id],
                "result": {"changes": {"image_descriptions": {image.id: "Chart from the second story"}}},
            },
        ]
        payload = {
            "id": str(uuid.uuid4()),
            "task": "bot_pipeline",
            "name": "Bot pipeline · 3 stories",
            "worker_type": "BOT_PIPELINE",
            "user_id": "manual-user",
            "status": "SUCCESS",
            "result": {
                "message": "Pipeline complete",
                "data": {"bot_stages": stages, "story_revisions": snapshot["revisions"], "trigger_dependents": False},
            },
        }

        invalid_payload = payload | {"id": str(uuid.uuid4())}
        for invalid_stage in (
            stages[1] | {"result": {"changes": {"groups": [[first.id, "unknown"]]}}},
            stages[1] | {"story_ids": [unrelated.id]},
            stages[1] | {"token_usage": {"endpoint_name": "Provider", "model": "m", "api_format": "responses", "calls": "invalid"}},
            stages[2] | {"token_usage": stages[2]["token_usage"] | {"llm_endpoint_id": "x" * 37}},
        ):
            invalid_payload["result"] = {
                "message": "Invalid run",
                "data": {"bot_stages": [stages[0], invalid_stage], "story_revisions": snapshot["revisions"]},
            }
            invalid = client.post("/api/tasks", json=invalid_payload, headers=api_header)
            assert invalid.status_code == 400
            assert NewsItem.get(first_item_id).tags == []
            assert Story.get(first.id).revision == snapshot["revisions"][first.id]
            assert Task.get_by_job_id(invalid_payload["id"]) is None
            assert Task.get_by_job_id(f"{invalid_payload['id']}:bot:{nlp_bot.id}") is None
            assert nlp_bot.status["status"] == "FAILURE"

        assert completed == []
        assert task_changes == []
        assert isolated_commits.execute(select(TokenUsage)).scalars().all() == []
        committed = client.post("/api/tasks", json=payload, headers=api_header)
        assert committed.status_code == 200
        expected_events = [
            (
                {
                    first.id: ["NLP_BOT", "STORY_BOT", "SUMMARY_BOT", "IOC_BOT", "IMAGE2TEXT_BOT"],
                    second.id: ["NLP_BOT", "STORY_BOT"],
                    third.id: ["STORY_BOT"],
                },
                "manual-user",
            )
        ]
        assert completed == expected_events
        assert task_changes == ["manual-user"]
        assert Story.get(second.id) is None
        assert Story.get(third.id) is None
        merged = Story.get(first.id)
        assert {item.id for item in merged.news_items} == {first_item_id, second_item_id, third_item_id}
        assert merged.title == "Combined title"
        assert merged.summary == "Combined summary"
        assert NewsItem.get(first_item_id).get_sentiment() == "positive"
        assert NewsItem.get(first_item_id).last_change == first_item_actor
        assert image.description == "Chart from the second story"
        assert all(merged.find_attribute_by_key(bot_type) for bot_type in bot_ids)
        assert "|count=0|" in merged.find_attribute_by_key("IOC_BOT").value
        assert all(Story.get(unrelated.id).find_attribute_by_key(bot_type) is None for bot_type in bot_ids)
        assert {tag.name for tag in NewsItem.get(first_item_id).tags} == {"CVE-2026-1234"}
        assert {tag.name for tag in NewsItem.get(second_item_id).tags} == {"CVE-2026-5678"}
        pipeline = Task.get_by_job_id(payload["id"])
        assert pipeline.name == payload["name"]
        for bot_type, bot_id in bot_ids.items():
            status = Bot.get(bot_id).status
            assert status["status"] == "SUCCESS"
            assert status["worker_type"] == bot_type
            assert status["last_run"] == pipeline.last_run.isoformat()
            assert status["last_success"] == pipeline.last_run.isoformat()
        assert nlp_bot.id not in {bot.id for bot in isolated_commits.execute(select(Bot).where(Bot.failure_condition())).scalars()}
        stage_job_id = f"{payload['id']}:bot:{nlp_bot.id}"
        assert Task.get_by_job_id(stage_job_id).name == payload["name"]
        stage_task_id = Task.get_by_job_id(stage_job_id).id
        usage = isolated_commits.execute(select(TokenUsage)).scalars().all()
        assert {(row.feature, row.llm_endpoint_id, row.model, row.input_tokens, row.output_tokens) for row in usage} == {
            ("summarization", "endpoint-1", "summary-model", 120, 30),
            ("summarization", "endpoint-1", "summary-model", None, None),
            ("ner", None, "ner-model", None, None),
        }
        summary_job_id = f"{payload['id']}:bot:{bot_ids['SUMMARY_BOT']}"
        assert all("token_usage" not in Task.get_by_job_id(job_id).result for job_id in (payload["id"], summary_job_id))
        revision = merged.revision
        assert client.post("/api/tasks", json=payload, headers=api_header).status_code == 200
        assert len(isolated_commits.execute(select(TokenUsage)).scalars().all()) == 3
        assert Story.get(first.id).revision == revision
        assert completed == expected_events
        assert task_changes == ["manual-user"]
        assert Task.get_by_job_id(stage_job_id).id == stage_task_id
        assert nlp_bot.status["last_run"] == pipeline.last_run.isoformat()

        # Successful bots, including a zero-finding IOC run, are omitted from the next scoped snapshot.
        repeated = client.post("/api/worker/bot-pipeline/stories", json={"filters": filters}, headers=api_header)
        assert repeated.status_code == 200
        assert repeated.json["stories"] == []
        assert all(ids == [] for ids in repeated.json["selected"].values())
        forced = client.get("/api/worker/stories", query_string={"story_id": first.id}, headers=api_header)
        assert forced.status_code == 200
        assert forced.json[0]["id"] == first.id

        changed = client.post("/api/worker/news-items", json=[{**first_payload, "content": "Changed after the pipeline"}], headers=api_header)
        assert changed.status_code == 200
        assert changed.json["story_ids"] == [first.id]
        refreshed = client.post("/api/worker/bot-pipeline/stories", json={"filters": filters}, headers=api_header)
        assert refreshed.status_code == 200
        assert {story["id"] for story in refreshed.json["stories"]} == {first.id}
        assert all(ids == [first.id] for ids in refreshed.json["selected"].values())

        revision = Story.get(first.id).revision
        stale = client.post("/api/tasks", json={**payload, "id": str(uuid.uuid4())}, headers=api_header)
        assert stale.status_code == 409
        assert Story.get(first.id).revision == revision
