import json
import math
from uuid import uuid7

import pytest


def _bot(bot_type: str):
    from core.model.bot import Bot

    bot = Bot.filter_by_type(bot_type)
    assert bot is not None
    return bot


def test_seeded_bot_configs_do_not_define_ids_or_dependencies():
    from core.managers.pre_seed_data import bots

    assert all("id" not in bot for bot in bots)
    assert all("RUN_AFTER_BOTS" not in bot.get("parameters", {}) for bot in bots)


def test_collector_run_graph_uses_dependency_order(app, session):
    with app.app_context():
        from core.model.bot import Bot

        bots, dependencies_by_id = Bot.get_collector_run_graph()
        bot_types = [bot.type.name for bot in bots]

        assert bot_types == ["WORDLIST_BOT", "IOC_BOT", "NLP_BOT", "SUMMARY_BOT"]
        assert dependencies_by_id[_bot("ioc_bot").id] == [_bot("wordlist_bot").id]
        assert dependencies_by_id[_bot("nlp_bot").id] == [_bot("ioc_bot").id]
        assert dependencies_by_id[_bot("summary_bot").id] == [_bot("nlp_bot").id]


@pytest.mark.parametrize(
    "bot_type, timeout, execution_timeout",
    [
        ("nlp_bot", 60, None),
        ("nlp_bot", 60, 400),
        ("wordlist_bot", None, None),
        ("wordlist_bot", None, 400),
    ],
)
def test_bot_timeouts_apply_to_manual_chained_and_cron_jobs(app, session, redis_client, monkeypatch, bot_type, timeout, execution_timeout):
    from core.config import Config
    from core.managers.queue_manager import CRON_DEFS_KEY
    from core.model.bot import Bot

    monkeypatch.setattr(Config, "RQ_DEFAULT_JOB_TIMEOUT", 900)
    with app.app_context():
        parameters = {"REFRESH_INTERVAL": "*/5 * * * *", "RUN_AFTER_COLLECTOR": True}
        if timeout is not None:
            parameters["REQUESTS_TIMEOUT"] = timeout
        if execution_timeout is not None:
            parameters["EXECUTION_TIMEOUT"] = execution_timeout
        parent = Bot.add({"name": "Timeout parent", "type": bot_type, "parameters": parameters})
        child = Bot.add(
            {
                "name": "Timeout child",
                "type": "summary_bot",
                "parameters": {"RUN_AFTER_BOTS": parent.id, "REQUESTS_TIMEOUT": 75, "REFRESH_INTERVAL": "*/5 * * * *"},
            }
        )
        manager = app.extensions["rq"]
        queue = manager.get_queue("bots")
        expected_timeout = execution_timeout or 900

        manual_jobs = []
        for _ in range(2):
            queued_ids = set(queue.job_ids)
            assert manager.execute_bot_task(parent.id)[1] == 200
            manual_job_ids = set(queue.job_ids) - queued_ids
            assert len(manual_job_ids) == 1
            manual_job = queue.fetch_job(manual_job_ids.pop())
            assert manual_job.timeout == expected_timeout
            assert manual_job.meta["task"] == f"bot_{parent.id}"
            assert manual_job.meta["worker_id"] == parent.id
            manual_jobs.append(manual_job)
        assert manager.schedule_bot_dependents(parent.id, {"STORY_IDS": ["changed-story"]}, user_id="user-1")[1] == 200
        chained_jobs = [job for job in queue.get_jobs() if job.args == ([child.id],)]
        assert len(chained_jobs) == 1
        assert chained_jobs[0].timeout == 1080
        assert chained_jobs[0].kwargs["filter"] == {"STORY_IDS": ["changed-story"]}
        assert chained_jobs[0].meta["user_id"] == "user-1"
        queued_ids = set(queue.job_ids)
        assert manager.post_collection_bots("timeout-source", story_ids=["changed-story"], user_id="user-1")[1] == 200
        collector_bots, _ = Bot.get_collector_run_graph()
        collector_ids = [bot.id for bot in collector_bots]
        assert parent.id in collector_ids and child.id in collector_ids
        collector_job_ids = set(queue.job_ids) - queued_ids
        assert len(collector_job_ids) == 1
        collector_job = queue.fetch_job(collector_job_ids.pop())
        assert collector_job.func_name == "worker.bots.bot_tasks.bot_pipeline_task"
        assert collector_job.args == (collector_ids,)
        assert collector_job.timeout == math.ceil(1.2 * sum(bot.job_timeout for bot in collector_bots))
        assert collector_job.kwargs["filter"] == {"SOURCE": "timeout-source", "STORY_IDS": ["changed-story"], "skip_processed": True}
        assert collector_job.meta["user_id"] == "user-1"
        queued_ids = queue.job_ids
        assert manager.post_collection_bots("timeout-source", story_ids=[])[1] == 200
        assert queue.job_ids == queued_ids

        for bot, deadline in [(parent, expected_timeout), (child, 900)]:
            spec = json.loads(redis_client.hget(CRON_DEFS_KEY, bot.cron_job_id))
            assert spec["job_options"]["job_timeout"] == deadline

        if bot_type == "nlp_bot":
            Bot.update(parent.id, {"parameters": {"REQUESTS_TIMEOUT": 240}}, patch=True)
            spec = json.loads(redis_client.hget(CRON_DEFS_KEY, parent.cron_job_id))
            assert spec["job_options"]["job_timeout"] == expected_timeout
            assert all(queue.fetch_job(job.id).timeout == expected_timeout for job in manual_jobs)


@pytest.mark.parametrize(
    "bot_type, parameters",
    [
        ("cybersec_classifier_bot", {}),
        ("tagging_bot", {"REGULAR_EXPRESSION": "test"}),
        ("intel_owl_bot", {"INTEL_OWL_URL": "https://intelowl.test", "INTEL_OWL_API_KEY": "test-key"}),
    ],
)
@pytest.mark.parametrize("existing", [True, False])
def test_dag_preview_uses_candidate_state(app, session, bot_type, parameters, existing):
    with app.app_context():
        from core.model.bot import Bot
        from core.model.settings import Settings

        preview_parameters = {"RUN_AFTER_COLLECTOR": "true", "RUN_AFTER_BOTS": ""}
        if bot_type == "cybersec_classifier_bot":
            endpoint, status = Settings.save_llm_endpoint(
                {"name": "Decisions", "base_url": "https://decisions.example", "api_formats": {"systemone": {}}, "enabled": True}
            )
            assert status == 200
            preview_parameters["LLM_ENDPOINT"] = endpoint["id"]
        bot = Bot.add({"name": "Preview bot", "type": bot_type, "parameters": parameters, "enabled": False})
        preview = Bot.get_dag_preview(
            {
                "id": bot.id if existing else None,
                "type": bot.type,
                "index": bot.index,
                "enabled": True,
                "parameters": preview_parameters,
            }
        )

        assert bot_type.upper() in [node["type"] for node in preview["order"]]
        assert preview["edges"] == []
        assert [node["type"] for node in preview["nodes"]] == [bot_type.upper()]
        assert Bot.get(bot.id).enabled is False
        assert Bot.get(bot.id).parameters == parameters


@pytest.mark.parametrize("scenario", ["invalid_id", "self", "cycle"])
def test_bot_dependency_validation(app, session, scenario):
    with app.app_context():
        from core.model.bot import Bot

        bot = _bot("wordlist_bot" if scenario == "cycle" else "ioc_bot")
        dependency = {
            "invalid_id": "NOT_A_BOT",
            "self": bot.id,
            "cycle": _bot("summary_bot").id,
        }[scenario]
        error = "Invalid bot ID" if scenario == "invalid_id" else "cannot run after itself" if scenario == "self" else "cycle"

        with pytest.raises(ValueError, match=error):
            Bot.update(bot.id, {"parameters": {"RUN_AFTER_BOTS": dependency}})


def test_duplicate_bot_types_use_instance_ids_in_dependencies(app, session):
    with app.app_context():
        from core.model.bot import Bot
        from core.model.settings import Settings

        default_id = Settings.get_settings()["llm_default_endpoint"]
        assert Settings.save_llm_endpoint({"api_formats": {"responses": {}, "systemone": {}}}, default_id)[1] == 200

        original_ioc = _bot("ioc_bot")
        duplicate_ioc = Bot.add(
            {
                "id": str(uuid7()),
                "name": "Second IOC",
                "description": "",
                "type": "ioc_bot",
                "index": Bot.get_highest_index() + 100,
                "parameters": {},
            }
        )
        dependent = _bot("cybersec_classifier_bot")
        Bot.update(dependent.id, {"parameters": {"RUN_AFTER_BOTS": duplicate_ioc.id}})

        original_dependents, _ = Bot.get_dependent_run_graph(original_ioc.id)
        duplicate_dependents, dependencies_by_id = Bot.get_dependent_run_graph(duplicate_ioc.id)

        assert len(Bot.get_all_by_type("ioc_bot")) == 2
        assert dependent.id not in {bot.id for bot in original_dependents}
        assert [bot.id for bot in duplicate_dependents] == [dependent.id]
        assert dependencies_by_id[dependent.id] == []
