import io
import json
import socket
import time
from threading import Event, Thread

import fakeredis
import pytest
import requests
from urllib3.connection import HTTPConnection
from urllib3.response import HTTPResponse

from core.managers.db_manager import db
from core.model.settings import Settings
from core.model.token_usage import TokenUsage
from core.service.chat import ChatClient, ChatProviderError, ChatProviderTimeoutError, ChatService, ChatTurnConflictError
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


def test_query_embedding_automatic_and_explicit_dimensions(app, configured_chat, monkeypatch):
    from models.llm import EmbeddingDimensionMismatch

    from core.service.hrag.retrieval import query_embedding

    endpoint = {**Settings.get_llm_endpoint("chat"), "api_format": "embeddings"}

    def post(url, **kwargs):
        assert url == endpoint["base_url"] + "/embeddings"
        assert kwargs["json"].get("dimensions") == endpoint.get("dimensions")
        if endpoint.get("dimensions") is None:
            assert "dimensions" not in kwargs["json"]
        assert kwargs["json"]["input"] == "Which incidents?"
        assert kwargs["json"]["encoding_format"] == "float"
        return _response({"data": [{"embedding": [1, 0, 0]}], "usage": {"prompt_tokens": 3}})

    monkeypatch.setattr(requests, "post", post)
    result, usage = query_embedding("Which incidents?", endpoint, 3, time.monotonic() + 30)
    assert result.embedding == [1, 0, 0] and usage == {"prompt_tokens": 3}
    with pytest.raises(EmbeddingDimensionMismatch):
        query_embedding("Which incidents?", endpoint, 4, time.monotonic() + 30)
    endpoint["dimensions"] = 3
    result, _ = query_embedding("Which incidents?", endpoint, 3, time.monotonic() + 30)
    assert result.embedding == [1, 0, 0]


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
        system_prompt = kwargs["json"]["messages"][0]["content"] if configured_chat == "chat_completions" else kwargs["json"]["instructions"]
        assert "Always write your answer in English" in system_prompt
        if len(requests_sent) == 1:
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


def test_hrag_turn_switching_partial_retrieval_and_live_history(configured_chat, db_persistent_session, admin_user, monkeypatch, caplog):
    from llm_bot.tasks.hrag import load_hrag_prompt

    from core.managers.db_manager import db
    from core.model.hrag import HragGeneration, HragIndex, HragMessage
    from core.service.hrag import falkor, retrieval
    from core.service.hrag.indexing import fingerprint

    assert " and in the question's language" in load_hrag_prompt()
    original_profile = dict(admin_user.profile or {})
    monkeypatch.setattr(retrieval.Config, "HRAG_ENABLED", True)
    monkeypatch.setattr(falkor, "available", lambda: True)
    story = create_story(news_items=[build_news_item_payload(content="Acme reported an incident.")])
    story.read = False
    item = story.news_items[0]
    settings = Settings.get_settings()
    settings["llm_endpoints"]["planner"] = {**settings["llm_endpoints"]["existing-chat"], "name": "Planner"}
    settings["llm_graph_planning_endpoint"] = "planner"
    monkeypatch.setattr(Settings, "get_settings", classmethod(lambda cls: settings))
    generation = HragGeneration.from_dict(
        {
            "id": "chat-extraction-generation",
            "pipeline": "extraction",
            "active": True,
            "config": {"limit": 20000},
            "cursor": "",
            "scanned": True,
        }
    )
    db.session.add(generation)
    index_record = HragIndex.from_dict(
        {
            "news_item_id": item.id,
            "generation_id": generation.id,
            "fingerprint": fingerprint(item, generation),
            "status": "ready",
            "revision": "accepted-result",
            "result": {
                "entities": [{"id": "a", "type": "ORG", "name": "Acme", "evidence": {"start": 0, "end": 4, "quote": "Acme"}}],
                "relations": [],
            },
        }
    )
    db.session.add(index_record)
    db.session.commit()
    index_id, graph_key = index_record.id, index_record.graph_key
    graph_calls = []

    def graph_search(plan, authorize, limit, timeout):
        keys = authorize({graph_key})
        graph_calls.append(list(keys))
        return [[{"key": graph_key, "index_id": index_id, "idx": None, "fingerprint": keys[graph_key]}]]

    monkeypatch.setattr(retrieval, "graph_search", graph_search)
    contexts = []
    snapshots = []
    invalid_citations = False
    invalid_filters = False
    invalid_replies = []
    expected_answer = 'Acme is mentioned: "Acme" [G1].\nWeitere Angaben fehlen.'
    monkeypatch.setattr("core.service.chat.ChatTurnStream._publish", lambda self, _stage: snapshots.append(self.content))

    def post(*args, **kwargs):
        payload = kwargs["json"]
        system_prompt = payload["messages"][0]["content"] if configured_chat == "chat_completions" else payload["instructions"]
        messages = payload.get("messages") or payload["input"]
        context = json.loads(messages[-1]["content"])
        contexts.append(context)
        response_format = payload.get("text", {}).get("format") or payload.get("response_format", {}).get("json_schema", {})
        if response_format.get("name") == "graph_query_generation_response":
            assert "Always write your answer in" not in system_prompt
            assert "Preserve entity names as written" in system_prompt
        else:
            assert "Always write your answer in German" in system_prompt
        if isinstance(payload.get("tool_choice"), dict):
            assert "available_filters" in context
            arguments = json.dumps({"source": ["unknown-source"]} if invalid_filters else {"read": False})
            if configured_chat == "chat_completions":
                return _response(
                    {
                        "choices": [
                            {
                                "finish_reason": "tool_calls",
                                "message": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {"id": "filters", "type": "function", "function": {"name": "search_stories", "arguments": arguments}}
                                    ],
                                },
                            }
                        ]
                    }
                )
            return _response({"output": [{"type": "function_call", "name": "search_stories", "call_id": "filters", "arguments": arguments}]})
        if response_format.get("name") == "graph_query_generation_response":
            assert set(context["context"]) == {"latest_message", "conversation"}
            assert all(set(message) == {"role", "content"} for message in context["context"]["conversation"])
            assert context["question"] == "What is known about Acme?"
            answer = json.dumps({"names": ["Acme"], "hops": 0})
            if configured_chat == "chat_completions":
                return _chat_stream({"content": answer}, usage_event={"choices": [], "usage": CHAT_USAGE})
            return _response({"output_text": answer, "usage": RESPONSES_USAGE})
        elif response_format.get("name") == "hrag_response":
            assert "in the question's language" not in system_prompt
            assert "one ID per bracket" in system_prompt
            if invalid_citations:
                if invalid_replies:
                    assert snapshots[-1] == ""
                    invalid = {"answer": "private-provider-detail [G999]", "citations": ["G1"], "insufficient_evidence": False}
                else:
                    invalid = {"answer": "private-provider-detail [G1, V999]", "citations": [], "insufficient_evidence": True}
                invalid_replies.append(context)
                text = json.dumps(invalid)
                return _chat_response(text) if configured_chat == "chat_completions" else _response({"output_text": text})
            assert "Acme" in context["graph_facts"][0]["fact"]
            answer = json.dumps({"answer": expected_answer, "citations": ["G1"], "insufficient_evidence": False})
            chunks = [answer[index : index + 3] for index in range(0, len(answer), 3)]
            if configured_chat == "chat_completions":
                return _chat_stream(*({"content": chunk} for chunk in chunks))
            return _stream_response(
                *({"type": "response.output_text.delta", "delta": chunk} for chunk in chunks),
                {"type": "response.completed", "response": {"status": "completed"}},
            )
        else:
            answer = "Continuing in Chat."
        return _chat_response(answer) if configured_chat == "chat_completions" else _response({"output_text": answer})

    monkeypatch.setattr(requests, "post", post)
    conversation = None
    try:
        admin_user.profile = {**original_profile, "language": "de"}
        db.session.commit()
        conversation = ChatService.create_turn(admin_user, "What is known about Acme?", "hrag-turn", mode="hrag")
        answer = conversation["messages"][-1]
        assert answer["mode"] == "hrag" and answer["hrag_result"]["evidence"][0]["citation"] == "G1"
        assert any("Vector retrieval is unavailable" in notice for notice in answer["hrag_result"]["notices"])
        assert graph_calls == [[graph_key]]
        assert answer["hrag_result"]["filters"]["read"] == "false"
        assert answer["content"] == expected_answer
        assert any(0 < len(snapshot) < len(expected_answer) for snapshot in snapshots)
        assert all(expected_answer.startswith(snapshot) for snapshot in snapshots)
        metadata = db.session.get(HragMessage, answer["id"]).metadata_json
        assert "quote" not in json.dumps(metadata) and "Acme" not in json.dumps(metadata)
        index_record.status = "pending"
        db.session.commit()
        repaired_history = ChatService.get_conversation(conversation["id"], admin_user)
        assert repaired_history["messages"][-1]["content"] == expected_answer
        index_record.status = "ready"
        db.session.commit()
        followup = ChatService.create_turn(admin_user, "Continue", "chat-turn", conversation["id"])
        assert followup["messages"][-1]["content"] == "Continuing in Chat."
        assert contexts[-1]["conversation"][-1]["content"] == expected_answer
        from core.managers.queue_manager import queue_manager

        queue_manager.redis.flushall()
        retried = ChatService.create_turn(admin_user, "What is known about Acme?", "hrag-turn", mode="hrag")
        assert retried["id"] == conversation["id"] and len(retried["messages"]) == 4
        queue_manager.redis.flushall()
        with pytest.raises(ChatTurnConflictError):
            ChatService.create_turn(admin_user, "What is known about Acme?", "hrag-turn", mode="chat")
        queue_manager.redis.flushall()
        invalid_filters = True
        with pytest.raises(ChatProviderError):
            ChatService.create_turn(admin_user, "What is known about Acme?", "invalid-filters", conversation["id"], mode="hrag")
        assert graph_calls == [[graph_key]]
        assert len(ChatService.get_conversation(conversation["id"], admin_user)["messages"]) == 4
        invalid_filters = False
        queue_manager.redis.flushall()
        invalid_citations = True
        with pytest.raises(ChatProviderError, match="invalid grounded answer"):
            ChatService.create_turn(admin_user, "What is known about Acme?", "invalid-citations", conversation["id"], mode="hrag")
        assert len(invalid_replies) == 2
        assert "private-provider-detail" not in caplog.text
        assert len(ChatService.get_conversation(conversation["id"], admin_user)["messages"]) == 4
        invalid_citations = False
        queue_manager.redis.flushall()
        with monkeypatch.context() as patch:

            def fail_commit():
                raise RuntimeError("persistence failure")

            patch.setattr(db.session, "commit", fail_commit)
            with pytest.raises(RuntimeError, match="persistence failure"):
                ChatService.create_turn(admin_user, "What is known about Acme?", "commit-failure", conversation["id"], mode="hrag")
        assert snapshots[-1] == ""
        assert len(ChatService.get_conversation(conversation["id"], admin_user)["messages"]) == 4
        item.content = "Changed evidence."
        db.session.commit()
        saved = ChatService.get_conversation(conversation["id"], admin_user)
        assert saved["messages"][1]["hrag_result"]["evidence"] == []
        assert "no longer accessible" in saved["messages"][1]["content"]
        # The in-process Redis fake lacks Lua lock release; real Redis is covered by the browser flow.
        queue_manager.redis.flushall()

        # Both unavailable branches fail without appending a half-turn.
        def offline_graph(*args):
            graph_calls.append("offline")
            raise RuntimeError("offline")

        monkeypatch.setattr(retrieval, "graph_search", offline_graph)
        with pytest.raises(ChatProviderError):
            ChatService.create_turn(admin_user, "What is known about Acme?", "failed-hrag", conversation["id"], mode="hrag")
        assert graph_calls[-1] == "offline"
        assert len(ChatService.get_conversation(conversation["id"], admin_user)["messages"]) == 4
        planning = db.session.scalars(db.select(TokenUsage).where(TokenUsage.llm_endpoint_id == "planner")).one()
        assert planning.feature == "graph_planning"
        assert (planning.input_tokens, planning.output_tokens, float(planning.provider_cost)) == (120, 30, 0.0000058)
    finally:
        if conversation:
            ChatService.delete_conversation(conversation["id"], admin_user)
        admin_user.profile = original_profile
        db.session.execute(db.delete(TokenUsage).where(TokenUsage.llm_endpoint_id == "planner"))
        db.session.delete(generation)
        db.session.delete(story)
        db.session.commit()


@pytest.mark.parametrize("configured_chat", ["responses"], indirect=True)
def test_hrag_without_searchable_index_reports_and_refuses_before_provider_calls(configured_chat, admin_user, monkeypatch):
    from core.managers.db_manager import db
    from core.model.hrag import HragGeneration
    from core.service.chat import HragUnavailableError
    from core.service.hrag import falkor, retrieval

    # SQLite has no pgvector. A reachable FalkorDB still needs an active graph index.
    monkeypatch.setattr(retrieval.Config, "HRAG_ENABLED", True)
    monkeypatch.setattr(falkor, "available", lambda: True)
    monkeypatch.setattr(requests, "post", lambda *_args, **_kwargs: pytest.fail("No provider call without a searchable HRAG index"))

    assert ChatService.list_conversations(admin_user)["hrag_available"] is False
    with pytest.raises(HragUnavailableError):
        ChatService.create_turn(admin_user, "What is known about Acme?", "hrag-unavailable", mode="hrag")

    generation = HragGeneration.from_dict(
        {"id": "available-extraction", "pipeline": "extraction", "active": True, "config": {}, "cursor": "", "scanned": True}
    )
    db.session.add(generation)
    db.session.commit()
    try:
        assert ChatService.list_conversations(admin_user)["hrag_available"] is True
        monkeypatch.setattr(falkor, "available", lambda: False)
        assert ChatService.list_conversations(admin_user)["hrag_available"] is False
    finally:
        db.session.delete(generation)
        db.session.commit()
