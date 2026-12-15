from typing import Any

import pytest
import requests
from flask import url_for

from frontend.__init__ import create_app
from frontend.cache import add_user_to_cache
from frontend.config import Config


CONVERSATION_ID = "01981234-5678-7abc-8def-0123456789ab"
MESSAGE_ID = "01981234-5678-7abc-8def-0123456789ac"


def _conversation(answer: str = "Summary") -> dict[str, Any]:
    now = "2026-06-11T23:30:00Z"
    return {
        "id": CONVERSATION_ID,
        "title": "Vienna incidents",
        "created": now,
        "updated": now,
        "messages": [
            {
                "id": MESSAGE_ID,
                "role": "assistant",
                "content": answer,
                "created": now,
                "search_result": {
                    "filters": {"source": ["source-one", "source-two"], "range": "last7"},
                    "total_count": 12,
                    "story_ids": ["story-one"],
                },
            }
        ],
    }


@pytest.fixture(scope="session")
def app():
    return create_app({"TESTING": True, "DEBUG": True, "SERVER_NAME": "localhost", "CHAT_ENABLED": True})


@pytest.mark.parametrize(
    ("timezone", "expected_timestamp"),
    [
        ("UTC", "11. June 2026 23:30"),
        ("Europe/Vienna", "12. June 2026 01:30"),
        ("America/New_York", "11. June 2026 19:30"),
    ],
)
def test_chat_history_escapes_answers_and_builds_doseq_assess_link(
    authenticated_client_basic,
    auth_user_basic,
    responses,
    timezone,
    expected_timestamp,
):
    user = auth_user_basic.model_copy(update={"profile": auth_user_basic.profile.model_copy(update={"timezone": timezone})})
    add_user_to_cache(user.model_dump(mode="json"))
    conversation = _conversation('<img src=x onerror="alert(1)">\nSecond line')
    responses.get(f"{Config.TARANIS_CORE_URL}/chat/conversations", json={"items": [conversation]}, status=200)
    responses.get(f"{Config.TARANIS_CORE_URL}/chat/conversations/{CONVERSATION_ID}", json=conversation, status=200)

    response = authenticated_client_basic.get(url_for("chat.conversation", conversation_id=CONVERSATION_ID))

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "&lt;img src=x onerror=&#34;alert(1)&#34;&gt;" in body
    assert '<img src=x onerror="alert(1)">' not in body
    assert "source=source-one&amp;source=source-two&amp;range=last7" in body
    assert "View 12 matching stories in Assess" in body
    assert '<time datetime="2026-06-11T23:30:00Z"' in body
    assert f">{expected_timestamp}</time>" in body
    assert 'data-testid="nav-chat"' in body
    assert 'hx-indicator="#chat-answer-loading"' in body
    assert 'data-testid="chat-answer-loading"' in body
    assert 'name="turn_id"' in body
    assert "!event.shiftKey && !event.isComposing" in body
    assert '<button id="chat-send" type="submit" class="btn btn-primary" data-testid="chat-send">Send</button>' in body


def test_new_chat_pushes_conversation_url(authenticated_client_basic, responses, app, monkeypatch):
    conversation = _conversation("Evidence [V1], also [G1]. Another source [V2].")
    monkeypatch.setitem(app.config, "HRAG_ENABLED", True)
    conversation["messages"][0]["mode"] = "hrag"
    source = {"story_id": "story", "news_item_id": "item", "title": "Evidence title", "fingerprint": "fingerprint"}
    conversation["messages"][0]["hrag_result"] = {
        "evidence": [
            {**source, "citation": "G1", "index_id": "index", "branch": "graph", "quote": "<script>private()</script>"},
            {**source, "citation": "V1", "index_id": "embedding-index", "branch": "vector", "chunk_index": 0, "quote": "Supporting passage"},
            {
                "citation": "V2",
                "index_id": "other-index",
                "fingerprint": "other-fingerprint",
                "branch": "vector",
                "chunk_index": 0,
                "news_item_id": "other-item",
                "story_id": "story",
                "title": "Other source",
                "quote": "Another passage",
            },
        ],
        "notices": ["Partial evidence"],
    }
    responses.post(
        f"{Config.TARANIS_CORE_URL}/chat/conversations",
        json={"conversation": conversation},
        status=201,
    )
    responses.get(f"{Config.TARANIS_CORE_URL}/chat/conversations", json={"items": [conversation], "hrag_available": True}, status=200)

    response = authenticated_client_basic.post(url_for("chat.send_message"), data={"content": "Vienna", "mode": "hrag"})

    assert response.status_code == 200
    assert response.headers["HX-Push-Url"] == url_for("chat.conversation", conversation_id=CONVERSATION_ID)
    assert 'data-testid="chat-message-assistant"' in response.get_data(as_text=True)
    assert ">11. June 2026 23:30</time>" in response.get_data(as_text=True)
    assert 'name="mode"' in response.text and '<option value="hrag" selected' in response.text
    assert "&lt;script&gt;private()&lt;/script&gt;" in response.text
    assert "Partial evidence" in response.text
    assert response.text.count('title="Evidence title">[1]</a>') == 2
    assert response.text.count(">[1] Evidence title</a>") == 2
    assert 'title="Other source">[2]</a>' in response.text
    assert ">[2] Other source</a>" in response.text
    assert "[G1]" not in response.text and "[V1]" not in response.text and "[V2]" not in response.text
    assert 'data-testid="chat-hrag-evidence"' in response.text
    assert '"mode": "hrag"' in responses.calls[0].request.body.decode()


def test_unavailable_hrag_disables_the_mode_switch(authenticated_client_basic, responses, app, monkeypatch):
    monkeypatch.setitem(app.config, "HRAG_ENABLED", True)
    # Core reports that neither pgvector nor FalkorDB is available.
    responses.get(f"{Config.TARANIS_CORE_URL}/chat/conversations", json={"items": [], "hrag_available": False}, status=200)

    response = authenticated_client_basic.get(url_for("chat.index"))

    assert response.status_code == 200
    assert 'disabled aria-describedby="chat-hrag-unavailable"' in response.text
    assert '<option value="chat" selected' in response.text
    assert 'data-testid="chat-hrag-unavailable"' in response.text


def test_chat_provider_error_keeps_draft_retryable(authenticated_client_basic, responses, app, monkeypatch):
    monkeypatch.setitem(app.config, "HRAG_ENABLED", True)
    responses.post(
        f"{Config.TARANIS_CORE_URL}/chat/conversations",
        json={"error": "Chat provider request failed"},
        status=502,
    )
    responses.post(
        f"{Config.TARANIS_CORE_URL}/chat/conversations",
        json={"error": "Turn already saved", "code": "turn_id_reused"},
        status=409,
    )
    responses.get(f"{Config.TARANIS_CORE_URL}/chat/conversations", json={"items": []}, status=200)

    draft = {"content": "Retry me", "turn_id": MESSAGE_ID, "mode": "hrag"}
    response = authenticated_client_basic.post(url_for("chat.send_message"), data=draft)

    body = response.get_data(as_text=True)
    assert response.status_code == 200
    assert "Chat provider request failed" in body
    assert ">Retry me</textarea>" in body
    assert MESSAGE_ID in body and '<option value="hrag" selected' in body
    assert 'disabled aria-describedby="chat-hrag-unavailable"' not in body

    draft.update(content="Edited draft", mode="chat")
    response = authenticated_client_basic.post(url_for("chat.send_message"), data=draft)
    assert ">Edited draft</textarea>" in response.text and MESSAGE_ID not in response.text


def test_delete_chat_refreshes_history(authenticated_client_basic, responses):
    responses.delete(f"{Config.TARANIS_CORE_URL}/chat/conversations/{CONVERSATION_ID}", json={"message": "deleted"}, status=200)
    responses.get(f"{Config.TARANIS_CORE_URL}/chat/conversations", json={"items": []}, status=200)

    response = authenticated_client_basic.delete(url_for("chat.delete_conversation", conversation_id=CONVERSATION_ID))

    assert response.status_code == 200
    assert response.headers["HX-Push-Url"] == url_for("chat.index")
    assert "No saved conversations yet." in response.get_data(as_text=True)


@pytest.mark.parametrize("configured", [False, True])
def test_chat_page_shows_configuration_warning_on_load(authenticated_client_basic, responses, configured):
    responses.get(
        f"{Config.TARANIS_CORE_URL}/chat/conversations",
        json={"items": []} if configured else {"error": "Chat is not configured"},
        status=200 if configured else 503,
    )

    response = authenticated_client_basic.get(url_for("chat.index"))

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert body.count('data-testid="chat-suggestion"') == 4
    assert "Chat cannot inspect collector schedules" in body
    assert ('data-testid="chat-configuration-warning"' in body) is not configured
    if not configured:
        assert "Chat is not configured yet" in body
        assert "Ask an administrator" in body


def test_delete_chat_transport_failure_preserves_workspace(authenticated_client_basic, responses):
    conversation = _conversation()
    responses.delete(
        f"{Config.TARANIS_CORE_URL}/chat/conversations/{CONVERSATION_ID}",
        body=requests.ConnectionError("private transport detail"),
    )
    responses.get(f"{Config.TARANIS_CORE_URL}/chat/conversations/{CONVERSATION_ID}", json=conversation)
    responses.get(f"{Config.TARANIS_CORE_URL}/chat/conversations", json={"items": [conversation]})

    response = authenticated_client_basic.delete(url_for("chat.delete_conversation", conversation_id=CONVERSATION_ID))

    assert response.status_code == 200
    assert "HX-Push-Url" not in response.headers
    assert "Chat request timed out or could not reach core." in response.text
    assert "Summary" in response.text
    assert "private transport detail" not in response.text
