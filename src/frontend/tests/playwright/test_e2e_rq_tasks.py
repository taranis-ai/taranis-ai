import json
import shlex
import subprocess
import time
import uuid
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import parse_qs, urlparse

import pytest
import redis
from flask import url_for
from playwright.sync_api import expect
from rq import Queue
from rq.executions import Execution
from rq.job import Job
from rq.results import Result

from tests.core_requests import CoreRequestClient
from tests.external_e2e import external_core_api_url, external_frontend_base_url
from tests.playwright.e2e_harness import compose_logs
from tests.playwright.notification_helpers import dismiss_notifications


pytest_plugins = ("tests.playwright.rq_e2e_fixtures",)

CRON_ENQUEUE_KEY_PREFIX = "rq:cron:enqueue:"
CRON_NEXT_KEY = "rq:cron:next"
DEFAULT_JOB_TIMEOUT_SECONDS = 30
CRON_JOB_TIMEOUT_SECONDS = 20

RedisBackend = dict[str, str]
JsonDict = dict[str, Any]

pytestmark = [pytest.mark.e2e_full_stack, pytest.mark.usefixtures("allow_local_http_passthrough")]


def _parse_cron_spec(raw_spec: object) -> dict[str, Any]:
    if isinstance(raw_spec, bytes):
        raw_text = raw_spec.decode()
    elif isinstance(raw_spec, str):
        raw_text = raw_spec
    else:
        raise TypeError(f"Unsupported cron spec payload type: {type(raw_spec)!r}")

    parsed = json.loads(raw_text)
    assert isinstance(parsed, dict), f"Expected cron spec to decode to a dict, got {type(parsed)!r}"
    return parsed


def _redis_conn(redis_backend: RedisBackend) -> redis.Redis:
    return redis.from_url(redis_backend["url"], password=redis_backend["password"] or None, decode_responses=False)


def _decode_redis_string(raw_value: bytes | str | None) -> str | None:
    if raw_value is None:
        return None
    return raw_value.decode() if isinstance(raw_value, bytes) else raw_value


def _cron_enqueue_key(job_id: str) -> str:
    return f"{CRON_ENQUEUE_KEY_PREFIX}{job_id}"


def _wait_for_job_result(
    redis_backend: RedisBackend,
    job_id: str,
    timeout_seconds: int = DEFAULT_JOB_TIMEOUT_SECONDS,
) -> Result:
    job = Job.fetch(job_id, connection=_redis_conn(redis_backend))
    result = job.latest_result(timeout=timeout_seconds)
    if result is None:
        raise RuntimeError(f"Timed out waiting for RQ result stream for job {job_id}")
    if result.type == Result.Type.FAILED:
        raise RuntimeError(f"Job {job_id} failed: {result.exc_string}")
    return result


def _get_latest_result_marker(redis_backend: RedisBackend, job_id: str) -> str | None:
    redis_conn = _redis_conn(redis_backend)
    entries = redis_conn.xrevrange(Result.get_key(job_id), count=1)
    if not entries:
        return None

    result_id, _ = entries[0]  # type: ignore[assignment]
    return _decode_redis_string(result_id)


def _wait_for_next_job_result(
    redis_backend: RedisBackend,
    job_id: str,
    previous_result_id: str | None,
    timeout_seconds: int = DEFAULT_JOB_TIMEOUT_SECONDS,
) -> Result:
    redis_conn = _redis_conn(redis_backend)
    stream_key = Result.get_key(job_id)
    if latest_entries := redis_conn.xrevrange(stream_key, count=1):
        result_id, payload = latest_entries[0]  # type: ignore[assignment]
        decoded_result_id = _decode_redis_string(result_id)
        if decoded_result_id and decoded_result_id != previous_result_id:
            return _restore_result_or_raise(job_id, decoded_result_id, payload, redis_conn)
    start_id = previous_result_id or "$"
    response = redis_conn.xread({stream_key: start_id}, block=timeout_seconds * 1000)
    if not response:
        raise RuntimeError(f"Timed out waiting for a fresh RQ result stream entry for job {job_id}")

    _, entries = response[0]  # type: ignore[assignment]
    if not entries:
        raise RuntimeError(f"Received an empty RQ result stream response for job {job_id}")
    stream_entries = cast(list[tuple[bytes | str, Any]], entries)
    result_id, payload = stream_entries[-1]
    decoded_result_id = _decode_redis_string(result_id)
    if not decoded_result_id:
        raise RuntimeError(f"Received an empty result stream id for job {job_id}")
    return _restore_result_or_raise(job_id, decoded_result_id, payload, redis_conn)


def _restore_result_or_raise(
    job_id: str,
    decoded_result_id: str,
    payload: Any,
    redis_conn: redis.Redis,
) -> Result:
    result = Result.restore(job_id, decoded_result_id, payload, connection=redis_conn)
    if result.type == Result.Type.FAILED:
        raise RuntimeError(f"Job {job_id} failed: {result.exc_string}")
    return result


def _assert_cron_registration(
    redis_backend: RedisBackend,
    job_id: str,
    expected_cron: str | None = None,
) -> tuple[dict[str, Any], float]:
    redis_conn = _redis_conn(redis_backend)
    raw_spec = redis_conn.hget("rq:cron:def", job_id)
    next_run_raw = redis_conn.zscore(CRON_NEXT_KEY, job_id)
    assert isinstance(raw_spec, (bytes, str)), f"Missing cron registration for {job_id}"
    assert isinstance(next_run_raw, (int, float)), f"Missing or invalid next run entry for {job_id}"
    next_run = float(next_run_raw)
    parsed = _parse_cron_spec(raw_spec)
    if expected_cron is not None:
        assert parsed.get("cron") == expected_cron
    return parsed, next_run


def _wait_for_cron_enqueue_event(
    redis_backend: RedisBackend,
    cron_job_id: str,
    timeout_seconds: int = CRON_JOB_TIMEOUT_SECONDS,
) -> str:
    redis_conn = _redis_conn(redis_backend)
    result: tuple[bytes, bytes] | None = redis_conn.blpop(_cron_enqueue_key(cron_job_id), timeout=timeout_seconds)  # type: ignore[assignment]
    if result is None:
        raise RuntimeError(f"Timed out waiting for cron enqueue event for {cron_job_id}")

    _, rq_job_id = result
    if decoded_job_id := _decode_redis_string(rq_job_id):
        return decoded_job_id
    raise RuntimeError(f"Received empty cron enqueue payload for {cron_job_id}")


@dataclass(frozen=True)
class RqE2EHarness:
    core_client: CoreRequestClient
    redis_backend: RedisBackend

    def queue(self, name: str) -> Queue:
        return Queue(name, connection=_redis_conn(self.redis_backend))

    def create(self, path: str, payload: JsonDict, resource_label: str) -> str:
        response_payload = self.core_client.json_request("POST", path, json_data=payload)
        assert isinstance(response_payload, dict), f"Expected {resource_label} create response to be a dict"
        resource_id = response_payload.get("id")
        assert isinstance(resource_id, str), f"{resource_label} id must be a string"
        assert resource_id, f"{resource_label} id missing"
        return resource_id

    def create_wordlist(
        self,
        name: str,
        link: str,
        usage: int,
        description: str = "E2E",
    ) -> str:
        return self.create(
            "/config/word-lists",
            {"name": name, "description": description, "usage": usage, "link": link},
            "wordlist",
        )

    def gather_wordlist(self, wordlist_id: str) -> JsonDict:
        gather_job_id = f"gather_word_list_{wordlist_id}"
        previous_result_id = _get_latest_result_marker(self.redis_backend, gather_job_id)
        self.core_client.post(f"/config/word-lists/gather/{wordlist_id}")
        _wait_for_next_job_result(self.redis_backend, gather_job_id, previous_result_id)
        wordlist = self.core_client.json_request("GET", f"/config/word-lists/{wordlist_id}")
        assert isinstance(wordlist, dict), f"Expected wordlist payload to be a dict, got {type(wordlist)!r}"
        return wordlist

    def create_osint_source(self, payload: JsonDict) -> str:
        return self.create("/config/osint-sources", payload, "osint source")

    def update_osint_source(self, source_id: str, payload: JsonDict) -> JsonDict:
        response_payload = self.core_client.json_request("PATCH", f"/config/osint-sources/{source_id}", json_data=payload)
        assert isinstance(response_payload, dict), "Expected osint source update response to be a dict"
        return response_payload

    def create_bot(self, payload: JsonDict) -> str:
        return self.create("/config/bots", payload, "bot")

    def update_bot(self, bot_id: str, payload: JsonDict) -> JsonDict:
        response_payload = self.core_client.json_request("PUT", f"/config/bots/{bot_id}", json_data=payload)
        assert isinstance(response_payload, dict), "Expected bot update response to be a dict"
        return response_payload

    def create_news_item(self, payload: JsonDict) -> JsonDict:
        response_payload = self.core_client.json_request("POST", "/assess/news-items", json_data=payload)
        assert isinstance(response_payload, dict), "Expected news item create response to be a dict"
        return response_payload

    def task_result(self, task_id: str) -> JsonDict:
        task_result = self.core_client.json_request("GET", f"/tasks/{task_id}")
        assert isinstance(task_result, dict), f"Expected task result to be a dict, got {type(task_result)!r}"
        return task_result

    def wait_for_job_result(self, job_id: str, timeout_seconds: int = DEFAULT_JOB_TIMEOUT_SECONDS) -> Result:
        return _wait_for_job_result(self.redis_backend, job_id, timeout_seconds=timeout_seconds)

    def assert_cron_registration(
        self,
        job_id: str,
        expected_cron: str | None = None,
    ) -> tuple[dict[str, Any], float]:
        return _assert_cron_registration(self.redis_backend, job_id, expected_cron=expected_cron)

    def force_cron_job_due(self, job_id: str) -> float:
        due = time.time()
        _redis_conn(self.redis_backend).zadd(CRON_NEXT_KEY, {job_id: due})
        return due

    def wait_for_cron_task_result(
        self,
        cron_job_id: str,
        timeout_seconds: int = CRON_JOB_TIMEOUT_SECONDS,
    ) -> tuple[str, JsonDict]:
        run_job_id = _wait_for_cron_enqueue_event(self.redis_backend, cron_job_id, timeout_seconds=timeout_seconds)
        self.wait_for_job_result(run_job_id, timeout_seconds=timeout_seconds)
        return run_job_id, self.task_result(run_job_id)


@pytest.fixture
def rq_harness(
    core_request_client: CoreRequestClient,
    redis_backend: RedisBackend,
) -> RqE2EHarness:
    return RqE2EHarness(core_client=core_request_client, redis_backend=redis_backend)


@pytest.mark.e2e_ci
def test_spawned_worker_publishes_started_and_finished_states(
    worker_process,
    docker_compose_command: str,
    docker_compose_file: str,
    docker_compose_project_name: str,
):
    result = subprocess.run(
        [
            *shlex.split(docker_compose_command),
            "-p",
            docker_compose_project_name,
            "-f",
            docker_compose_file,
            "exec",
            "-T",
            "worker",
            "/tmp/.venv/bin/python",
            "-c",
            "from tests.spawned_task_events import check_spawned_worker_notifications; check_spawned_worker_notifications()",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"Spawned-worker lifecycle check failed:\n{result.stdout}\n{result.stderr}"


@pytest.mark.e2e_ci
def test_my_tasks_refreshes_live_status(logged_in_page, forward_console_and_page_errors, rq_harness: RqE2EHarness, api_header):
    page = logged_in_page
    page.clock.install()
    core = rq_harness.core_client
    user = next(user for user in core.json_request("GET", "/config/users")["items"] if user["username"] == "admin")
    queue = rq_harness.queue("bots")
    blocker = queue.create_job("worker.bots.bot_tasks.bot_task")
    blocker.save()
    job = queue.enqueue(
        "worker.bots.bot_tasks.bot_task",
        depends_on=blocker,
        meta={"user_id": user["id"], "name": "Story summary", "worker_type": "SUMMARY_BOT"},
    )
    later_task_id = f"{job.id}-later"
    task_base_url = url_for("user.tasks", _external=True)
    task_url = url_for("user.tasks", search=job.id, order="last_run_asc", limit=5, page=1, _external=True)
    task_requests = []
    page.on("request", lambda request: task_requests.append(request) if request.url.startswith(task_base_url) else None)
    try:
        # A deferred job keeps these short-lived states observable without pausing shared workers.
        page.goto(task_url)
        row = page.get_by_test_id("user-task-row").filter(has_text=job.id)
        expect(row).to_contain_text("Queued")
        expect(row).to_contain_text("Story summary")
        page.evaluate("window.tasksDocument = document")
        task_requests.clear()
        page.clock.fast_forward(11000)
        page.wait_for_timeout(100)
        assert task_requests == []
        with queue.connection.pipeline() as pipeline:
            Execution.create(job, ttl=300, pipeline=pipeline)
            job.prepare_for_execution("task-monitor", pipeline=pipeline)
            pipeline.execute()
        # The isolated E2E stack omits the broker; dispatch its domain event at the browser boundary.
        page.evaluate("document.dispatchEvent(new CustomEvent('realtime:task.changed'))")
        expect(row).to_contain_text("Running")
        core.post(
            "/tasks",
            headers=api_header,
            authenticated=False,
            json_data={
                "id": job.id,
                "task": "bot_task",
                "user_id": user["id"],
                "worker_type": "SUMMARY_BOT",
                "status": "SUCCESS",
                "result": {"message": "Summary completed"},
            },
        )
        page.evaluate("document.dispatchEvent(new CustomEvent('realtime:task.changed'))")
        expect(row).to_contain_text("Success")
        expect(row).to_contain_text("Summary completed")
        expect(page.get_by_test_id("user-task-row")).to_have_count(1)
        core.post(
            "/tasks",
            headers=api_header,
            authenticated=False,
            json_data={
                "id": later_task_id,
                "task": "bot_task",
                "user_id": user["id"],
                "worker_type": "SUMMARY_BOT",
                "status": "SUCCESS",
                "result": {"message": "Another summary completed"},
            },
        )
        page.evaluate("document.dispatchEvent(new CustomEvent('realtime:task.changed'))")
        expect(page.get_by_test_id("user-task-row")).to_have_count(2)
        core.delete(f"/tasks/{later_task_id}")
        page.evaluate("document.dispatchEvent(new CustomEvent('realtime:resync'))")
        expect(page.get_by_test_id("user-task-row")).to_have_count(1)
        expect(page.locator("#user-tasks-table-container-search")).to_have_value(job.id)
        expect(page).to_have_url(task_url)
        assert page.evaluate("window.tasksDocument === document")
        assert len(task_requests) == 4
        assert all(request.url == task_url and request.headers.get("hx-request") == "true" for request in task_requests)

        held_requests = []

        def hold_refresh_and_navigation(route):
            if len(held_requests) < 2:
                held_requests.append(route)
            else:
                route.continue_()

        page.route(f"{task_base_url}?**", hold_refresh_and_navigation)
        with page.expect_request(lambda request: request.url.startswith(task_base_url)):
            page.evaluate("document.dispatchEvent(new CustomEvent('realtime:task.changed'))")
        with page.expect_request(lambda request: request.url.startswith(task_base_url)):
            page.locator("#user-tasks-table-container-search").fill(f"{job.id}-missing")
        deadline = time.monotonic() + 5
        while len(held_requests) < 2 and time.monotonic() < deadline:
            page.wait_for_timeout(10)
        assert len(held_requests) == 2, "Refresh and navigation requests were not both held"
        held_requests[0].abort()
        navigation_response = held_requests[1].fetch()
        page.evaluate("document.dispatchEvent(new CustomEvent('realtime:task.changed'))")
        page.clock.fast_forward(350)
        assert len(task_requests) == 6
        with page.expect_request(lambda request: request.url.startswith(task_base_url)) as queued_refresh:
            held_requests[1].fulfill(response=navigation_response)
        expect(page.get_by_test_id("empty-user-tasks")).to_be_visible()
        assert parse_qs(urlparse(queued_refresh.value.url).query)["search"] == [f"{job.id}-missing"]
        assert page.evaluate("window.tasksDocument === document")
        page.unroute(f"{task_base_url}?**", hold_refresh_and_navigation)
    finally:
        job.delete()
        blocker.delete()
        core.delete(f"/tasks/{job.id}", raise_for_status=False)
        core.delete(f"/tasks/{later_task_id}", raise_for_status=False)


@pytest.mark.e2e_ci
@pytest.mark.parametrize("splitting", ["false", "true"])
def test_url_news_item_creation(logged_in_page, worker_process, rq_harness: RqE2EHarness, splitting):
    page = logged_in_page
    page.goto(url_for("assess.get_news_item", news_item_id="0", _external=True))
    page.get_by_role("button", name="From URL", exact=True).click()
    form = page.locator("#news-item-create-from-url-form")
    expect(form).to_be_visible()
    xpath = form.locator('input[name="parameters[XPATH]"]')
    expect(xpath).to_have_value("")
    assert not xpath.evaluate("element => element.required")
    target = "digest.html" if splitting == "true" else "item1.html"
    source_url = f"http://testdata/{target}?collection={uuid.uuid4()}"
    page.locator("#create-from-url").fill(source_url)
    form.locator('select[name="parameters[DIGEST_SPLITTING]"]').select_option(splitting)
    if splitting == "true":
        assert xpath.evaluate("element => element.required")
        xpath.fill("//main")
        form.locator('input[name="parameters[DIGEST_SPLITTING_LIMIT]"]').fill("1")
    else:
        expect(form.locator('input[name="parameters[DIGEST_SPLITTING_LIMIT]"]')).not_to_be_visible()
    if splitting == "false":
        form.get_by_role("checkbox", name="Collect images").check()
    form.locator('select[name="parameters[BROWSER_MODE]"]').select_option("true")
    form.locator('select[name="parameters[BROWSER_MODE]"]').select_option("false")
    form.locator('select[name="parameters[TLP_LEVEL]"]').select_option("green")
    form.locator("summary").click()
    headers = form.locator('textarea[name="parameters[ADDITIONAL_HEADERS]"]')
    submit_url = url_for("assess.create_news_item", _external=True)
    if splitting == "false":
        headers.fill("invalid JSON")
        with page.expect_response(submit_url) as response_info:
            form.get_by_role("button", name="Create from URL", exact=True).click()
        assert response_info.value.status == 400
        expect(page.locator("#notification-bar")).to_contain_text("Additional headers")
        expect(form).to_be_visible()
        expect(page.locator("#create-from-url")).to_have_value(source_url)
        expect(headers).to_have_value("invalid JSON")
        dismiss_notifications(page)
    headers.fill('{"X-Collection-Test": "browser-workflow"}')
    # Keep the first status read pending even when the local worker finishes immediately.
    status_url = "**/news-item/fetch/*"
    page.route(status_url, lambda route: route.fulfill(status=204), times=1)
    with page.expect_response(status_url) as initial_check, page.expect_response(submit_url) as submission:
        form.get_by_role("button", name="Create from URL", exact=True).click()
    assert submission.value.status == 202
    fetch_id = initial_check.value.url.rsplit("/", 1)[1]
    rq_harness.wait_for_job_result(f"url_import_{fetch_id}")
    check_status = form.get_by_role("button", name="Check status", include_hidden=True)
    if splitting == "true":
        check_status.click()
    else:
        page.evaluate("document.documentElement.dataset.realtimeConnected = 'true'")
        expect(check_status).to_be_hidden()
        page.evaluate("document.dispatchEvent(new CustomEvent('realtime:task.changed'))")
    page.wait_for_url("**/story/*/edit")
    story_id = page.url.split("/story/")[1].split("/")[0]
    try:
        story = rq_harness.core_client.json_request("GET", f"/assess/stories/{story_id}")
        assert len(story["news_items"]) == 1
        item = story["news_items"][0]
        assert "fixture" in item["content"].lower()
        assert item["link"] == ("http://testdata/item1.html?linked=first" if splitting == "true" else source_url)
        assert {"key": "TLP", "value": "green"} in item["attributes"]
    finally:
        rq_harness.core_client.delete(f"/assess/stories/{story_id}", raise_for_status=False)


@pytest.mark.e2e_ci
def test_rq_wordlist_queue_flow(
    worker_process: None,
    rq_harness: RqE2EHarness,
    wordlist_server: str,
) -> None:
    wordlist_id = rq_harness.create_wordlist(name="E2E Wordlist", link=wordlist_server, usage=0)
    payload = rq_harness.gather_wordlist(wordlist_id)
    assert (payload.get("entry_count") or 0) > 0


@pytest.mark.e2e_ci
def test_rq_cleanup_token_blacklist(
    worker_process: None,
    rq_harness: RqE2EHarness,
) -> None:
    queue = rq_harness.queue("misc")
    job_id = f"e2e_cleanup_token_blacklist_{int(time.time())}"

    queue.enqueue("worker.misc.misc_tasks.cleanup_token_blacklist", job_id=job_id)

    rq_harness.wait_for_job_result(job_id)
    payload = rq_harness.task_result(job_id)
    assert payload.get("status") == "SUCCESS"


@pytest.mark.e2e_ci
@pytest.mark.skipif(bool(external_core_api_url() or external_frontend_base_url()), reason="Collector stop requires an isolated instance")
def test_emergency_collector_stop(logged_in_page, worker_process, rq_harness: RqE2EHarness, rss_server: str):
    page = logged_in_page
    dashboard = page.context.new_page()
    editor = page.context.new_page()
    # The isolated stack omits Centrifugo. Pass its publication envelope through the browser subscriber.
    dashboard.add_init_script("""
        window.EventSource = class extends EventTarget {
            constructor() { super(); window.collectorEvents = this; }
            close() {}
        };
    """)
    dashboard_url = url_for("admin.dashboard", _external=True)

    def enable_realtime(route):
        response = route.fetch()
        route.fulfill(response=response, body=response.text().replace('data-realtime-enabled="false"', 'data-realtime-enabled="true"'))

    dashboard.route(dashboard_url, enable_realtime)

    def deliver_change(event_type):
        dashboard.evaluate(
            """type => window.collectorEvents.dispatchEvent(new MessageEvent("message", {
            data: JSON.stringify({pub: {data: {v: 1, type, change: "updated"}}})
        }))""",
            event_type,
        )

    dashboard.goto(url_for("admin.dashboard", _external=True))
    editor.goto(url_for("assess.get_news_item", news_item_id="0", _external=True))
    editor.get_by_role("button", name="From URL", exact=True).click()
    editor.locator("#create-from-url").fill("https://example.invalid/article")
    page.goto(url_for("admin.osint_sources", _external=True))

    source_id = rq_harness.create_osint_source(
        {"name": "Stop preview check", "type": "RSS_COLLECTOR", "parameters": {"FEED_URL": rss_server, "REFRESH_INTERVAL": "0 0 1 1 *"}}
    )
    preview = page.context.new_page()
    collectors = rq_harness.queue("collectors")
    active = collectors.enqueue("time.sleep", 90, job_timeout=100)
    deadline = time.monotonic() + 15
    while not active.is_started and time.monotonic() < deadline:
        time.sleep(0.1)
    assert active.is_started
    preview.goto(url_for("admin.osint_source_preview", osint_source_id=source_id, _external=True))
    expect(preview.locator("#source_preview")).to_contain_text("currently being processed")
    # A failed refresh must replace the waiting message and stop polling.
    missing_preview = url_for("admin.osint_source_preview", osint_source_id="missing", _external=True)
    preview.route(preview.url, lambda route: route.fulfill(response=route.fetch(url=missing_preview)), times=1)
    preview.evaluate("document.dispatchEvent(new CustomEvent('realtime:resync'))")
    expect(preview.locator("#source_preview")).to_have_text("Preview unavailable.")
    try:
        with (
            editor.expect_response("**/news-item/fetch/*") as initial_check,
            editor.expect_response(url_for("assess.create_news_item", _external=True)) as submission,
        ):
            editor.locator("#collect-url-submit").click()
        assert submission.value.status == 202
        expect(editor.locator("#url-import-controls")).to_contain_text("Collecting articles")
        dashboard.get_by_role("button", name="Stop collectors", exact=True).click()
        expect(dashboard.locator(".swal2-popup")).to_contain_text("until an administrator selects Resume collectors")
        dashboard.locator(".swal2-confirm").click()
        fetch_id = initial_check.value.url.rsplit("/", 1)[1]
        rq_harness.wait_for_job_result(f"url_import_{fetch_id}")
        editor.evaluate("document.dispatchEvent(new CustomEvent('realtime:resync'))")
        expect(editor.locator("#url-import-controls")).to_contain_text("Collection is stopped")
        active.latest_result(timeout=15)
        assert active.is_stopped
        # Hold a registry entry until both open pages have observed a pending interruption.
        with collectors.connection.pipeline() as pipe:
            execution = Execution.create(active, ttl=60, pipeline=pipe)
            pipe.execute()
        try:
            dashboard.evaluate("window.originalDashboard = document.querySelector('#dashboard')")
            deliver_change("collectors.changed")
            expect(dashboard.locator("#collector-status")).to_contain_text("Active jobs may still fetch")
            page.get_by_role("button", name="Refresh status").click()
            expect(page.locator("#collector-status")).to_contain_text("Active jobs may still fetch")
        finally:
            with collectors.connection.pipeline() as pipe:
                execution.delete(active, pipe)
                pipe.execute()
        deliver_change("scheduler.changed")
        expect(dashboard.get_by_role("button", name="Resume collectors", exact=True)).to_be_visible()
        page.get_by_role("button", name="Refresh status").click()
        expect(page.get_by_role("button", name="Resume collectors", exact=True)).to_be_visible()
        rq_harness.update_osint_source(source_id, {"parameters": {"FEED_URL": rss_server, "REFRESH_INTERVAL": "0 5 1 1 *"}})

        expect(editor.locator("#create-from-url")).to_have_value("https://example.invalid/article")
        editor.reload()
        expect(editor.get_by_role("button", name="From URL", exact=True)).to_be_disabled()
        expect(editor.get_by_role("button", name="From file", exact=True)).to_be_enabled()

        page.get_by_role("button", name="Resume collectors", exact=True).click()
        page.locator(".swal2-confirm").click()
        expect(page.get_by_role("button", name="Stop collectors", exact=True)).to_be_visible()
        deliver_change("collectors.changed")
        expect(dashboard.get_by_role("button", name="Stop collectors", exact=True)).to_be_visible()
        expect(dashboard.locator("#collector-status")).not_to_contain_text("status unavailable")
        assert dashboard.evaluate("window.originalDashboard === document.querySelector('#dashboard')")
        stop_url = url_for("admin.change_collector_state", action="stop", force="true", _external=True)
        dashboard.route(
            stop_url,
            lambda route: route.fulfill(
                status=400, content_type="text/html", body='<section id="notification-bar">Invalid collector action.</section>'
            ),
            times=1,
        )
        dashboard.get_by_role("button", name="Stop collectors", exact=True).click()
        dashboard.locator(".swal2-confirm").click()
        expect(dashboard.locator("#notification-bar")).to_have_text("Invalid collector action.")
        expect(dashboard.get_by_role("button", name="Stop collectors", exact=True)).to_be_visible()
        rq_harness.assert_cron_registration(f"osint_source_{source_id}", expected_cron="0 5 1 1 *")
    finally:
        rq_harness.core_client.post("/settings/collectors/resume", raise_for_status=False)
        rq_harness.core_client.delete(f"/config/osint-sources/{source_id}", params={"force": "true"})
        dashboard.close()
        editor.close()
        preview.close()


@pytest.mark.e2e_ci
@pytest.mark.skipif(bool(external_core_api_url() or external_frontend_base_url()), reason="Collector stop requires an isolated instance")
def test_read_saved_content_without_contacting_stopped_source(
    logged_in_page,
    worker_process,
    rq_harness: RqE2EHarness,
    rss_server,
    docker_compose_command,
    docker_compose_file,
    docker_compose_project_name,
):
    marker = uuid.uuid4().hex
    feed_url = f"{rss_server}?probe={marker}"
    source_id = rq_harness.create_osint_source(
        {"name": f"Saved preview {marker}", "type": "RSS_COLLECTOR", "parameters": {"FEED_URL": feed_url, "REFRESH_INTERVAL": "0 0 1 1 *"}}
    )
    title = f"Stored news {marker}"
    item = rq_harness.create_news_item({"title": title, "content": "Saved text", "source": "manual", "link": feed_url})
    core = rq_harness.core_client
    page = logged_in_page
    preview_url = url_for("admin.osint_source_preview", osint_source_id=source_id, _external=True)

    def source_requests():
        return compose_logs(docker_compose_command, docker_compose_file, "testdata", project_name=docker_compose_project_name).count(marker)

    try:
        preview_job = core.json_request("POST", f"/config/osint-sources/{source_id}/preview")
        rq_harness.wait_for_job_result(preview_job["id"])
        requests_before_stop = source_requests()
        assert requests_before_stop > 0
        core.post("/settings/collectors/stop")
        page.goto(preview_url)
        expect(page.locator("#source_preview")).to_contain_text("Fixture Item")
        page.goto(url_for("assess.get_news_item", news_item_id=item["news_item_ids"][0], _external=True))
        expect(page.locator('input[name="title"]')).to_have_value(title)
        assert source_requests() == requests_before_stop
    finally:
        core.post("/settings/collectors/resume", raise_for_status=False)
        core.delete(f"/assess/stories/{item['story_id']}", raise_for_status=False)
        core.delete(f"/config/osint-sources/{source_id}", params={"force": "true"})


@pytest.mark.e2e_ci
def test_rq_scheduled_collector_cron(
    worker_process: None,
    cron_process: None,
    rq_harness: RqE2EHarness,
    rss_server: str,
) -> None:
    cron_expression = "*/1 * * * *"
    source_payload = {
        "name": "E2E RSS Source",
        "description": "E2E RSS source for scheduled collector test",
        "type": "RSS_COLLECTOR",
        "parameters": {
            "FEED_URL": rss_server,
            "REFRESH_INTERVAL": cron_expression,
        },
    }
    source_id = rq_harness.create_osint_source(source_payload)
    cron_job_id = f"osint_source_{source_id}"
    rq_harness.assert_cron_registration(cron_job_id, expected_cron=cron_expression)

    # Only the disposable E2E broker is flushed; Core stays running throughout recovery.
    redis_conn = _redis_conn(rq_harness.redis_backend)
    redis_conn.flushall()
    deadline = time.monotonic() + CRON_JOB_TIMEOUT_SECONDS
    while not redis_conn.hexists("rq:cron:def", cron_job_id) and time.monotonic() < deadline:
        time.sleep(0.1)
    rq_harness.assert_cron_registration(cron_job_id, expected_cron=cron_expression)
    assert redis_conn.hexists("rq:cron:def", "cleanup_task_history")
    forced_due_timestamp = rq_harness.force_cron_job_due(cron_job_id)

    _, payload = rq_harness.wait_for_cron_task_result(cron_job_id)
    status = payload.get("status")
    assert status in {"SUCCESS", "NOT_MODIFIED"}
    result = payload.get("result") or {}
    result_message = result.get("message") if isinstance(result, dict) else result
    if status == "SUCCESS":
        assert source_payload["name"] in (result_message or "")
    else:
        assert isinstance(result, dict)
        assert result.get("reason") == "collector_not_modified"
    _, next_run_after_execution = rq_harness.assert_cron_registration(cron_job_id, expected_cron=cron_expression)
    assert next_run_after_execution > forced_due_timestamp


@pytest.mark.e2e_ci
def test_rq_scheduled_task_history_cleanup_cron(
    worker_process: None,
    cron_process: None,
    rq_harness: RqE2EHarness,
) -> None:
    cron_job_id = "cleanup_task_history"
    rq_harness.assert_cron_registration(cron_job_id, expected_cron="0 3 * * *")
    forced_due_timestamp = rq_harness.force_cron_job_due(cron_job_id)

    _, payload = rq_harness.wait_for_cron_task_result(cron_job_id)
    assert payload.get("status") == "SUCCESS"
    assert payload.get("task") == cron_job_id
    _, next_run_after_execution = rq_harness.assert_cron_registration(cron_job_id, expected_cron="0 3 * * *")
    assert next_run_after_execution > forced_due_timestamp


@pytest.mark.e2e_ci
def test_rq_osint_cron_update_immediately_refreshes_next_run(
    rq_harness: RqE2EHarness,
    rss_server: str,
) -> None:
    # Core updates the Redis cron registration synchronously; no running cron scheduler is needed for this check.
    initial_cron = "0 0 1 1 *"
    updated_cron = "*/1 * * * *"

    create_payload = {
        "name": "E2E Cron Reload Source",
        "description": "E2E source for cron update reload behavior",
        "type": "RSS_COLLECTOR",
        "parameters": {
            "FEED_URL": rss_server,
            "REFRESH_INTERVAL": initial_cron,
        },
    }
    source_id = rq_harness.create_osint_source(create_payload)
    job_id = f"osint_source_{source_id}"

    registered_spec, initial_next = rq_harness.assert_cron_registration(job_id, expected_cron=initial_cron)
    assert registered_spec.get("cron") == initial_cron

    update_payload = {"parameters": {"REFRESH_INTERVAL": updated_cron}}
    rq_harness.update_osint_source(source_id, update_payload)

    updated_spec, next_after_update = rq_harness.assert_cron_registration(job_id, expected_cron=updated_cron)
    assert updated_spec.get("cron") == updated_cron
    assert next_after_update != initial_next, "Expected scheduler to immediately recompute rq:cron:next after cron spec update"


@pytest.mark.e2e_ci
def test_rq_scheduled_wordlist_bot_cron(
    worker_process: None,
    cron_process: None,
    rq_harness: RqE2EHarness,
    wordlist_server: str,
) -> None:
    story_suffix = uuid.uuid4().hex

    rq_harness.create_news_item(
        {
            "title": f"E2E Story with alpha {story_suffix}",
            "source": "e2e",
            "content": "This story contains alpha to be tagged.",
            "review": "",
            "author": "e2e",
            "link": f"http://example.local/story/{story_suffix}",
            "language": "en",
            "published": "2026-02-09T12:00:00",
            "collected": "2026-02-09T12:00:00",
        }
    )
    wordlist_id = rq_harness.create_wordlist(name="E2E Tagging Wordlist", link=wordlist_server, usage=4)
    payload = rq_harness.gather_wordlist(wordlist_id)
    assert (payload.get("entry_count") or 0) > 0

    cron_expression = "*/1 * * * *"
    bots_payload = rq_harness.core_client.json_request("GET", "/config/bots")
    assert isinstance(bots_payload, dict), "Expected bot list response to be a dict"
    wordlist_bot = next((item for item in bots_payload.get("items", []) if str(item.get("type", "")).upper() == "WORDLIST_BOT"), None)
    assert isinstance(wordlist_bot, dict), "Expected preseeded WORDLIST_BOT"
    bot_id = str(wordlist_bot["id"])
    bot_payload = {
        "name": wordlist_bot["name"],
        "description": wordlist_bot.get("description", ""),
        "type": wordlist_bot["type"],
        "parameters": {
            **wordlist_bot.get("parameters", {}),
            "REFRESH_INTERVAL": cron_expression,
        },
    }
    rq_harness.update_bot(bot_id, bot_payload)
    cron_job_id = f"bot_{bot_id}"
    rq_harness.assert_cron_registration(cron_job_id, expected_cron=cron_expression)
    forced_due_timestamp = rq_harness.force_cron_job_due(cron_job_id)

    _, payload = rq_harness.wait_for_cron_task_result(cron_job_id)
    assert payload.get("status") == "SUCCESS"
    assert payload.get("task") == f"bot_{bot_id}"
    _, next_run_after_execution = rq_harness.assert_cron_registration(cron_job_id, expected_cron=cron_expression)
    assert next_run_after_execution > forced_due_timestamp


@pytest.mark.e2e_ci
def test_endpoint_check_marks_bot_and_health(worker_process: None, rq_harness: RqE2EHarness, logged_in_page) -> None:
    endpoint = rq_harness.core_client.json_request(
        "POST",
        "/settings/llm-endpoints",
        json_data={"name": f"Endpoint check {uuid.uuid4().hex}", "base_url": "http://127.0.0.1:1/v1", "timeout": 1, "enabled": True},
    )
    endpoint_id = endpoint["id"]
    bot_id = rq_harness.create_bot(
        {
            "name": f"Endpoint check {uuid.uuid4().hex}",
            "type": "nlp_bot",
            "parameters": {"LLM_ENDPOINT": endpoint_id},
        }
    )
    route = f"/config/bots/{bot_id}"
    try:
        deadline = time.monotonic() + 30
        while True:
            bot = rq_harness.core_client.json_request("GET", route)
            if bot["endpoint_health"]["status"] == "down":
                break
            assert time.monotonic() < deadline, "Worker did not report endpoint failure"
            time.sleep(0.2)
        response = rq_harness.core_client.get("/health", raise_for_status=False)
        assert response.status_code == 503
        assert response.json()["services"]["worker_endpoints"] == "down"
        failed = rq_harness.core_client.json_request("GET", "/config/bots?state=failure")
        assert bot_id in {item["id"] for item in failed["items"]}
        page = logged_in_page
        page.goto(url_for("admin.dashboard", _external=True))
        processing = page.locator("#sidebar details").filter(has=page.get_by_test_id("admin-menu-Bot"))
        expect(processing).to_have_attribute("open", "")
        expect(processing.locator("summary .badge-error")).to_be_visible()
        page.get_by_test_id("admin-menu-Bot-errors").click()
        expect(page).to_have_url(url_for("admin.bots", state="failure", _external=True))
        expect(page.get_by_test_id("admin-menu-Bot")).to_have_attribute("aria-current", "page")
        rq_harness.core_client.post(f"/settings/llm-endpoints/{endpoint_id}", json_data={"enabled": False})
        assert rq_harness.core_client.json_request("GET", route)["endpoint_health"]["status"] == "disabled"
        assert rq_harness.core_client.get("/health", raise_for_status=False).json()["services"]["worker_endpoints"] == "n/a"
        failed = rq_harness.core_client.json_request("GET", "/config/bots?state=failure")
        assert bot_id not in {item["id"] for item in failed["items"]}
        rq_harness.core_client.patch(route, json_data={"enabled": False})
        assert rq_harness.core_client.json_request("GET", route)["endpoint_health"] is None
    finally:
        rq_harness.core_client.delete(route)
        rq_harness.core_client.post(f"/settings/llm-endpoints/{endpoint_id}/delete", json_data={})
