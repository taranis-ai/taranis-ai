from flask import url_for

from frontend.config import Config


def _task_payload(job_id: str = "task-1") -> dict:
    return {
        "id": job_id,
        "job_id": job_id,
        "task": "presenter_task",
        "worker_id": "product-1",
        "worker_type": "pdf_presenter",
        "result": {"message": "Product rendered", "reason": None, "retryable": False},
        "status": "SUCCESS",
        "last_run": "2026-08-05T10:00:00Z",
    }


def test_my_tasks_renders_standard_table_for_basic_user(authenticated_client_basic, responses_mock):
    failed = _task_payload("task-failed")
    failed["status"] = "FAILURE"
    failed["result"] = {"message": "Rendering failed", "reason": "render_failed", "retryable": True}
    warning = _task_payload("task-warning")
    warning["status"] = "WARNING"
    warning["result"]["message"] = (
        "Only 2 entries were considered, in the order provided by the feed (starting at the top). 1 additional entries were skipped."
    )
    queued = {
        "id": "upload",
        "task": "story_import",
        "name": "Import stories",
        "status": "QUEUED",
        "result": {"message": ""},
        "last_run": warning["last_run"],
    }
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/health", status=403, json={"error": "Forbidden"})
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/tasks/user",
        json={"items": [_task_payload(), failed, warning, queued], "total_count": 4},
    )
    with authenticated_client_basic.application.app_context():
        url = url_for("user.tasks")

    response = authenticated_client_basic.get(url)

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "Pdf Presenter" in body
    assert "Product rendered" in body
    assert "Import stories" in body
    assert "Success" in body
    assert "Warning" in body
    assert "badge-warning" in body
    assert warning["result"]["message"] in body
    assert "Failed" in body
    assert "Rendering failed" in body
    assert "Render Failed" in body
    assert "Retryable" in body
    assert 'data-testid="nav-my-tasks"' in body
    assert ">My Tasks</a>" in body
    assert "realtime:task.changed from:document" in body
    assert "realtime:resync from:document" in body
    assert 'id="user-tasks-refresh"' in body
    assert 'hx-trigger="every ' not in body

    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/tasks/user",
        json={"items": [_task_payload()], "total_count": 1, "live_tasks_available": False},
    )
    unavailable = authenticated_client_basic.get(url)
    assert unavailable.status_code == 200
    assert "Product rendered" in unavailable.text
    assert "Live task status is unavailable. Refresh to try again." in unavailable.text
    assert 'hx-trigger="every ' not in unavailable.text

    responses_mock.get(f"{Config.TARANIS_CORE_URL}/tasks/user", json={"items": [], "total_count": 0})
    recovered = authenticated_client_basic.get(url)
    assert recovered.status_code == 200
    assert "Live task status is unavailable" not in recovered.text
    assert "realtime:task.changed from:document" in recovered.text


def test_my_tasks_forwards_table_query_to_core(authenticated_client_basic, responses_mock, htmx_header):
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/tasks/user",
        json={"items": [_task_payload()], "total_count": 1},
    )
    with authenticated_client_basic.application.app_context():
        url = url_for("user.tasks", search="render", page=2, limit=5, order="last_run_asc")

    response = authenticated_client_basic.get(url, headers=htmx_header)

    assert response.status_code == 200
    assert 'id="user-tasks-table-container"' in response.get_data(as_text=True)
    core_call = responses_mock.calls[-1]
    assert core_call.request.params == {
        "search": "render",
        "page": "2",
        "limit": "5",
        "order": "last_run_asc",
    }

    for headers in ({}, htmx_header):
        invalid = authenticated_client_basic.get(
            url.split("?")[0], query_string={"search": "render", "page": "abc", "limit": -1, "order": "bad"}, headers=headers
        )
        assert invalid.status_code == 200
        assert responses_mock.calls[-1].request.params == {"search": "render", "page": "1", "limit": "20", "order": "last_run_desc"}


def test_my_tasks_renders_empty_state(authenticated_client_basic, responses_mock):
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/tasks/user", json={"items": [], "total_count": 0})
    with authenticated_client_basic.application.app_context():
        url = url_for("user.tasks")

    response = authenticated_client_basic.get(url, headers={"HX-Request": "true", "HX-History-Restore-Request": "true"})

    assert response.status_code == 200
    assert 'data-testid="empty-user-tasks"' in response.get_data(as_text=True)
    assert 'id="my-tasks-page"' in response.get_data(as_text=True)


def test_my_tasks_htmx_failure_returns_sanitized_notification(authenticated_client_basic, htmx_header, monkeypatch):
    def fail_to_load_tasks(*args, **kwargs):
        raise RuntimeError("sensitive task loading details")

    monkeypatch.setattr("frontend.views.user_views.CoreApi.api_get", fail_to_load_tasks)
    with authenticated_client_basic.application.app_context():
        url = url_for("user.tasks")

    response = authenticated_client_basic.get(url, headers=htmx_header)

    assert response.status_code == 500
    body = response.get_data(as_text=True)
    assert "Failed to load tasks." in body
    assert "sensitive task loading details" not in body
