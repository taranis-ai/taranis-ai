import io
import json
import socket
import time
from threading import Event, Thread

import fakeredis
import pytest
import requests
from models.assess import ASSESS_ADVANCED_ASSET_FILTER_KEYS
from urllib3.connection import HTTPConnection
from urllib3.response import HTTPResponse

from core.managers.db_manager import db
from core.model.settings import Settings
from core.model.token_usage import TokenUsage
from core.service.chat import ChatClient, ChatProviderError, ChatProviderTimeoutError, ChatService
from tests.application.support.builders import build_news_item_payload, create_story


def _response(payload: dict, status: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(payload).encode()
    response._content_consumed = True
    return response


def _stream_response(*events: dict) -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "text/event-stream"
    response.raw = io.BytesIO("".join(f"data: {json.dumps(event)}\n\n" for event in events).encode())
    return response


def _chat_response(text: str) -> requests.Response:
    return _response({"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": text}}]})


CHAT_USAGE = {"prompt_tokens": 120, "completion_tokens": 30, "completion_tokens_details": {"reasoning_tokens": 12}, "cost": 0.0000058}
RESPONSES_USAGE = {"input_tokens": 120, "output_tokens": 30, "output_tokens_details": {"reasoning_tokens": 12}, "cost": 0.0000058}


def _chat_stream(*deltas: dict, finish_reason: str = "stop", usage_event: dict | None = None, model: str | None = None) -> requests.Response:
    reported = {"model": model} if model else {}
    response = _stream_response(
        *({"choices": [{"index": 0, "delta": delta, "finish_reason": None}], **reported} for delta in deltas),
        {"choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}], **reported},
        *([usage_event] if usage_event else []),
    )
    response.raw = io.BytesIO(response.raw.read() + b"data: [DONE]\n\n")
    return response


@pytest.fixture(params=["responses", "chat_completions"])
def configured_chat(monkeypatch, request):
    settings = Settings.with_defaults(
        {"chat_llm_base_url": "https://llm.example/v1", "chat_llm_model": "test-model", "chat_llm_api_key": "test-secret"}
    )
    settings["llm_endpoints"]["existing-chat"]["api_formats"] = {request.param: {"model": "test-model"}}
    settings["llm_endpoints"]["existing-chat"]["enabled"] = True
    monkeypatch.setattr(Settings, "get_settings", classmethod(lambda cls: settings))
    monkeypatch.setattr("core.service.chat.queue_manager.queue_manager._redis", fakeredis.FakeRedis())
    return request.param


def test_general_answer_streams_and_is_saved(configured_chat, admin_user, monkeypatch):
    # Without a configured model, the model the provider reports is recorded.
    Settings.get_settings()["llm_endpoints"]["existing-chat"]["api_formats"][configured_chat]["model"] = ""
    sent = []

    def post(*args, **kwargs):
        sent.append(kwargs["json"])
        if configured_chat == "chat_completions":
            return _chat_stream(
                {"content": [{"type": "thinking", "thinking": [{"type": "text", "text": "Private reasoning"}]}]},
                {"content": "Hello "},
                {"content": "there!"},
                # Some providers repeat the choice with an empty delta in the trailing usage chunk.
                usage_event={"choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": None}], "usage": CHAT_USAGE},
                model="provider-model",
            )
        return _stream_response(
            {"type": "response.output_text.delta", "delta": "Hello "},
            {"type": "response.output_text.delta", "delta": "there!"},
            {"type": "response.completed", "response": {"status": "completed", "model": "provider-model", "usage": RESPONSES_USAGE}},
        )

    monkeypatch.setattr(requests, "post", post)
    db.session.execute(db.delete(TokenUsage))
    db.session.commit()

    conversation = ChatService.create_turn(admin_user, "Hello", "turn-id")
    try:
        saved = ChatService.get_conversation(conversation["id"], admin_user)
        assert [message["content"] for message in saved["messages"]] == ["Hello", "Hello there!"]
        assert saved["messages"][-1]["search_result"] is None
        assert ("stream_options" in sent[0]) == (configured_chat == "chat_completions")
        usage = db.session.scalars(db.select(TokenUsage)).one()
        assert (usage.feature, usage.llm_endpoint_id, usage.model) == ("chat", "existing-chat", "provider-model")
        assert (usage.input_tokens, usage.cached_input_tokens, usage.output_tokens, usage.reasoning_tokens) == (120, None, 30, 12)
        assert float(usage.provider_cost) == 0.0000058
        # A disconnected follow-up must not save the partial answer or retry it.
        attempted = []

        def interrupted_post(*args, **kwargs):
            attempted.append(kwargs)
            event = (
                {"choices": [{"index": 0, "delta": {"content": "Partial answer"}, "finish_reason": None}]}
                if configured_chat == "chat_completions"
                else {"type": "response.output_text.delta", "delta": "Partial answer"}
            )
            return _stream_response(event)

        monkeypatch.setattr(requests, "post", interrupted_post)
        with pytest.raises(ChatProviderError):
            ChatService.create_turn(admin_user, "Continue", "interrupted-turn", conversation["id"])
        assert len(attempted) == 1
        assert ChatService.get_conversation(conversation["id"], admin_user)["messages"] == saved["messages"]

        # Failed turns are not counted yet; only the successful turn's call is recorded.
        assert db.session.scalar(db.select(db.func.count()).select_from(TokenUsage)) == 1
    finally:
        ChatService.delete_conversation(conversation["id"], admin_user)
        db.session.execute(db.delete(TokenUsage))
        db.session.commit()


def test_story_search_supplies_context_and_saves_answer(configured_chat, db_persistent_session, admin_user, monkeypatch):
    story = create_story(title="Chat lookup test", news_items=[build_news_item_payload()])
    story_id = story.id
    call = {"type": "function_call", "name": "search_stories", "call_id": "search-1", "arguments": "{}"}
    requests_sent = []

    def post(*args, **kwargs):
        assert kwargs["headers"]["Authorization"] == "Bearer test-secret"
        assert args[0].endswith("/chat/completions" if configured_chat == "chat_completions" else "/responses")
        requests_sent.append(kwargs["json"])
        if len(requests_sent) == 1:
            tool = kwargs["json"]["tools"][0]
            schema = tool["function"]["parameters"] if configured_chat == "chat_completions" else tool["parameters"]
            assert not ASSESS_ADVANCED_ASSET_FILTER_KEYS.intersection(schema["properties"])
            if configured_chat == "chat_completions":
                assert "input" not in kwargs["json"] and "store" not in kwargs["json"]
                assert kwargs["json"]["tools"][0]["function"]["name"] == "search_stories"
                return _chat_stream(
                    {
                        "reasoning_content": "Private planning",
                        "tool_calls": [
                            {"index": 0, "id": "search001", "type": "function", "function": {"name": "search_stories", "arguments": "{"}}
                        ],
                    },
                    {"tool_calls": [{"index": 0, "function": {"arguments": "}"}}]},
                    finish_reason="tool_calls",
                    usage_event={"choices": [], "usage": CHAT_USAGE},
                )
            return _stream_response(
                {"type": "response.completed", "response": {"status": "completed", "output": [call], "usage": RESPONSES_USAGE}}
            )
        if configured_chat == "chat_completions":
            messages = kwargs["json"]["messages"]
            assert messages[-2]["role"] == "assistant"
            assert messages[-2]["reasoning_content"] == "Private planning"
            assert messages[-2]["tool_calls"][0]["function"]["arguments"] == "{}"
            assert messages[-1]["role"] == "tool" and messages[-1]["tool_call_id"] == "search001"
            assert kwargs["json"]["tool_choice"] == "none" and "tools" not in kwargs["json"]
            context = json.loads(messages[-1]["content"])
        else:
            context = json.loads(kwargs["json"]["input"][-1]["output"])
        assert story_id in [item["id"] for item in context["stories"]]
        assert context["total_count"] >= 1
        if configured_chat == "chat_completions":
            return _chat_response("Found your stories.")
        return _response({"output": [{"type": "message", "content": [{"type": "output_text", "text": "Found your stories."}]}]})

    monkeypatch.setattr(requests, "post", post)
    db.session.execute(db.delete(TokenUsage))
    db.session.commit()
    conversation = ChatService.create_turn(admin_user, "Show recent stories", "turn-id")
    try:
        answer = ChatService.get_conversation(conversation["id"], admin_user)["messages"][-1]
        assert answer["content"] == "Found your stories."
        assert story_id in answer["search_result"]["story_ids"]
        assert len(requests_sent) == 2
        # One row per provider call; the answer reported no usage, so its values stay NULL.
        recorded = db.session.scalars(db.select(TokenUsage).order_by(TokenUsage.created, TokenUsage.id)).all()
        assert [(row.input_tokens, row.output_tokens) for row in recorded] == [(120, 30), (None, None)]
    finally:
        ChatService.delete_conversation(conversation["id"], admin_user)
        db_persistent_session.delete(story)
        db_persistent_session.commit()
        db.session.execute(db.delete(TokenUsage))
        db.session.commit()


def test_provider_cannot_submit_unvalidated_asset_filters():
    for key, value in (
        ("asset_id", "asset-1"),
        ("asset_id", None),
        ("asset_group_id", "group-1"),
        ("asset_tag", "production"),
        ("asset_cve_match", "any"),
        ("asset_software_match", "no"),
        ("asset_cvss_min", 0),
        ("asset_cvss_max", 10),
    ):
        with pytest.raises(ChatProviderError):
            ChatService._search_filters(json.dumps({key: value}), {}, set())


def test_answer_works_when_provider_does_not_support_streaming(configured_chat, monkeypatch):
    completion = {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "Hello"}}], "usage": CHAT_USAGE}
    responses = iter(
        [
            _response({}, status=422),
            _response(completion) if configured_chat == "chat_completions" else _response({"output_text": "Hello", "usage": RESPONSES_USAGE}),
        ]
    )
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: next(responses))
    received = []
    client = ChatClient()

    result = client.create_response([], received.append)

    assert ChatClient.output_text(result) == "Hello"
    assert received == ["Hello"]
    # The rejected streaming attempt is not a provider call; the retry reports its usage once.
    assert [entry["usage"]["cost"] for entry in client.usage] == [0.0000058]


def test_turn_deadline_closes_continuously_streaming_response(configured_chat, monkeypatch):
    reader, writer = socket.socketpair()
    connection = HTTPConnection("localhost")
    connection.sock = reader
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "text/event-stream"
    response.raw = HTTPResponse(body=reader.makefile("rb"), preload_content=False, connection=connection, sock_shutdown=reader.shutdown)
    event = (
        {"choices": [{"index": 0, "delta": {"content": "Still streaming "}, "finish_reason": None}]}
        if configured_chat == "chat_completions"
        else {"type": "response.output_text.delta", "delta": "Still streaming "}
    )
    chunk = f"data: {json.dumps(event)}\n\n".encode()
    stopped = Event()

    def send_stream():
        try:
            until = time.monotonic() + 5
            while not stopped.is_set() and time.monotonic() < until:
                writer.sendall(chunk)
                stopped.wait(0.005)
        except OSError:
            pass
        finally:
            writer.close()

    sender = Thread(target=send_stream)
    monkeypatch.setattr(requests, "post", lambda *args, **kwargs: response)
    received = []
    sender.start()
    started = time.monotonic()
    try:
        with pytest.raises(ChatProviderTimeoutError):
            ChatClient(deadline=started + 1).create_response([], received.append)
        assert received
        assert response.raw.closed
        assert time.monotonic() - started < 3
    finally:
        stopped.set()
        response.close()
        reader.close()
        writer.close()
        sender.join(timeout=5)
    assert not sender.is_alive()
