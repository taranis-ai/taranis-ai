import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import ANY, MagicMock, patch

import pytest
from niquests import AsyncResponse, AsyncSession

from tests.application.support.api_test_base import BaseTest


class TestAdminApi(BaseTest):
    base_uri = "/api/settings"

    def test_delete_all_stories(self, client, stories, auth_header):
        response = self.assert_post_ok(client, "delete-stories", {}, auth_header)
        assert response.get_json()["message"] == "All Story deleted"
        response = client.get("/api/assess/stories", headers=auth_header)
        assert response.get_json()["counts"]["total_count"] == 0

    def test_settings_update(self, client, auth_header, session):
        """
        Test updating settings
        """
        test_settings = {
            "settings": {
                "default_collector_proxy": "http://test_server:1111",
                "default_collector_interval": "5 5 * * *",
                "rss_collector_max_entries": "75",
                "news_item_image_limit": "4",
                "collection_group_threshold": "90",
                "collection_lookback_days": "45",
                "default_tlp_level": "clear",
                "default_story_conflict_retention": "150",
                "default_news_item_conflict_retention": "150",
                "default_timezone": "Europe/Vienna",
            }
        }

        response = self.assert_put_ok(client, "settings", test_settings, auth_header)
        response_settings = response.get_json()

        assert response_settings["message"] == "Successfully updated settings"
        expected_settings = test_settings["settings"] | {
            "rss_collector_max_entries": 75,
            "news_item_image_limit": 4,
            "collection_group_threshold": 90,
            "collection_lookback_days": 45,
        }
        for key, value in expected_settings.items():
            assert response_settings["settings"][key] == value

    def test_settings_patch_updates_single_field(self, client, auth_header):
        initial_settings = {
            "settings": {
                "default_collector_proxy": "http://initial-proxy.test:1111",
                "default_collector_interval": "5 5 * * *",
                "default_tlp_level": "clear",
                "default_story_conflict_retention": "150",
                "default_news_item_conflict_retention": "150",
            }
        }
        self.assert_put_ok(client, "settings", initial_settings, auth_header)

        response = self.assert_patch_ok(
            client,
            "settings",
            {"settings": {"default_collector_proxy": "http://patched-proxy.test:2222"}},
            auth_header,
        )

        response_settings = response.get_json()["settings"]
        assert response_settings["default_collector_proxy"] == "http://patched-proxy.test:2222"
        assert response_settings["default_collector_interval"] == initial_settings["settings"]["default_collector_interval"]

    def test_settings_accepts_zero_bot_lookback(self, client, auth_header):
        response = self.assert_put_ok(
            client,
            "settings",
            {"settings": {"default_bot_lookback_days": "0"}},
            auth_header,
        )

        assert response.get_json()["settings"]["default_bot_lookback_days"] == 0

    def test_llm_model_suggestions(self, client, auth_header, monkeypatch):
        from core.service import llm_catalog

        now = 1.0
        monkeypatch.setattr(llm_catalog, "monotonic", lambda: now)
        monkeypatch.setattr(llm_catalog, "_openrouter_cache", (0, None))
        catalog_url = self.concat_url("llm-model-suggestions")
        openrouter_url = "https://openrouter.ai/api/v1"
        catalog = {
            "data": [
                {"id": "vendor/chat", "name": "Chat", "endpoints": ["/api/v1/chat/completions"]},
                {"id": "vendor/response", "name": "Response", "endpoints": ["/api/v1/responses"]},
                {"id": "vendor/chat:batch", "name": "Batch", "endpoints": ["/api/v1/batches"]},
                {"id": "vendor/decision", "name": "Decision", "endpoints": ["/api/alpha/decisions"]},
            ]
        }

        payload = json.dumps(catalog).encode()
        monkeypatch.setattr(llm_catalog, "CATALOG_MAX_BYTES", len(payload))

        async def catalog_chunks(_chunk_size):
            yield payload[:10]
            yield payload[10:]

        response = MagicMock(spec=AsyncResponse)
        response.iter_content.side_effect = catalog_chunks

        async def yield_before_response(*args, **kwargs):
            await asyncio.sleep(0)
            return response

        with patch.object(AsyncSession, "get", autospec=True, return_value=response) as fetch:
            assert client.get(catalog_url, query_string={"responses": openrouter_url}).status_code == 401
            unsupported = client.get(catalog_url, query_string={"responses": f"{openrouter_url}.invalid"}, headers=auth_header)
            assert unsupported.json == {}
            fetch.assert_not_called()

            query = {
                "responses": f" {openrouter_url}/ ",
                "chat_completions": openrouter_url,
                "systemone": "https://openrouter.ai/api/alpha/decisions",
            }
            realtime = client.get(catalog_url, query_string=query, headers=auth_header)
            assert realtime.json == {
                "responses": [{"id": "vendor/response", "name": "Response"}],
                "chat_completions": [{"id": "vendor/chat", "name": "Chat"}],
                "systemone": [{"id": "vendor/decision", "name": "Decision"}],
            }
            batch = client.get(catalog_url, query_string={**query, "processing_mode": "openrouter_batch"}, headers=auth_header)
            assert batch.json == {
                "responses": [{"id": "vendor/chat:batch", "name": "Batch"}],
                "chat_completions": [{"id": "vendor/chat:batch", "name": "Batch"}],
                "systemone": realtime.json["systemone"],
            }
            fetch.assert_awaited_once_with(
                ANY, f"{openrouter_url}/models", params={"output_modalities": "text,decisions"}, stream=True, hooks=ANY
            )

            now += 301
            fetch.side_effect = yield_before_response
            with patch.object(llm_catalog, "CATALOG_TIMEOUT_SECONDS", 0):
                unavailable = client.get(catalog_url, query_string=query, headers=auth_header)
            assert unavailable.json == {api_format: [] for api_format in query}
            assert fetch.await_count == 2
            now += 14
            assert client.get(catalog_url, query_string=query, headers=auth_header).json == unavailable.json
            assert fetch.await_count == 2

            now += 1
            fetch.side_effect = None
            assert client.get(catalog_url, query_string=query, headers=auth_header).json == realtime.json
            assert fetch.await_count == 3

            now += 301
            payload += b" "
            assert client.get(catalog_url, query_string=query, headers=auth_header).json == unavailable.json

    @pytest.mark.parametrize(
        "bot_type, feature",
        [
            ("story_bot", "clustering"),
            ("image2text_bot", "image2text"),
            ("nlp_bot", "ner"),
        ],
    )
    def test_llm_endpoints_assignments_and_secrets(self, client, auth_header, app, monkeypatch, bot_type, feature):
        from core.model.settings import Settings
        from core.service.chat import ChatClient

        values = {
            "name": "Shared model",
            "enabled": True,
            "base_url": "https://provider.example/v1",
            "api_key": "private-test-key",
            "model": "analyst-model",
            "api_format": "chat_completions",
            "timeout": "90",
        }
        response = self.assert_post_ok(client, "llm-endpoints", values, auth_header)
        assert response.mimetype == "application/json"
        endpoint_id = response.get_json()["id"]
        assert "private-test-key" not in response.get_data(as_text=True)
        for api_format in ("responses", "chat_completions"):
            self.assert_post_ok(client, f"llm-endpoints/{endpoint_id}", {"api_format": api_format}, auth_header)
            with app.app_context():
                assert Settings.get_settings()["llm_endpoints"][endpoint_id]["api_formats"][api_format]["model"] == values["model"]
        with app.app_context():
            assert Settings.save_llm_endpoint({}, delete=True) == ({"error": "LLM endpoint not found"}, 404)
            assert endpoint_id in Settings.get_settings()["llm_endpoints"]
        self.assert_patch_ok(client, "settings", {"settings": {"llm_default_endpoint": endpoint_id, "chat_max_stories": "8"}}, auth_header)
        monkeypatch.setattr("core.api.chat.Config.CHAT_ENABLED", True)
        chat_response = client.get("/api/chat/conversations", headers=auth_header)
        assert chat_response.status_code == 200
        assert "private-test-key" not in chat_response.get_data(as_text=True)
        response = client.get(self.concat_url("settings"), headers=auth_header)
        assert "private-test-key" not in response.get_data(as_text=True)
        assert "api_key" not in response.get_json()["items"][0]["settings"]["llm_endpoints"][endpoint_id]
        response = self.assert_post_ok(client, f"llm-endpoints/{endpoint_id}", {"api_key": "  "}, auth_header)
        assert response.mimetype == "application/json"
        with app.app_context():
            provider = ChatClient()
            assert (provider.base_url, provider.api_key, provider.model, provider.api_format, provider.timeout) == (
                values["base_url"],
                values["api_key"],
                values["model"],
                "chat_completions",
                90,
            )
            assert Settings.get_settings()["chat_max_stories"] == 8
        bot_response = client.post("/api/config/bots", json={"name": "Endpoint selection", "type": bot_type}, headers=auth_header)
        assert bot_response.status_code == 201
        bot_id = bot_response.json["id"]
        worker_url = f"/api/worker/bots/{bot_id}"
        assert client.get(worker_url).status_code == 401
        worker_headers = {"Authorization": "Bearer test_key"}
        response = client.get(worker_url, headers=worker_headers)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.get_json()["llm_endpoint"]["api_key"] == values["api_key"]
        override_id = self.assert_post_ok(
            client,
            "llm-endpoints",
            {
                "name": "Clustering",
                "enabled": True,
                "base_url": "http://local-model/v1",
                "model": "deepseek/deepseek-v4.1-flash:batch",
                "processing_mode": "openrouter_batch",
            },
            auth_header,
        ).get_json()["id"]
        for assignments in ({"llm_chat_endpoint": override_id}, {"llm_default_endpoint": override_id}):
            response = client.patch(self.concat_url("settings"), json={"settings": assignments}, headers=auth_header)
            assert response.status_code == 400
            assert "Chat requires a realtime" in response.json["error"]
        response = client.post(
            self.concat_url(f"llm-endpoints/{endpoint_id}"), json={"processing_mode": "openrouter_batch"}, headers=auth_header
        )
        assert response.status_code == 400
        assignments = {"llm_chat_endpoint": endpoint_id, "llm_default_endpoint": override_id}
        monkeypatch.setattr("core.model.settings.Config.HRAG_ENABLED", True)
        response = client.patch(self.concat_url("settings"), json={"settings": assignments}, headers=auth_header)
        assert response.status_code == 400 and "hrag" in response.json["error"].lower()
        monkeypatch.setattr("core.model.settings.Config.HRAG_ENABLED", False)
        self.assert_patch_ok(client, "settings", {"settings": assignments}, auth_header)
        self.assert_post_ok(client, f"llm-endpoints/{override_id}", {"processing_mode": "realtime"}, auth_header)
        self.assert_post_ok(client, f"llm-endpoints/{override_id}", {"processing_mode": "openrouter_batch"}, auth_header)
        assert client.get(worker_url, headers=worker_headers).json["llm_endpoint"]["processing_mode"] == "openrouter_batch"
        self.assert_patch_ok(client, "settings", {"settings": {"llm_default_endpoint": endpoint_id, "llm_chat_endpoint": ""}}, auth_header)
        self.assert_patch_ok(client, "settings", {"settings": {f"llm_{feature}_endpoint": override_id}}, auth_header)
        assert client.get(worker_url, headers=worker_headers).get_json()["llm_endpoint"]["base_url"] == "http://local-model/v1"
        self.assert_post_ok(client, f"llm-endpoints/{override_id}", {"enabled": False}, auth_header)
        assert client.get(worker_url, headers=worker_headers).json["llm_endpoint"]["enabled"] is False
        with app.app_context():
            assert Settings.get_llm_endpoint(feature) is None
        self.assert_post_ok(client, f"llm-endpoints/{override_id}", {"enabled": True}, auth_header)
        response = client.post(self.concat_url(f"llm-endpoints/{override_id}/delete"), headers=auth_header)
        assert response.status_code == 409
        self.assert_post_ok(client, f"llm-endpoints/{endpoint_id}", {"api_key_clear": "true"}, auth_header)
        with app.app_context():
            assert ChatClient().api_key == ""
        self.assert_patch_ok(client, "settings", {"settings": {f"llm_{feature}_endpoint": ""}}, auth_header)
        bot_url = f"/api/config/bots/{bot_id}"
        assert client.patch(bot_url, json={"parameters": {"LLM_ENDPOINT": override_id}}, headers=auth_header).status_code == 200
        assert client.get(worker_url, headers=worker_headers).json["llm_endpoint"]["base_url"] == "http://local-model/v1"
        assert "llm_endpoint" not in client.get(bot_url, headers=auth_header).json
        assert "private-test-key" not in client.get("/api/config/bots", headers=auth_header).text
        assert client.post(self.concat_url(f"llm-endpoints/{override_id}/delete"), headers=auth_header).status_code == 409
        assert client.patch(bot_url, json={"parameters": {"LLM_ENDPOINT": "missing"}}, headers=auth_header).status_code == 400
        assert client.patch(bot_url, json={"parameters": {"LLM_ENDPOINT": ""}}, headers=auth_header).status_code == 200

        response = self.assert_post_ok(client, f"llm-endpoints/{override_id}/delete", {}, auth_header)
        assert response.mimetype == "application/json"
        assert client.get(worker_url, headers=worker_headers).get_json()["llm_endpoint"]["base_url"] == values["base_url"]
        response = client.patch(self.concat_url("settings"), json={"settings": {"llm_default_endpoint": "missing"}}, headers=auth_header)
        assert response.status_code == 400
        response = client.post(
            self.concat_url(f"llm-endpoints/{endpoint_id}"),
            json={"base_url": "https://private-test-key@provider.example/v1"},
            headers=auth_header,
        )
        assert response.status_code == 400
        assert "private-test-key" not in response.get_data(as_text=True)
        self.assert_patch_ok(client, "settings", {"settings": {"llm_default_endpoint": ""}}, auth_header)
        assert client.get(worker_url, headers=worker_headers).json["llm_endpoint"] is None
        if bot_type == "image2text_bot":
            assert client.patch(bot_url, json={"parameters": {"CAPTIONING_API": "media_miner"}}, headers=auth_header).status_code == 400
            media = {"CAPTIONING_API": "media_miner", "USERNAME": "media-user", "PASSWORD": "media-password"}
            assert client.patch(bot_url, json={"parameters": media}, headers=auth_header).status_code == 400
            media["MEDIA_MINER_URL"] = "ftp://miner.example/caption"
            assert client.patch(bot_url, json={"parameters": media}, headers=auth_header).status_code == 400
            media["MEDIA_MINER_URL"] = "https://miner.example/caption/"
            assert client.patch(bot_url, json={"parameters": media}, headers=auth_header).status_code == 200
            worker = client.get(worker_url, headers=worker_headers).json
            assert "llm_endpoint" not in worker and worker["parameters"]["PASSWORD"] == "media-password"
            assert worker["parameters"]["MEDIA_MINER_URL"] == "https://miner.example/caption"
            assert "media-password" not in client.get(bot_url, headers=auth_header).text
            assert client.patch(bot_url, json={"parameters": {"CAPTIONING_API": "llm_bot"}}, headers=auth_header).status_code == 200
            parameters = client.get(worker_url, headers=worker_headers).json["parameters"]
            assert parameters["PASSWORD"] == parameters["MEDIA_MINER_URL"] == ""
        assert client.delete(bot_url, headers=auth_header).status_code == 200
        self.assert_post_ok(client, f"llm-endpoints/{endpoint_id}/delete", {}, auth_header)

    @pytest.mark.parametrize(
        ("api_format", "bot_type", "assignment"),
        [
            ("systemone", "cybersec_classifier_bot", "llm_classification_endpoint"),
            ("openai_decisions", "sentiment_analysis_bot", "llm_sentiment_endpoint"),
        ],
    )
    def test_decisions_endpoint_assignment(self, client, auth_header, api_format, bot_type, assignment, app):
        endpoint = {
            "name": "Topics",
            "base_url": "https://provider.example/v1/decisions",
            "api_format": api_format,
            "enabled": True,
            "api_key": "private-decisions-key",
        }
        endpoint_id = self.assert_post_ok(client, "llm-endpoints", endpoint, auth_header).json["id"]
        endpoint_url = self.concat_url(f"llm-endpoints/{endpoint_id}")
        incompatible_id = self.assert_post_ok(
            client, "llm-endpoints", {"name": "Other provider", "base_url": "https://provider.example/v1", "enabled": True}, auth_header
        ).json["id"]
        for incompatible_format in ("responses", "chat_completions"):
            self.assert_post_ok(client, f"llm-endpoints/{incompatible_id}", {"api_format": incompatible_format}, auth_header)
            response = client.patch(self.concat_url("settings"), json={"settings": {assignment: incompatible_id}}, headers=auth_header)
            assert response.status_code == 400
            response = client.post(
                "/api/config/bots",
                json={"name": "Invalid assignment", "type": bot_type, "parameters": {"LLM_ENDPOINT": incompatible_id}},
                headers=auth_header,
            )
            assert response.status_code == 400
        assert client.post(endpoint_url, json={"processing_mode": "openrouter_batch"}, headers=auth_header).status_code == 400
        assert client.post(endpoint_url, json={"api_format": "responses"}, headers=auth_header).status_code == 400
        for feature in ("default", "chat", "ner"):
            response = client.patch(
                self.concat_url("settings"), json={"settings": {f"llm_{feature}_endpoint": endpoint_id}}, headers=auth_header
            )
            assert response.status_code == 400
        self.assert_patch_ok(client, "settings", {"settings": {assignment: endpoint_id}}, auth_header)
        self.assert_patch_ok(
            client,
            "settings",
            {
                "settings": {
                    "llm_extraction_verification_endpoint": endpoint_id,
                    "hrag_extraction_reasoning_effort": "low",
                    "hrag_relationship_verification_enabled": True,
                }
            },
            auth_header,
        )
        self.assert_post_ok(client, f"llm-endpoints/{endpoint_id}", {"enabled": False}, auth_header)
        for invalid_settings in (
            {"hrag_relationship_verification_enabled": True},
            {"llm_extraction_verification_endpoint": endpoint_id},
        ):
            invalid = client.patch(self.concat_url("settings"), json={"settings": invalid_settings}, headers=auth_header)
            assert invalid.status_code == 400 and "Decisions endpoint" in invalid.json["error"]
        self.assert_patch_ok(client, "settings", {"settings": {"hrag_relationship_verification_enabled": False}}, auth_header)
        self.assert_post_ok(client, f"llm-endpoints/{endpoint_id}", {"enabled": True}, auth_header)
        invalid = client.patch(
            self.concat_url("settings"), json={"settings": {"hrag_extraction_reasoning_effort": "private-invalid"}}, headers=auth_header
        )
        assert invalid.status_code == 400 and "private-invalid" not in invalid.text
        self.assert_patch_ok(
            client,
            "settings",
            {
                "settings": {
                    "hrag_chunk_size": "1000",
                    "hrag_chunk_overlap": "100",
                    "hrag_chunking_enabled": "false",
                    "hrag_vector_limit": "8",
                    "hrag_relationship_verification_enabled": "false",
                }
            },
            auth_header,
        )
        invalid = client.patch(self.concat_url("settings"), json={"settings": {"hrag_chunk_overlap": 1000}}, headers=auth_header)
        assert invalid.status_code == 400
        current = client.get(self.concat_url("settings"), headers=auth_header).json["items"][0]["settings"]
        assert current["hrag_chunk_size"] == 1000 and current["hrag_chunk_overlap"] == 100
        assert current["hrag_chunking_enabled"] is False and current["hrag_vector_limit"] == 8
        assert current["hrag_relationship_verification_enabled"] is False
        invalid = client.patch(
            self.concat_url("settings"), json={"settings": {"hrag_relationship_verification_enabled": "invalid"}}, headers=auth_header
        )
        assert invalid.status_code == 400
        assert client.post(self.concat_url(f"llm-endpoints/{endpoint_id}/delete"), json={}, headers=auth_header).status_code == 409
        for incompatible_format in ("responses", "chat_completions"):
            response = client.post(
                endpoint_url, json={"base_url": "https://provider.example/v1", "api_format": incompatible_format}, headers=auth_header
            )
            assert response.status_code == 400
        bot = client.post("/api/config/bots", json={"name": "Decisions bot", "type": bot_type}, headers=auth_header)
        assert bot.status_code == 201
        worker = client.get(f"/api/worker/bots/{bot.json['id']}", headers={"Authorization": "Bearer test_key"})
        assert worker.json["llm_endpoint"]["api_format"] == api_format
        assert worker.json["llm_endpoint"]["api_key"] == endpoint["api_key"]
        assert worker.headers["Cache-Control"] == "no-store"
        public = client.get(self.concat_url("settings"), headers=auth_header)
        assert "private-decisions-key" not in public.text
        other = client.post(
            "/api/config/bots", json={"name": "NER", "type": "nlp_bot", "parameters": {"LLM_ENDPOINT": endpoint_id}}, headers=auth_header
        )
        assert other.status_code == 400
        bot_url = f"/api/config/bots/{bot.json['id']}"
        assert client.patch(bot_url, json={"parameters": {"LLM_ENDPOINT": endpoint_id}}, headers=auth_header).status_code == 200
        with app.app_context():
            from core.managers.db_manager import db
            from core.model.bot import Bot
            from core.model.settings import Settings

            # A previously saved text-only assignment must also fail validation on resubmission.
            values = Settings.get_settings()
            values[assignment] = incompatible_id
            Settings.get_settings_entry().settings = values
            Bot.get(bot.json["id"]).parameters = {"LLM_ENDPOINT": incompatible_id}
            db.session.commit()
        self.assert_post_ok(
            client,
            f"llm-endpoints/{incompatible_id}",
            {"name": "Updated provider", "enabled": False, "api_key": "rotated-test-key", "timeout": 45},
            auth_header,
        )
        with app.app_context():
            saved = Settings.get_settings()["llm_endpoints"][incompatible_id]
            assert (saved["enabled"], saved["api_key"], saved["timeout"]) == (False, "rotated-test-key", 45)
        rejected = client.patch(self.concat_url("settings"), json={"settings": {assignment: incompatible_id}}, headers=auth_header)
        assert rejected.status_code == 400
        for update in (client.put, client.patch):
            rejected = update(bot_url, json={"name": "Rename with stale override"}, headers=auth_header)
            assert rejected.status_code == 400
            assert rejected.json["error"] == "Select an endpoint with a compatible API format for this bot"
        worker = client.get(f"/api/worker/bots/{bot.json['id']}", headers={"Authorization": "Bearer test_key"})
        assert worker.json["llm_endpoint"] is None
        self.assert_patch_ok(client, "settings", {"settings": {assignment: endpoint_id}}, auth_header)
        assert client.patch(bot_url, json={"parameters": {"LLM_ENDPOINT": endpoint_id}}, headers=auth_header).status_code == 200
        self.assert_patch_ok(client, "settings", {"settings": {assignment: "", "llm_default_endpoint": ""}}, auth_header)
        for incompatible_format in ("responses", "chat_completions"):
            response = client.post(
                endpoint_url, json={"base_url": "https://provider.example/v1", "api_format": incompatible_format}, headers=auth_header
            )
            assert response.status_code == 400
            assert client.patch(bot_url, json={"parameters": {"LLM_ENDPOINT": incompatible_id}}, headers=auth_header).status_code == 400
        formats = {
            "responses": {"model": "conversation-model"},
            api_format: {"model": "topic-model", "base_url": "https://provider.example/api/classify"},
        }
        self.assert_post_ok(
            client, f"llm-endpoints/{endpoint_id}", {"base_url": "https://provider.example/v1", "api_formats": formats}, auth_header
        )
        self.assert_patch_ok(client, "settings", {"settings": {"llm_default_endpoint": endpoint_id}}, auth_header)
        assert client.patch(bot_url, json={"parameters": {"LLM_ENDPOINT": ""}}, headers=auth_header).status_code == 200
        with app.app_context():
            from core.service.chat import ChatClient

            chat = ChatClient()
            assert (chat.api_format, chat.model, chat.base_url) == ("responses", "conversation-model", "https://provider.example/v1")
        rejected = client.patch(
            self.concat_url("settings"), json={"settings": {"llm_default_endpoint": incompatible_id}}, headers=auth_header
        )
        assert rejected.status_code == 400
        assert "Decisions endpoint" in rejected.json["error"]
        self.assert_post_ok(client, f"llm-endpoints/{incompatible_id}", {"api_formats": formats, "enabled": False}, auth_header)
        rejected = client.patch(
            self.concat_url("settings"), json={"settings": {"llm_default_endpoint": incompatible_id}}, headers=auth_header
        )
        assert rejected.status_code == 400
        worker = client.get(f"/api/worker/bots/{bot.json['id']}", headers={"Authorization": "Bearer test_key"})
        assert worker.json["llm_endpoint"]["enabled"]
        assert worker.json["llm_endpoint"]["model"] == "topic-model"
        assert worker.json["llm_endpoint"]["base_url"] == "https://provider.example/api/classify"
        other = client.post(
            "/api/config/bots",
            json={"name": "Shared NER", "type": "nlp_bot", "parameters": {"LLM_ENDPOINT": endpoint_id}},
            headers=auth_header,
        )
        assert other.status_code == 201
        ner = client.get(f"/api/worker/bots/{other.json['id']}", headers={"Authorization": "Bearer test_key"})
        assert ner.json["llm_endpoint"]["model"] == "conversation-model"
        for removed_format in formats:
            response = client.post(
                endpoint_url,
                json={"api_formats": {key: value for key, value in formats.items() if key != removed_format}},
                headers=auth_header,
            )
            assert response.status_code == 400
        assert client.delete(f"/api/config/bots/{other.json['id']}", headers=auth_header).status_code == 200
        self.assert_patch_ok(client, "settings", {"settings": {"llm_default_endpoint": ""}}, auth_header)
        assert client.delete(f"/api/config/bots/{bot.json['id']}", headers=auth_header).status_code == 200
        self.assert_patch_ok(client, "settings", {"settings": {assignment: ""}}, auth_header)
        self.assert_patch_ok(client, "settings", {"settings": {"llm_extraction_verification_endpoint": ""}}, auth_header)
        self.assert_post_ok(client, f"llm-endpoints/{endpoint_id}/delete", {}, auth_header)
        self.assert_post_ok(client, f"llm-endpoints/{incompatible_id}/delete", {}, auth_header)

    def test_decisions_format_removal_with_inherited_default(self, client, auth_header):
        formats = {
            "responses": {"model": "conversation-model"},
            "systemone": {"model": "topic-model", "base_url": "https://provider.example/api/classify"},
        }
        endpoint_id = self.assert_post_ok(
            client,
            "llm-endpoints",
            {"name": "Shared default", "base_url": "https://provider.example/v1", "enabled": True, "api_formats": formats},
            auth_header,
        ).json["id"]
        classification_id = self.assert_post_ok(
            client,
            "llm-endpoints",
            {"name": "Classification only", "base_url": "https://provider.example/v1/decisions", "api_format": "systemone", "enabled": True},
            auth_header,
        ).json["id"]
        self.assert_patch_ok(
            client,
            "settings",
            {"settings": {"llm_default_endpoint": endpoint_id, "llm_classification_endpoint": classification_id}},
            auth_header,
        )
        # Sentiment inherits the default, so removing its Decisions format is rejected.
        response = client.post(
            self.concat_url(f"llm-endpoints/{endpoint_id}"), json={"api_formats": {"responses": formats["responses"]}}, headers=auth_header
        )
        assert response.status_code == 400
        assert response.json["error"] == "Reassign sentiment analysis before changing this endpoint's API format."
        self.assert_patch_ok(client, "settings", {"settings": {"llm_default_endpoint": "", "llm_classification_endpoint": ""}}, auth_header)
        self.assert_post_ok(client, f"llm-endpoints/{classification_id}/delete", {}, auth_header)
        self.assert_post_ok(client, f"llm-endpoints/{endpoint_id}/delete", {}, auth_header)

    @pytest.mark.parametrize(
        ("key", "value"),
        [("rss_collector_max_entries", value) for value in (0, -1, "invalid")]
        + [("collection_group_threshold", value) for value in (0, 101, True)]
        + [("collection_lookback_days", value) for value in (0, 36501, "invalid")]
        + [("news_item_image_limit", value) for value in (0, 9)]
        + [("default_bot_lookback_days", -1)],
    )
    def test_settings_rejects_invalid_limits(self, client, auth_header, session, key, value):
        response = client.put(self.concat_url("settings"), json={"settings": {key: value}}, headers=auth_header)
        assert response.status_code == 400
        messages = {
            "default_bot_lookback_days": "Invalid bot lookback setting",
            "rss_collector_max_entries": "Invalid RSS collector entry limit",
            "news_item_image_limit": "Images per news item must be between 1 and 8",
        }
        assert response.json["error"] == messages.get(key, "Collection threshold must be 1–100 and lookback days must be 1–36500")

    def test_settings_rejects_invalid_default_timezone(self, client, auth_header):
        response = client.put(
            self.concat_url("settings"),
            json={"settings": {"default_timezone": "Not/A_Timezone"}},
            headers=auth_header,
        )

        assert response.status_code == 400
        error = response.get_json()["error"]
        assert "Invalid timezone" in error
        assert "Not/A_Timezone" not in error

    def test_settings_rejects_non_string_default_timezone(self, client, auth_header):
        response = client.put(
            self.concat_url("settings"),
            json={"settings": {"default_timezone": 123}},
            headers=auth_header,
        )

        assert response.status_code == 400
        assert "Invalid timezone" in response.get_json()["error"]

    def test_settings_clears_default_timezone(self, client, auth_header):
        response = self.assert_put_ok(
            client,
            "settings",
            {"settings": {"default_timezone": ""}},
            auth_header,
        )

        assert response.get_json()["settings"]["default_timezone"] is None


def test_export_stories_and_metadata(client, full_story, api_header, auth_header):
    full_story[0]["attributes"] = [{"key": "status", "value": "updated"}]
    r = client.post("/api/worker/stories", json=full_story[0], headers=api_header)
    assert r.status_code == 200

    story_id = full_story[0]["id"]
    news_item_ids = {ni["id"] for ni in full_story[0].get("news_items", [])}

    # Export without metadata
    r = client.get("/api/settings/export-stories", headers=auth_header)
    assert r.status_code == 200
    assert r.mimetype.startswith("application/json")
    assert r.content_length == len(r.data)
    data = json.loads(r.get_data(as_text=True))

    assert isinstance(data, list)
    assert isinstance(data[0], dict)
    assert "id" in data[0]
    assert "created" in data[0]
    assert "news_items" in data[0]
    assert data[0]["id"] == story_id
    assert data[0]["news_items"][0].get("author") is None

    expected_created = datetime.fromisoformat(full_story[0]["created"]).replace(tzinfo=UTC).isoformat()
    assert data[0]["created"] == expected_created

    exported_news_item_ids = {ni["id"] for ni in data[0].get("news_items", [])}
    assert len(exported_news_item_ids) == len(news_item_ids)
    assert news_item_ids.issubset(exported_news_item_ids)

    # Should not include metadata fields
    assert "attributes" not in data[0]
    assert "tags" not in data[0]
    assert "likes" not in data[0]
    assert "dislikes" not in data[0]
    assert "description" not in data[0]
    assert "read" not in data[0]
    assert "relevance" not in data[0]
    assert "comments" not in data[0]
    assert "summary" not in data[0]
    assert "updated" not in data[0]

    # Export with metadata
    r = client.get("/api/settings/export-stories?metadata=true", headers=auth_header)
    assert r.status_code == 200
    assert "story_export_metadata_" in r.headers["Content-Disposition"]
    assert r.mimetype.startswith("application/json")
    data = json.loads(r.get_data(as_text=True))

    assert isinstance(data, list)
    assert isinstance(data[0], dict)
    assert "id" in data[0]
    assert data[0]["id"] == story_id
    assert data[0]["news_items"][0].get("author") == full_story[0]["news_items"][0].get("author")

    # Must include metadata fields now
    assert "title" in data[0]
    assert "tags" in data[0]
    assert "attributes" in data[0]
    assert not {"detail_view", "in_reports_count", "revision_count", "news_item_order", "search_vector"} & data[0].keys()
    assert "news_items" in data[0]
    assert "likes" in data[0]
    assert "dislikes" in data[0]
    assert "description" in data[0]
    assert "read" in data[0]
    assert "relevance" in data[0]
    assert "comments" not in data[0]
    assert "summary" in data[0]
    assert "created" in data[0]
    assert "updated" in data[0]

    exported_news_item_ids = {ni["id"] for ni in data[0].get("news_items", [])}
    assert len(exported_news_item_ids) == len(news_item_ids)
    assert news_item_ids.issubset(exported_news_item_ids)

    # Attribute we set should be present
    attrs = {a.get("key"): a.get("value") for a in data[0]["attributes"]}
    assert attrs.get("status") == "updated"


def test_import_stories_ignores_export_only_fields(client, auth_header):
    story_id = str(uuid.uuid4())
    news_item_id = str(uuid.uuid4())
    payload = [
        {
            "id": story_id,
            "title": "Imported Story",
            "relevance_override": 7,
            "links": ["https://example.com/story/export-only"],
            "news_items": [
                {
                    "id": news_item_id,
                    "title": "Imported Story News 1",
                    "content": "content",
                    "source": "https://example.com/source",
                    "link": "https://example.com/news",
                    "osint_source_id": "manual",
                    "links": ["https://example.com/news/export-only"],
                }
            ],
        }
    ]

    response = client.post("/api/assess/import", json=payload, headers=auth_header)

    assert response.status_code == 200
    imported_story = response.get_json()["imported_stories"][0]
    assert imported_story["id"] == story_id
    assert imported_story["relevance_override"] == 7
    assert imported_story["links"] == ["https://example.com/news"]
    assert imported_story["news_items"][0]["id"] == news_item_id
    assert imported_story["news_items"][0]["link"] == "https://example.com/news"


@pytest.mark.parametrize("export_kind", ["assess", "admin", "admin_metadata", "news_item"])
def test_export_import_round_trip(client, auth_header, export_kind):
    story_id = str(uuid.uuid4())
    news_items = [
        {"id": str(uuid.uuid4()), "title": f"Transfer {uuid.uuid4()}", "content": "Exported content", "osint_source_id": "manual"}
        for _ in range(2)
    ]
    payload = {"id": story_id, "title": "Transfer story", "news_items": news_items}
    response = client.post("/api/assess/import", json=payload, headers=auth_header)
    assert response.status_code == 200
    original = sorted(item["id"] for item in news_items)
    ordered = original[::-1]
    revision = response.get_json()["imported_stories"][0]["revision"]
    response = client.put(
        f"/api/assess/stories/{story_id}/news-item-order",
        json={"news_item_ids": ordered, "expected_news_item_ids": original, "revision": revision},
        headers=auth_header,
    )
    assert response.status_code == 200
    if export_kind in ("assess", "news_item"):
        response = client.get("/api/assess/stories/export", query_string={"story_ids": [story_id]}, headers=auth_header)
    else:
        response = client.get(
            "/api/settings/export-stories", query_string={"metadata": "true"} if export_kind == "admin_metadata" else {}, headers=auth_header
        )
    assert response.status_code == 200
    exported = response.get_json()
    if export_kind.startswith("admin"):
        exported = [item for item in exported if item["id"] == story_id]
        story = exported[0]
    else:
        story = exported["items"][0]
    assert [item["id"] for item in story["news_items"]] == ordered
    if export_kind == "news_item":
        exported = story["news_items"][0]
        news_items = [exported]
    assert client.delete(f"/api/assess/stories/{story_id}", headers=auth_header).status_code == 200
    response = client.post("/api/assess/import", json=exported, headers=auth_header)
    assert response.status_code == 200, response.get_json()
    if export_kind == "news_item":
        imported = response.get_json()["imported_news_items"][0]
        assert imported["story_id"] and imported["story_id"] != story_id
        story_id = imported["story_id"]
    response = client.get(f"/api/assess/stories/{story_id}", headers=auth_header)
    assert response.status_code == 200
    imported = response.get_json()
    assert {item["id"] for item in imported["news_items"]} == {item["id"] for item in news_items}
    assert all(item["content"] == "Exported content" for item in imported["news_items"])


@pytest.mark.parametrize("invalid_item", [None, {"news_items": "invalid"}, {"title": ""}])
def test_import_rolls_back_invalid_batch(client, auth_header, invalid_item):
    story_id = str(uuid.uuid4())
    story = {"id": story_id, "title": "Atomic import", "news_items": [{"title": f"Atomic {story_id}"}]}
    response = client.post("/api/assess/import", json={"items": [story, invalid_item]}, headers=auth_header)
    assert response.status_code == 400
    assert client.get(f"/api/assess/stories/{story_id}", headers=auth_header).status_code == 404


def test_export_stories_rejects_invalid_datetime_filters(client, auth_header):
    r = client.get("/api/settings/export-stories?timefrom=invalid", headers=auth_header)

    assert r.status_code == 400
    assert "timefrom" in r.get_json()["error"]


def test_export_stories_rejects_future_datetime_filters(client, auth_header):
    future_time = (datetime.now(UTC) + timedelta(days=1)).isoformat()

    r = client.get("/api/settings/export-stories", query_string={"timeto": future_time}, headers=auth_header)

    assert r.status_code == 400
    assert "timeto" in r.get_json()["error"]


def test_export_stories_allows_empty_datetime_filters(client, auth_header):
    url = "/api/settings/export-stories?timefrom=&timeto="
    with client.get(url, headers=auth_header) as download:
        assert download.status_code == 200
        assert client.get(url, headers=auth_header).status_code == 429
    # Closing a partially consumed response releases the slot, including for HEAD.
    with client.head(url, headers=auth_header) as response:
        assert response.status_code == 200
        assert not response.data
    with client.get(url, headers=auth_header) as response:
        assert response.status_code == 200


def test_cache_invalidate_all_endpoint(client, auth_header, monkeypatch):
    from core.service import cache_invalidation as cache_invalidation_module

    monkeypatch.setattr(cache_invalidation_module.cache_invalidation_service, "invalidate_all", lambda: 5)

    response = client.post("/api/admin/cache/invalidate", json={"mode": "all"}, headers=auth_header)

    assert response.status_code == 200
    assert response.get_json() == {"message": "Frontend cache invalidated", "deleted": 5, "mode": "all"}


def test_cache_invalidate_model_endpoint_requires_model(client, auth_header):
    response = client.post("/api/admin/cache/invalidate", json={"mode": "model"}, headers=auth_header)

    assert response.status_code == 400
    assert response.get_json()["error"] == "model is required for mode=model"


def test_cache_invalidate_scope_endpoint_rejects_unknown_scope(client, auth_header):
    response = client.post("/api/admin/cache/invalidate", json={"mode": "scope", "scope": "unknown"}, headers=auth_header)

    assert response.status_code == 400
    assert response.get_json()["error"] == "Unknown scope"


def test_staged_story_import(client, app, auth_header, monkeypatch):
    from threading import Event, current_thread

    from core.model.story import Story
    from core.model.task import Task
    from core.service.story import StoryService

    staged, finish = Event(), Event()
    original = StoryService.import_records
    threads = []

    def pause_before_commit(records, user):
        threads.append(current_thread())
        yield from original(records, user)
        staged.set()
        assert finish.wait(10)

    monkeypatch.setattr(StoryService, "import_records", pause_before_commit)
    story_id = str(uuid.uuid4())
    data = json.dumps({"items": [{"id": story_id, "news_items": [{"title": f"File {story_id}"}]}], "items.item": None}).encode("utf-16")
    url = "/api/assess/imports"
    headers = {**auth_header, "Content-type": "application/octet-stream", "X-Import-ID": str(uuid.uuid4())}
    with client.post(url, data=data, headers=headers) as response:
        assert response.status_code == 202
        job_id = response.json["id"]
    try:
        assert staged.wait(5)
        tasks = client.get("/api/tasks/user", query_string={"search": job_id}, headers=auth_header).json
        assert tasks["items"][0]["status"] == "RUNNING"
        with app.app_context():
            assert Story.get(story_id) is None
        assert client.post(url, data=data, headers=headers).status_code == 429
    finally:
        finish.set()
        for thread in threads:
            thread.join(10)
    try:
        assert client.post(url, data=data, headers=headers).status_code == 409
        with app.app_context():
            story = Story.get(story_id)
            assert story and story.revision == 1
            task = Task.get_by_job_id(job_id)
            assert task and task.status == "SUCCESS"
            assert not Task.fail_story_imports(task.user_id, job_id)
        result = client.get("/api/tasks/user", query_string={"search": job_id}, headers=auth_header).json["items"][0]
        assert result["status"] == "SUCCESS" and result["result"]["message"] == "Imported 1 story successfully"
    finally:
        client.delete(f"/api/assess/stories/{story_id}", headers=auth_header)
        with app.app_context():
            Task.delete(job_id)


@pytest.mark.parametrize("failure", ["tail", "conflict", "record_limit", "start"])
def test_failed_story_file_leaves_only_failure_receipt(client, app, auth_header, monkeypatch, failure, caplog):
    from threading import Thread

    from core.config import Config
    from core.model.news_item import NewsItem
    from core.model.task import Task
    from core.service import story_file_import

    news_id = str(uuid.uuid4())
    record = {"id": news_id, "title": f"Private {news_id}"}
    data = json.dumps([record, {**record, "id": str(uuid.uuid4())}] if failure == "conflict" else [record]).encode()
    threads = []

    def capture_thread(**kwargs):
        if failure == "start":
            raise RuntimeError("Private thread error")
        threads.append(Thread(**kwargs))
        return threads[-1]

    monkeypatch.setattr(story_file_import, "Thread", capture_thread)
    if failure == "tail":
        data += b" trailing"
    elif failure == "record_limit":
        monkeypatch.setattr(Config, "MAX_CONTENT_LENGTH", len(data) - 1)
    attempt = str(uuid.uuid4())
    headers = {**auth_header, "Content-type": "application/octet-stream", "X-Import-ID": attempt}
    response = client.post("/api/assess/imports", data=data, headers=headers)
    for thread in threads:
        thread.join(10)
    assert response.status_code == (503 if failure == "start" else 202)
    with app.app_context():
        task = Task.get_by_job_id(f"story-import-{attempt}")
        try:
            assert task and task.status == "FAILURE"
            assert "Private" not in response.text + caplog.text + task.result
            assert NewsItem.get(news_id) is None
        finally:
            Task.delete(f"story-import-{attempt}")
