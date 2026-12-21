import json

import pytest
from flask import Flask
from pydantic import SecretStr, ValidationError
from pydantic_settings import SettingsError

from core.config import Settings


JWT_COOKIE_SETTINGS = (
    "JWT_ACCESS_COOKIE_NAME",
    "JWT_ACCESS_CSRF_COOKIE_NAME",
)

JWT_COOKIE_PATH_SETTINGS = (
    "JWT_ACCESS_COOKIE_PATH",
    "JWT_ACCESS_CSRF_COOKIE_PATH",
)


@pytest.fixture
def clear_pool_env_vars(monkeypatch):
    """Fixture to clear SQLAlchemy pool-related environment variables."""
    monkeypatch.delenv("SQLALCHEMY_DATABASE_URI", raising=False)
    monkeypatch.delenv("SQLALCHEMY_POOL_TIMEOUT", raising=False)
    monkeypatch.delenv("SQLALCHEMY_POOL_RECYCLE", raising=False)


@pytest.mark.parametrize(
    "raw_uri",
    [
        # Host/port in authority section, multiple hosts
        "postgresql+psycopg://user:pass@db-1:5432,db-2:5432,db-3:5432/appdb?target_session_attrs=primary&connect_timeout=3",
        # Host/port in query string, multiple hosts
        "postgresql+psycopg://user:pass@/appdb?host=db-1,db-2,db-3&port=5432,5432,5432&target_session_attrs=primary&connect_timeout=3",
    ],
)
def test_psycopg_multi_host_uri(monkeypatch, raw_uri):
    """
    Tests that the Settings class correctly parses and masks a multi-host PostgreSQL connection URI.
    Also verifies engine options and connect timeout configuration.
    """
    monkeypatch.delenv("SQLALCHEMY_DATABASE_URI", raising=False)
    settings = Settings(SQLALCHEMY_DATABASE_URI=raw_uri, DB_PASSWORD=SecretStr("pass"))

    assert settings.SQLALCHEMY_DATABASE_URI == raw_uri
    assert settings.SQLALCHEMY_DATABASE_URI_MASK
    assert settings.SQLALCHEMY_DATABASE_URI_MASK != settings.SQLALCHEMY_DATABASE_URI
    assert settings.DB_PASSWORD.get_secret_value() not in settings.SQLALCHEMY_DATABASE_URI_MASK
    assert "db-1" in settings.SQLALCHEMY_DATABASE_URI
    assert "db-2" in settings.SQLALCHEMY_DATABASE_URI
    assert "db-3" in settings.SQLALCHEMY_DATABASE_URI
    assert settings.SQLALCHEMY_ENGINE_OPTIONS["connect_args"] == {"connect_timeout": settings.SQLALCHEMY_CONNECT_TIMEOUT}


def test_api_key(app):
    from core.config import Config

    with app.app_context():
        api_key = Config.API_KEY.get_secret_value()
        assert api_key == "test_key"


def test_flask_secret_key(app):
    with app.app_context():
        secret_key = app.config.get("JWT_SECRET_KEY", None)
        assert secret_key == "test_key_for_tests_only_do_not_use"


@pytest.mark.parametrize(
    ("application_root", "suffix", "expected_names"),
    [
        ("/", "", ("access_token_cookie", "csrf_access_token")),
        ("/q/", "_q", ("access_token_cookie_q", "csrf_access_token_q")),
    ],
)
def test_jwt_cookie_names_and_paths(application_root, suffix, expected_names):
    settings = Settings(APPLICATION_ROOT=application_root, JWT_COOKIE_SUFFIX=suffix)
    flask_app = Flask(__name__)
    flask_app.config.from_object(settings)

    assert tuple(getattr(settings, name) for name in JWT_COOKIE_SETTINGS) == expected_names
    assert all(getattr(settings, name) == application_root for name in JWT_COOKIE_PATH_SETTINGS)
    assert tuple(flask_app.config[name] for name in JWT_COOKIE_SETTINGS) == expected_names
    assert all(flask_app.config[name] == application_root for name in JWT_COOKIE_PATH_SETTINGS)


def test_jwt_cookie_suffix_rejects_invalid_characters():
    with pytest.raises(ValidationError, match="JWT_COOKIE_SUFFIX"):
        Settings(JWT_COOKIE_SUFFIX="/q")


def test_realtime_secrets_must_be_distinct_when_enabled():
    with pytest.raises(ValidationError, match="must be distinct"):
        Settings(
            REALTIME_ENABLED=True,
            API_KEY=SecretStr("shared-secret"),
            JWT_SECRET_KEY="jwt-secret",
            CENTRIFUGO_API_KEY=SecretStr("shared-secret"),
            CENTRIFUGO_CONNECT_PROXY_SECRET=SecretStr("connect-secret"),
        )


def test_realtime_secrets_have_no_usable_defaults():
    assert Settings.model_fields["CENTRIFUGO_API_KEY"].default.get_secret_value() == ""
    assert Settings.model_fields["CENTRIFUGO_CONNECT_PROXY_SECRET"].default.get_secret_value() == ""

    with pytest.raises(ValidationError, match="must be non-empty"):
        Settings(
            REALTIME_ENABLED=True,
            CENTRIFUGO_API_KEY=SecretStr(""),
            CENTRIFUGO_CONNECT_PROXY_SECRET=SecretStr(""),
        )


def test_hrag_requires_chat():
    assert Settings(CHAT_ENABLED=False, HRAG_ENABLED=True).HRAG_ENABLED is False
    assert Settings(CHAT_ENABLED=True, HRAG_ENABLED=True).HRAG_ENABLED is True


def test_core_sentry_dsn_is_read_from_settings():
    settings = Settings(TARANIS_CORE_SENTRY_DSN="https://core@example.invalid/2")

    assert settings.TARANIS_CORE_SENTRY_DSN == "https://core@example.invalid/2"


def test_core_otlp_endpoint_is_normalized():
    settings = Settings(OTEL_EXPORTER_OTLP_ENDPOINT="  http://telemetry:4318/  ")

    assert settings.OTEL_EXPORTER_OTLP_ENDPOINT == "http://telemetry:4318"


def test_sqlalchemy_pool_timeout_from_env_var(monkeypatch, clear_pool_env_vars):
    """Test that SQLALCHEMY_POOL_TIMEOUT is correctly read from environment and added to engine options."""
    monkeypatch.setenv("SQLALCHEMY_POOL_TIMEOUT", "666")

    settings = Settings()

    assert settings.SQLALCHEMY_POOL_TIMEOUT == 666
    assert settings.SQLALCHEMY_ENGINE_OPTIONS["pool_timeout"] == 666


def test_sqlalchemy_pool_timeout_from_constructor(clear_pool_env_vars):
    """Test that SQLALCHEMY_POOL_TIMEOUT can be set via constructor and added to engine options."""
    settings = Settings(SQLALCHEMY_POOL_TIMEOUT=25)

    assert settings.SQLALCHEMY_POOL_TIMEOUT == 25
    assert settings.SQLALCHEMY_ENGINE_OPTIONS["pool_timeout"] == 25


def test_sqlalchemy_pool_timeout_not_set(clear_pool_env_vars):
    """Test that SQLALCHEMY_POOL_TIMEOUT is optional and not added to engine options when None."""
    settings = Settings()

    assert settings.SQLALCHEMY_POOL_TIMEOUT is None
    assert "pool_timeout" not in settings.SQLALCHEMY_ENGINE_OPTIONS


def test_sqlalchemy_pool_recycle_from_env_var(monkeypatch, clear_pool_env_vars):
    """Test that SQLALCHEMY_POOL_RECYCLE is correctly read from environment and added to engine options."""
    monkeypatch.setenv("SQLALCHEMY_POOL_RECYCLE", "3600")

    settings = Settings()

    assert settings.SQLALCHEMY_POOL_RECYCLE == 3600
    assert settings.SQLALCHEMY_ENGINE_OPTIONS["pool_recycle"] == 3600


def test_sqlalchemy_pool_recycle_from_constructor(clear_pool_env_vars):
    """Test that SQLALCHEMY_POOL_RECYCLE can be set via constructor and added to engine options."""
    settings = Settings(SQLALCHEMY_POOL_RECYCLE=7200)

    assert settings.SQLALCHEMY_POOL_RECYCLE == 7200
    assert settings.SQLALCHEMY_ENGINE_OPTIONS["pool_recycle"] == 7200


def test_sqlalchemy_pool_recycle_not_set(clear_pool_env_vars):
    """Test that SQLALCHEMY_POOL_RECYCLE is optional and not added to engine options when None."""
    settings = Settings()

    assert settings.SQLALCHEMY_POOL_RECYCLE is None
    assert "pool_recycle" not in settings.SQLALCHEMY_ENGINE_OPTIONS


def test_sqlalchemy_pool_timeout_and_recycle_both_set(clear_pool_env_vars):
    """Test that both SQLALCHEMY_POOL_TIMEOUT and SQLALCHEMY_POOL_RECYCLE are added to engine options."""
    settings = Settings(SQLALCHEMY_POOL_TIMEOUT=666, SQLALCHEMY_POOL_RECYCLE=3600)

    assert settings.SQLALCHEMY_POOL_TIMEOUT == 666
    assert settings.SQLALCHEMY_POOL_RECYCLE == 3600
    assert settings.SQLALCHEMY_ENGINE_OPTIONS["pool_timeout"] == 666
    assert settings.SQLALCHEMY_ENGINE_OPTIONS["pool_recycle"] == 3600


def test_sqlalchemy_engine_options_includes_pool_size_and_max_overflow(clear_pool_env_vars):
    """Test that basic pool size and max overflow are always included in engine options."""
    settings = Settings()

    assert settings.SQLALCHEMY_ENGINE_OPTIONS["pool_size"] == settings.SQLALCHEMY_POOL_SIZE
    assert settings.SQLALCHEMY_ENGINE_OPTIONS["max_overflow"] == settings.SQLALCHEMY_MAX_OVERFLOW


def test_pool_options_applied_to_actual_engine(app):
    """Integration test: verify pool options are applied and engine initializes correctly."""
    from core.managers.db_manager import db

    with app.app_context():
        assert db.engine is not None
        assert db.engine.pool is not None

        assert db.engine.pool.size() == 20  # type: ignore


def test_pool_options_with_custom_values_applied_to_engine(tmp_path, monkeypatch, clear_pool_env_vars):
    """Integration test: verify custom pool timeout and recycle values are applied to the engine via app context."""
    monkeypatch.setenv("SQLALCHEMY_DATABASE_URI", f"sqlite:///{tmp_path / 'pool-options.db'}")
    monkeypatch.setenv("SQLALCHEMY_POOL_TIMEOUT", "25")
    monkeypatch.setenv("SQLALCHEMY_POOL_RECYCLE", "7200")

    from importlib import reload

    import core.config

    reload(core.config)

    from core import create_app
    from core.config import Config
    from core.managers.db_manager import db

    app = create_app()

    with app.app_context():
        assert Config.SQLALCHEMY_POOL_TIMEOUT == 25
        assert Config.SQLALCHEMY_POOL_RECYCLE == 7200
        assert Config.SQLALCHEMY_ENGINE_OPTIONS["pool_timeout"] == 25
        assert Config.SQLALCHEMY_ENGINE_OPTIONS["pool_recycle"] == 7200

        assert db.engine is not None
        assert db.engine.pool is not None


def test_sqlalchemy_pool_timeout_validation_rejects_zero(clear_pool_env_vars):
    """Test that SQLALCHEMY_POOL_TIMEOUT rejects zero values."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="greater than 0"):
        Settings(SQLALCHEMY_POOL_TIMEOUT=0)


def test_sqlalchemy_pool_timeout_validation_rejects_negative(clear_pool_env_vars):
    """Test that SQLALCHEMY_POOL_TIMEOUT rejects negative values."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="greater than 0"):
        Settings(SQLALCHEMY_POOL_TIMEOUT=-10)


def test_sqlalchemy_pool_recycle_validation_rejects_invalid_negative(clear_pool_env_vars):
    """Test that SQLALCHEMY_POOL_RECYCLE rejects invalid negative values (below -1)."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError, match="greater than or equal to -1"):
        Settings(SQLALCHEMY_POOL_RECYCLE=-2)


def test_sqlalchemy_pool_recycle_accepts_minus_one(clear_pool_env_vars):
    """Test that SQLALCHEMY_POOL_RECYCLE accepts -1 (disabled)."""
    settings = Settings(SQLALCHEMY_POOL_RECYCLE=-1)

    assert settings.SQLALCHEMY_POOL_RECYCLE == -1
    assert settings.SQLALCHEMY_ENGINE_OPTIONS["pool_recycle"] == -1


@pytest.mark.parametrize("payload", ["{", "[]", "null", '"value"'])
def test_pre_seed_settings_requires_json_object(monkeypatch, payload):
    monkeypatch.setenv("PRE_SEED_SETTINGS", payload)

    with pytest.raises((SettingsError, ValidationError)):
        Settings()


def test_pre_seed_settings_initialization(session, admin_user, monkeypatch):
    from core.managers.db_seed_manager import pre_seed_assets
    from core.model.settings import Config
    from core.model.settings import Settings as PersistentSettings

    seed = {
        "default_timezone": " Europe/Vienna ",
        "rss_collector_max_entries": 100,
        "default_bot_lookback_days": 0,
        "collection_group_threshold": 90,
        "collection_lookback_days": 45,
        "onboarding_enabled": False,
        "default_collector_proxy": "http://proxy:8080",
        "chat_llm_base_url": "https://provider.example/v1",
        "chat_llm_api_key": "legacy-test-key",
        "hrag_vector_limit": "3",
    }
    monkeypatch.setattr(Config, "DEBUG", False)
    monkeypatch.setenv("PRE_SEED_SETTINGS", json.dumps(seed))
    config = Settings()
    monkeypatch.setattr(Config, "PRE_SEED_SETTINGS", config.PRE_SEED_SETTINGS)
    session.delete(PersistentSettings.get_settings_entry())
    session.flush()

    pre_seed_assets()
    session.expire_all()

    expected = PersistentSettings.with_defaults({**seed, "default_timezone": "Europe/Vienna"})
    initialized = PersistentSettings.get_settings()
    expected["llm_endpoints"] = initialized["llm_endpoints"]
    expected["llm_default_endpoint"] = initialized["llm_default_endpoint"]
    expected["internal_llm_endpoint_id"] = initialized["llm_default_endpoint"]
    assert initialized == expected
    assert PersistentSettings.get_settings_entry().settings["hrag_vector_limit"] == 3
    assert admin_user.profile["onboarding_enabled"] is False
    assert config.PRE_SEED_SETTINGS == seed
    assert PersistentSettings.get_llm_endpoint("chat")["api_key"] == "legacy-test-key"
    assert PersistentSettings.get_llm_endpoint("clustering")["base_url"] == "http://llm-inference:8000/v1"
    assert "chat_llm_api_key" not in initialized

    _, status = PersistentSettings.update({"settings": {"rss_collector_max_entries": 25}})
    assert status == 200
    monkeypatch.setattr(Config, "PRE_SEED_SETTINGS", {"rss_collector_max_entries": 200, "onboarding_enabled": True})
    pre_seed_assets()
    session.expire_all()

    assert PersistentSettings.get_settings() == {**expected, "rss_collector_max_entries": 25}
    assert admin_user.profile["onboarding_enabled"] is False


def test_persistent_settings_cache(session):
    from sqlalchemy import event

    from core.model.settings import Settings as PersistentSettings

    queries = []

    def record_settings_query(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and "FROM settings" in statement:
            queries.append(statement)

    connection = session.connection()
    event.listen(connection, "before_cursor_execute", record_settings_query)
    try:
        original = PersistentSettings.get_settings()
        for _ in range(10):
            assert PersistentSettings.get_settings() == original
        assert len(queries) == 1

        _, status = PersistentSettings.update({"settings": {"default_timezone": "Europe/Vienna", "custom": {"items": [1]}}})
        assert status == 200
        updated = PersistentSettings.get_settings()
        assert updated["default_timezone"] == "Europe/Vienna"
        updated["custom"]["items"].append(2)
        assert PersistentSettings.get_settings()["custom"] == {"items": [1]}

        nested = session.begin_nested()
        entry = PersistentSettings.get_settings_entry()
        entry.settings = {**entry.settings, "default_timezone": "UTC"}
        assert PersistentSettings.get_settings()["default_timezone"] == "UTC"
        nested.rollback()
        assert PersistentSettings.get_settings()["default_timezone"] == "Europe/Vienna"

        before = len(queries)
        session.commit()
        assert PersistentSettings.get_settings()["default_timezone"] == "Europe/Vienna"
        assert len(queries) == before + 1
    finally:
        event.remove(connection, "before_cursor_execute", record_settings_query)


@pytest.mark.parametrize("debug", [False, True])
def test_deployment_llm_default_initialization(session, monkeypatch, debug):
    from sqlalchemy.orm.attributes import flag_modified

    from core.managers.db_manager import db
    from core.managers.db_seed_manager import pre_seed_assets, pre_seed_update, refresh_internal_llm_endpoint
    from core.model.settings import Config
    from core.model.settings import Settings as PersistentSettings

    monkeypatch.setattr(Config, "DEBUG", debug)
    monkeypatch.setenv("LLM_INFERENCE_API_KEY", "inference-test-key")
    defaults = Settings()
    monkeypatch.setattr(Config, "LLM_INFERENCE_API_KEY", defaults.LLM_INFERENCE_API_KEY)
    monkeypatch.setattr(Config, "PRE_SEED_SETTINGS", {})
    session.delete(PersistentSettings.get_settings_entry())
    session.flush()
    pre_seed_assets()
    saved = PersistentSettings.get_settings()
    assert len(saved["llm_endpoints"]) == 1
    endpoint = saved["llm_endpoints"][saved["llm_default_endpoint"]]
    assert endpoint["base_url"] == "http://llm-inference:8000/v1"
    assert endpoint["api_formats"] == {"chat_completions": {"model": "", "base_url": ""}}
    assert endpoint["enabled"] is not debug
    if debug:
        assert PersistentSettings.get_llm_endpoint("chat") is None
    PersistentSettings.save_llm_endpoint({"enabled": True}, saved["llm_default_endpoint"])
    endpoint["enabled"] = True
    assert PersistentSettings.get_llm_endpoint("clustering")["base_url"] == endpoint["base_url"]
    assert PersistentSettings.get_llm_endpoint("summarization")["api_format"] == "chat_completions"

    assert saved["llm_endpoints"][saved["llm_default_endpoint"]]["name"] == "internal"
    assert PersistentSettings.get_llm_endpoint("ner")["api_key"] == "inference-test-key"
    assert "inference-test-key" not in str(PersistentSettings.get_settings_entry().to_dict())

    # Restarts preserve saved model/assignments and rotate the managed secret.
    endpoint_id = saved["llm_default_endpoint"]
    _, status = PersistentSettings.save_llm_endpoint({"model": "administrator-model", "api_key": "saved-key"}, endpoint_id)
    assert status == 200
    PersistentSettings.update({"settings": {"llm_chat_endpoint": endpoint_id}})
    pre_seed_update(db.engine)
    assert PersistentSettings.get_llm_endpoint("chat")["enabled"] is True
    assert PersistentSettings.get_llm_endpoint("chat")["model"] == "administrator-model"
    assert PersistentSettings.get_llm_endpoint("chat")["api_key"] == "inference-test-key"

    entry = PersistentSettings.get_settings_entry()
    entry.settings = {key: value for key, value in entry.settings.items() if key != "internal_llm_endpoint_id"}
    session.commit()
    assert refresh_internal_llm_endpoint()
    assert PersistentSettings.get_settings()["internal_llm_endpoint_id"] == endpoint_id
    assert PersistentSettings.update({"settings": {"internal_llm_endpoint_id": "custom"}})[1] == 400

    # A same-build restart with no default reuses the saved local endpoint.
    PersistentSettings.update({"settings": {"llm_default_endpoint": ""}})
    assert refresh_internal_llm_endpoint()
    assert PersistentSettings.get_settings()["llm_default_endpoint"] == endpoint_id
    assert len(PersistentSettings.get_settings()["llm_endpoints"]) == 1
    assert PersistentSettings.get_llm_endpoint("clustering")["model"] == "administrator-model"

    # A configured external default is authoritative even on deployment updates.
    result, status = PersistentSettings.save_llm_endpoint({"name": "External", "base_url": "https://provider.example/v1", "enabled": True})
    assert status == 200
    PersistentSettings.update({"settings": {"llm_default_endpoint": result["id"]}})
    pre_seed_update(db.engine)
    assert PersistentSettings.get_llm_endpoint("clustering")["base_url"] == "https://provider.example/v1"
    assert PersistentSettings.get_llm_endpoint("chat")["base_url"] == endpoint["base_url"]

    # Omitting bundled inference pauses only the managed endpoint, without changing its saved state.
    with monkeypatch.context() as disabled:
        disabled.setattr(Config, "internal_llm_available", False)
        session.commit()
        assert PersistentSettings.get_llm_endpoint("chat") is None
        assert PersistentSettings.get_llm_endpoint("clustering")["base_url"] == "https://provider.example/v1"
        public = PersistentSettings.get_settings_entry().to_dict()["settings"]
        assert public["llm_endpoints"][endpoint_id]["health"]["status"] == "disabled"
        assert PersistentSettings.get_settings_entry().settings["llm_endpoints"][endpoint_id]["enabled"]
    session.commit()
    assert PersistentSettings.get_llm_endpoint("chat")["model"] == "administrator-model"

    # The internal endpoint is repaired even when an external default is selected.
    from core.model.bot import Bot

    internal_bot = next(bot for bot in session.query(Bot) if bot.type.value == "nlp_bot")
    internal_bot.parameters = {**internal_bot.parameters, "BOT_ENDPOINT": "http://old-bot/ner", "BOT_API_KEY": "old-key"}
    assert not {"BOT_ENDPOINT", "BOT_API_KEY"}.intersection(internal_bot.to_dict()["parameters"])
    values = PersistentSettings.get_settings()
    values["llm_chat_endpoint"] = ""
    del values["llm_endpoints"][endpoint_id]
    PersistentSettings.get_settings_entry().settings = values
    session.commit()
    monkeypatch.setattr(Config, "LLM_INFERENCE_API_KEY", SecretStr("rotated-test-key"))
    pre_seed_update(db.engine)
    saved = PersistentSettings.get_settings()
    assert saved["llm_default_endpoint"] == result["id"]
    internal = next(item for item in saved["llm_endpoints"].values() if item["base_url"] == endpoint["base_url"])
    assert internal["api_key"] == "rotated-test-key"
    assert not {"BOT_ENDPOINT", "BOT_API_KEY"}.intersection(internal_bot.parameters)
    pre_seed_update(db.engine)
    assert PersistentSettings.get_settings()["llm_endpoints"] == saved["llm_endpoints"]

    monkeypatch.setattr(Config, "LLM_INFERENCE_API_KEY", SecretStr(""))
    PersistentSettings.update({"settings": {"llm_default_endpoint": ""}})
    pre_seed_update(db.engine)
    saved = PersistentSettings.get_settings()
    assert saved["llm_endpoints"][saved["llm_default_endpoint"]]["api_key"] == ""

    # A second provider may use the same URL with the new key before the managed provider rotates.
    second, status = PersistentSettings.save_llm_endpoint(
        {"name": "Second internal", "base_url": endpoint["base_url"], "api_key": "next-key"}
    )
    assert status == 200
    entry = PersistentSettings.get_settings_entry()
    values = PersistentSettings.get_settings()
    values["llm_endpoints"] = {second["id"]: values["llm_endpoints"][second["id"]], **values["llm_endpoints"]}
    entry.settings = values
    flag_modified(entry, "settings")  # JSON object equality ignores key order.
    session.commit()
    monkeypatch.setattr(Config, "LLM_INFERENCE_API_KEY", SecretStr("next-key"))
    assert refresh_internal_llm_endpoint()
    assert PersistentSettings.get_settings()["llm_endpoints"][saved["llm_default_endpoint"]]["api_key"] == "next-key"
    assert not refresh_internal_llm_endpoint()

    # A saved, unassigned provider may already use the bundled display name.
    entry = PersistentSettings.get_settings_entry()
    values = PersistentSettings.get_settings()
    values["llm_endpoints"] = {"custom": {**endpoint, "base_url": "https://custom.example/v1"}}
    values["llm_chat_endpoint"] = "custom"
    values["llm_default_endpoint"] = ""
    entry.settings = values
    session.commit()
    pre_seed_update(db.engine)
    values = PersistentSettings.get_settings()
    assert len(values["llm_endpoints"]) == 2
    assert values["llm_default_endpoint"] != "custom"
    assert values["llm_endpoints"]["custom"]["name"] == "internal"
    assert PersistentSettings.get_llm_endpoint("chat")["base_url"] == "https://custom.example/v1"
    PersistentSettings.save_llm_endpoint({"enabled": False}, values["llm_default_endpoint"])
    pre_seed_update(db.engine)
    saved = PersistentSettings.get_settings()
    assert saved["llm_endpoints"][saved["llm_default_endpoint"]]["enabled"] is False
    assert PersistentSettings.get_llm_endpoint("clustering") is None

    # A Decisions-only default could serve classification before Image2Text existed.
    saved["llm_endpoints"]["topics"] = {"name": "Topics", "base_url": "https://topics.example/v1", "api_format": "systemone", "enabled": True}
    saved["llm_default_endpoint"] = "topics"
    for feature in ("chat", "clustering", "summarization", "ner", "sentiment"):
        saved[f"llm_{feature}_endpoint"] = "custom"
    del saved["llm_image2text_endpoint"]
    entry.settings = saved
    session.commit()
    pre_seed_update(db.engine)
    assert PersistentSettings.get_llm_endpoint("classification")["api_format"] == "systemone"
    assert PersistentSettings.get_llm_endpoint("image2text") is None
    assert PersistentSettings.update({"settings": {"llm_image2text_endpoint": "topics"}})[1] == 400
    assert PersistentSettings.update({"settings": {"llm_image2text_endpoint": "custom"}})[1] == 200
    assert PersistentSettings.get_llm_endpoint("image2text")["base_url"] == "https://custom.example/v1"
