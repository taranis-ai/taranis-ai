import pytest

from core.service import health


@pytest.mark.parametrize("debug", [False, True])
@pytest.mark.parametrize(("database_status", "expected_status"), [("up", 200), ("down", 503)])
def test_health_reports_configured_debug(client, app, monkeypatch, debug, database_status, expected_status):
    """Expose configured debug even when Flask runtime or dependency health differs."""
    monkeypatch.setattr(health.Config, "DEBUG", debug)
    monkeypatch.setattr(health.Config, "QUEUE_ENABLED", False)
    monkeypatch.setitem(app.config, "DEBUG", not debug)
    monkeypatch.setattr(health, "check_database", lambda: database_status)
    monkeypatch.setattr(health, "check_seed_data", lambda: "up")

    response = client.get("/api/health")

    assert response.status_code == expected_status
    assert response.json["core"]["debug"] is debug
    assert response.json["healthy"] is (expected_status == 200)


def test_endpoint_health_lifecycle(client, auth_header, api_header, app, db_persistent_session, redis_client, monkeypatch):
    from copy import deepcopy

    from redis.exceptions import ConnectionError as RedisConnectionError
    from rq import Worker
    from rq.job import Job

    from core.config import Config
    from core.managers.queue_manager import CRON_DEFS_KEY
    from core.model.bot import Bot
    from core.model.settings import Settings
    from core.service.endpoint_health import read_state, schedule_all, state_key

    session = db_persistent_session
    with app.app_context():
        original_settings = deepcopy(Settings.get_settings_entry().settings)
        original_bots = {bot.id: bot.enabled for bot in session.query(Bot).all()}
        # Isolate configured endpoints while exercising real persistence and RQ dispatch.
        session.query(Bot).update({Bot.enabled: False})
        Settings.get_settings_entry().settings = Settings.with_defaults({})
        session.commit()
        worker = Worker(["misc"], connection=redis_client)
        worker.register_birth()

        try:
            endpoint = {"name": "Health test", "base_url": "https://model.example/v1", "api_key": "private-health-key"}
            response = client.post("/api/settings/llm-endpoints", json=endpoint, headers=auth_header)
            assert response.status_code == 200
            endpoint_id = response.json["id"]
            endpoint_url = f"/api/settings/llm-endpoints/{endpoint_id}"
            misc_queue = app.extensions["rq"].get_queue("misc")
            assert read_state("llm", endpoint_id) == {}
            count = misc_queue.count
            schedule_all()
            assert misc_queue.count == count
            assert client.get("/api/health").json["services"]["worker_endpoints"] == "n/a"
            assert client.post(endpoint_url, json={"enabled": "true"}, headers=auth_header).status_code == 200
            state = read_state("llm", endpoint_id)
            jobs = [Job.fetch(job_id, connection=redis_client) for job_id in app.extensions["rq"].get_queue("misc").job_ids]
            job = next(job for job in jobs if job.func_name == "worker.endpoint_health.check_endpoint" and job.args[1] == endpoint_id)
            assert job.retry_intervals == [10, 30, 120, 300]
            assert "private-health-key" not in str(job.args)
            schedule_all(only_missing_or_failed=True)
            assert read_state("llm", endpoint_id)["check_id"] == state["check_id"]
            job.delete()
            schedule_all(only_missing_or_failed=True)
            replacement = read_state("llm", endpoint_id)
            assert replacement["check_id"] != state["check_id"]
            assert misc_queue.fetch_job(replacement["check_id"]).args[-1] == replacement["check_id"]
            state = replacement
            route = f"/api/worker/endpoint-health/llm/{endpoint_id}"
            assert client.get(route).status_code == 401
            snapshot = client.get(route, query_string={"check_id": state["check_id"]}, headers=api_header)
            assert snapshot.headers["Cache-Control"] == "no-store"
            assert snapshot.json["config"]["api_key"] == endpoint["api_key"]
            monkeypatch.setattr(Config, "HRAG_ENABLED", True)
            assert (
                client.patch(
                    "/api/settings/settings", json={"settings": {"llm_extraction_endpoint": endpoint_id}}, headers=auth_header
                ).status_code
                == 200
            )
            state = read_state("llm", endpoint_id)
            extraction = client.get(route, query_string={"check_id": state["check_id"]}, headers=api_header).json["extraction"]
            assert extraction == {"api_format": "responses", "reasoning_effort": "low"}
            assert (
                client.patch(
                    "/api/settings/settings", json={"settings": {"hrag_extraction_reasoning_effort": "default"}}, headers=auth_header
                ).status_code
                == 200
            )
            assert client.post(route, json={"check_id": state["check_id"], "healthy": True}, headers=api_header).json == {"accepted": False}
            state = read_state("llm", endpoint_id)
            assert (
                client.get(route, query_string={"check_id": state["check_id"]}, headers=api_header).json["extraction"]["reasoning_effort"]
                is None
            )
            monkeypatch.setattr(Config, "HRAG_ENABLED", False)
            snapshot = client.get(route, query_string={"check_id": state["check_id"]}, headers=api_header).json
            assert snapshot["extraction"] is None
            for invalid_dimensions in (0, 16001):
                response = client.post(
                    endpoint_url,
                    json={"api_formats": {"responses": {}, "embeddings": {"dimensions": invalid_dimensions}}},
                    headers=auth_header,
                )
                assert response.status_code == 400
            for dimensions, expected in (("256", 256), ("", None)):
                response = client.post(
                    endpoint_url,
                    json={"api_formats": {"responses": {}, "embeddings": {"dimensions": dimensions}}},
                    headers=auth_header,
                )
                assert response.status_code == 200
                state = read_state("llm", endpoint_id)
                snapshot = client.get(route, query_string={"check_id": state["check_id"]}, headers=api_header).json
                assert snapshot["config"]["api_formats"]["embeddings"].get("dimensions") == expected
                public = client.get("/api/settings/settings", headers=auth_header).json["items"][0]
                assert public["settings"]["llm_endpoints"][endpoint_id]["api_formats"]["embeddings"].get("dimensions") == expected
            assert client.get("/api/health").json["services"]["worker_endpoints"] == "down"

            from core.service.hrag.indexing import current_configuration

            monkeypatch.setattr("core.service.hrag.indexing.vectors_supported", lambda: True)

            indexing_settings = {**Settings.get_settings(), "llm_embedding_endpoint": endpoint_id}
            assert current_configuration("embedding", indexing_settings) is None
            detected = {"check_id": state["check_id"], "healthy": True, "embedding_dimensions": 512}
            assert client.post(route, json=detected, headers=api_header).json == {"accepted": True}
            configuration = current_configuration("embedding", indexing_settings)
            assert configuration["dimensions"] == 512 and configuration["automatic_dimensions"]
            public = client.get("/api/settings/settings", headers=auth_header).json["items"][0]
            assert public["settings"]["llm_endpoints"][endpoint_id]["health"]["embedding_dimensions"] == 512
            assert (
                client.post(
                    endpoint_url, json={"api_formats": {"responses": {}, "embeddings": {"model": "new-embedding"}}}, headers=auth_header
                ).status_code
                == 200
            )
            assert client.post(route, json=detected, headers=api_header).json == {"accepted": False}
            indexing_settings = {**Settings.get_settings(), "llm_embedding_endpoint": endpoint_id}
            assert current_configuration("embedding", indexing_settings) is None
            state = read_state("llm", endpoint_id)

            result = {"check_id": state["check_id"], "healthy": False}
            assert client.post(route, json=result, headers=api_header).json == {"accepted": True}
            public = client.get("/api/settings/settings", headers=auth_header)
            assert "private-health-key" not in public.text
            assert public.json["items"][0]["settings"]["llm_endpoints"][endpoint_id]["health"]["status"] == "down"
            assert client.get("/api/health").status_code == 503
            schedule_all(only_missing_or_failed=True)
            assert read_state("llm", endpoint_id)["check_id"] == state["check_id"]

            response = client.post(
                "/api/config/bots",
                json={
                    "name": "Summary health",
                    "type": "summary_bot",
                    "parameters": {
                        "LLM_ENDPOINT": endpoint_id,
                        "REFRESH_INTERVAL": "*/5 * * * *",
                        "RUN_AFTER_COLLECTOR": True,
                        "RUN_AFTER_BOTS": next(item.id for item in session.query(Bot) if item.type.value == "wordlist_bot"),
                    },
                },
                headers=auth_header,
            )
            assert response.status_code == 201
            bot_id = response.json["id"]
            bot = Bot.get(bot_id)
            parent_id = bot.run_after_bot_ids[0]
            assert redis_client.hexists(CRON_DEFS_KEY, bot.cron_job_id)
            assert bot_id in {item.id for item in Bot.get_dependent_run_graph(parent_id)[0]}
            assert client.get(f"/api/config/bots/{bot_id}", headers=auth_header).json["endpoint_health"]["status"] == "down"
            failures = client.get("/api/config/bots?state=failure", headers=auth_header).json["items"]
            assert bot_id in {bot["id"] for bot in failures}

            result["healthy"] = True
            assert client.post(route, json=result, headers=api_header).json == {"accepted": True}
            assert client.get("/api/health").status_code == 200
            assert client.get(f"/api/config/bots/{bot_id}", headers=auth_header).json["endpoint_health"]["status"] == "up"
            # Startup rechecks and edits each invalidate results from older check runs.
            qm = app.extensions["rq"]
            with monkeypatch.context() as unavailable_queue:
                unavailable_queue.setattr(qm, "enqueue_task", lambda *args, **kwargs: False)
                qm.restore_for_build("health-test", force=True)
            assert read_state("llm", endpoint_id)["enqueue_failed"] is True
            assert client.get("/api/health").json["services"]["worker_endpoints"] == "down"
            qm.restore_for_build("health-test", force=False)
            retry_id = read_state("llm", endpoint_id)["check_id"]
            assert retry_id != state["check_id"]
            assert misc_queue.fetch_job(retry_id) is not None
            assert client.post(route, json=result, headers=api_header).json == {"accepted": False}
            assert client.get(route, query_string={"check_id": state["check_id"]}, headers=api_header).json == {"skip": True}
            assert client.post(route, json={"check_id": retry_id, "healthy": True}, headers=api_header).json["accepted"]
            transaction = redis_client.transaction
            with monkeypatch.context() as offline:

                def fail_probe_watch(func, *keys, **kwargs):
                    if state_key("llm", endpoint_id) in keys:
                        raise RedisConnectionError()
                    return transaction(func, *keys, **kwargs)

                offline.setattr(redis_client, "transaction", fail_probe_watch)
                qm.restore_for_build("health-test", force=True)
            assert read_state("llm", endpoint_id)["status"] == "up"
            qm.restore_for_build("health-test", force=False)
            assert read_state("llm", endpoint_id)["check_id"] != retry_id
            old_settings = Settings.get_settings()
            assert (
                client.post(f"/api/settings/llm-endpoints/{endpoint_id}", json={"model": "new-model"}, headers=auth_header).status_code == 200
            )
            current = read_state("llm", endpoint_id)
            assert current["status"] == "pending"
            with monkeypatch.context() as joining_replica:
                joining_replica.setattr(Settings, "get_settings", classmethod(lambda cls: old_settings))
                schedule_all(only_missing_or_failed=True)
            assert read_state("llm", endpoint_id) == current
            assert client.post(route, json={"check_id": current["check_id"], "healthy": True}, headers=api_header).json["accepted"]

            redis_client.set(misc_queue.key, "invalid queue type")
            response = client.post(endpoint_url, json={}, headers=auth_header)
            redis_client.delete(misc_queue.key)
            assert response.status_code == 200 and response.json["probe_queued"] is False
            assert read_state("llm", endpoint_id)["status"] == "down"
            assert client.get(route, headers=api_header).json == {"skip": True}
            schedule_all(only_missing_or_failed=True)
            current = read_state("llm", endpoint_id)
            assert client.post(route, json={"check_id": current["check_id"], "healthy": True}, headers=api_header).json["accepted"]

            for bot_type in ("nlp_bot", "sentiment_analysis_bot", "cybersec_classifier_bot"):
                selected_endpoint_id = endpoint_id
                if bot_type in {"cybersec_classifier_bot", "sentiment_analysis_bot"}:
                    response = client.post(
                        "/api/settings/llm-endpoints",
                        json={**endpoint, "name": f"{bot_type} health", "api_format": "systemone", "enabled": True},
                        headers=auth_header,
                    )
                    assert response.status_code == 200
                    selected_endpoint_id = response.json["id"]
                    state = read_state("llm", selected_endpoint_id)
                    assert client.post(
                        f"/api/worker/endpoint-health/llm/{selected_endpoint_id}",
                        json={"check_id": state["check_id"], "healthy": True},
                        headers=api_header,
                    ).json["accepted"]
                response = client.post(
                    "/api/config/bots",
                    json={"name": bot_type, "type": bot_type, "parameters": {"LLM_ENDPOINT": selected_endpoint_id}},
                    headers=auth_header,
                )
                assert response.status_code == 201
                shared_bot_id = response.json["id"]
                shared_route = f"/api/config/bots/{shared_bot_id}"
                assert client.get(shared_route, headers=auth_header).json["endpoint_health"]["status"] == "up"
                assert read_state("bot", shared_bot_id) == {}
                client.patch(shared_route, json={"enabled": False}, headers=auth_header)
                assert client.get(shared_route, headers=auth_header).json["endpoint_health"] is None
                if selected_endpoint_id != endpoint_id:
                    assert (
                        client.post(
                            f"/api/settings/llm-endpoints/{selected_endpoint_id}", json={"enabled": False}, headers=auth_header
                        ).status_code
                        == 200
                    )

            # Pause existing cron, collector/dependent pipelines, and manual dispatch.
            count = misc_queue.count
            assert client.post(endpoint_url, json={"enabled": False}, headers=auth_header).status_code == 200
            assert misc_queue.count == count
            assert read_state("llm", endpoint_id) == {}
            schedule_all()
            assert misc_queue.count == count
            assert client.get(route, query_string={"check_id": current["check_id"]}, headers=api_header).json == {"skip": True}
            assert not client.post(route, json={"check_id": current["check_id"], "healthy": True}, headers=api_header).json["accepted"]
            assert client.get("/api/health").json["services"]["worker_endpoints"] == "n/a"
            assert client.get(f"/api/config/bots/{bot_id}", headers=auth_header).json["endpoint_health"]["status"] == "disabled"
            assert not redis_client.hexists(CRON_DEFS_KEY, bot.cron_job_id)
            assert not bot.schedule_bot()
            assert bot_id not in {item.id for item in Bot.get_all_for_collector()}
            assert bot_id not in {item.id for item in Bot.get_collector_run_graph()[0]}
            assert bot_id not in {item.id for item in Bot.get_dependent_run_graph(parent_id)[0]}
            assert bot_id not in {item["bot_id"] for item in Bot.get_enabled_schedule_entries()}
            assert app.extensions["rq"].execute_bot_task(bot_id) == ({"error": "LLM endpoint is disabled"}, 400)

            # Inherited assignments also pause, and edits refresh their registrations.
            assert (
                client.patch(
                    "/api/settings/settings", json={"settings": {"llm_default_endpoint": endpoint_id}}, headers=auth_header
                ).status_code
                == 200
            )
            assert (
                client.patch(f"/api/config/bots/{bot_id}", json={"parameters": {"LLM_ENDPOINT": ""}}, headers=auth_header).status_code == 200
            )
            assert not redis_client.hexists(CRON_DEFS_KEY, bot.cron_job_id)
            assert client.post(endpoint_url, json={"enabled": True}, headers=auth_header).status_code == 200
            assert redis_client.hexists(CRON_DEFS_KEY, bot.cron_job_id)
            assert bot_id in {item.id for item in Bot.get_collector_run_graph()[0]}
            assert read_state("llm", endpoint_id)["check_id"] != current["check_id"]
            assert (
                client.patch("/api/settings/settings", json={"settings": {"llm_default_endpoint": ""}}, headers=auth_header).status_code
                == 200
            )
            assert (
                client.patch(
                    "/api/settings/settings", json={"settings": {"llm_summarization_endpoint": endpoint_id}}, headers=auth_header
                ).status_code
                == 200
            )
            assert client.post(endpoint_url, json={"enabled": False}, headers=auth_header).status_code == 200
            assert not redis_client.hexists(CRON_DEFS_KEY, bot.cron_job_id)
            assert bot_id not in {item.id for item in Bot.get_collector_run_graph()[0]}
        finally:
            for bot in session.query(Bot).all():
                if bot.id not in original_bots:
                    Bot.delete(bot.id)
                else:
                    bot.enabled = original_bots[bot.id]
            Settings.get_settings_entry().settings = original_settings
            session.commit()
            worker.register_death()


def test_readiness_without_product_types_or_workers(client, session, monkeypatch):
    from sqlalchemy import delete

    from core.model.osint_source import OSINTSource
    from core.model.product_type import ProductType

    session.execute(delete(ProductType))
    monkeypatch.setattr(health.Config, "QUEUE_ENABLED", True)
    services = client.get("/api/health").json["services"]
    assert services["workers"] == "down"
    assert services["seed_data"] == "down"
    response = client.get("/api/ready")
    assert response.status_code == 200
    assert response.json == {"ready": True}

    monkeypatch.setattr(health, "check_broker", lambda: "down")
    response = client.get("/api/ready")
    assert response.status_code == 503
    assert response.json == {"ready": False}
    monkeypatch.setattr(health.Config, "QUEUE_ENABLED", False)
    assert client.get("/api/ready").status_code == 200

    monkeypatch.setattr(OSINTSource, "get_by_key", lambda key: None)
    assert client.get("/api/ready").status_code == 503
