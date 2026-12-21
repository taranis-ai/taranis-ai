from collections.abc import Mapping
from copy import deepcopy
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from models.hrag import EmbeddingSettings, ExtractionReasoningEffort, HragIndexIntervalMinutes
from models.llm import DECISIONS_FEATURES, LLM_FEATURES, LLMEndpoint, LLMProvider
from models.news_image import MAX_RETAINED_IMAGES
from models.queue_suspension import QueueState
from pydantic import TypeAdapter
from sqlalchemy import event
from sqlalchemy.orm import Mapped, Session

from core.config import Config
from core.log import logger
from core.managers.db_manager import db
from core.managers.db_seed_manager import INTERNAL_LLM_URL
from core.model.base_model import UUID_STR_LENGTH, BaseModel
from core.model.role import TLPLevel


_SETTINGS_CACHE_KEY = "core.settings"
HRAG_FEATURES = ("embedding", "extraction", "extraction_verification", "graph_planning")


@event.listens_for(Session, "after_flush")
@event.listens_for(Session, "after_transaction_end")
def _clear_settings_cache(session, _context):
    session.info.pop(_SETTINGS_CACHE_KEY, None)


class Settings(BaseModel):
    __tablename__ = "settings"

    SINGLETON_KEY = "settings"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    singleton_key: Mapped[str] = db.Column(db.String(64), unique=True, nullable=False, default=SINGLETON_KEY)

    settings: Mapped["dict"] = db.Column(db.JSON)

    def __init__(self, settings: dict | None = None):
        self.id = self.uuid7_str()
        self.singleton_key = self.SINGLETON_KEY
        self.settings = self.with_defaults(settings)
        self._validate_llm_settings(self.settings)

    @classmethod
    def with_defaults(cls, settings: Mapping[str, Any] | None = None) -> dict[str, Any]:
        merged: dict[str, Any] = dict(settings) if isinstance(settings, Mapping) else {}
        merged.setdefault("default_collector_proxy", "")
        merged.setdefault("default_collector_interval", "0 */8 * * *")
        merged.setdefault("rss_collector_max_entries", 42)
        merged.setdefault("news_item_image_limit", MAX_RETAINED_IMAGES)
        merged.setdefault("collection_group_threshold", 85)
        merged.setdefault("collection_lookback_days", 30)
        merged.setdefault("default_bot_lookback_days", 7)
        merged.setdefault("default_tlp_level", TLPLevel.CLEAR.value)
        merged.setdefault("default_story_conflict_retention", "200")
        merged.setdefault("default_news_item_conflict_retention", "200")
        merged.setdefault("default_timezone", None)
        merged.setdefault("onboarding_enabled", True)
        # Convert the old Chat configuration once, without opting worker jobs into it.
        if "llm_endpoints" not in merged:
            merged["llm_endpoints"] = {}
            if merged.get("chat_llm_base_url"):
                merged["llm_endpoints"]["existing-chat"] = LLMEndpoint(
                    name="Existing Chat provider",
                    base_url=merged["chat_llm_base_url"],
                    api_key=merged.get("chat_llm_api_key", ""),
                    model=merged.get("chat_llm_model", ""),
                    api_format=merged.get("chat_llm_api_format", "responses"),
                    timeout=merged.get("chat_llm_timeout", 120),
                    enabled=not Config.DEBUG,
                ).model_dump()
                merged["llm_chat_endpoint"] = "existing-chat"
        for key in list(merged):
            if key.startswith("chat_llm_"):
                merged.pop(key)
        merged["llm_endpoints"] = {
            key: LLMProvider.model_validate({"enabled": not Config.DEBUG, **endpoint}).model_dump()
            for key, endpoint in merged["llm_endpoints"].items()
        }
        merged.setdefault("llm_default_endpoint", "")
        for feature in LLM_FEATURES:
            merged.setdefault(f"llm_{feature}_endpoint", "")
        merged.setdefault("chat_max_stories", 5)
        merged.setdefault("hrag_extraction_reasoning_effort", "low")
        merged.setdefault("hrag_index_interval_minutes", 60)
        merged.setdefault("hrag_relationship_verification_enabled", False)
        merged.setdefault("hrag_embedding_limit", Config.HRAG_EMBEDDING_LIMIT)
        merged.setdefault("hrag_vector_limit", Config.HRAG_VECTOR_LIMIT)
        merged.update(EmbeddingSettings.model_validate(merged).model_dump())
        return merged

    @classmethod
    def effective_settings(cls, settings: Mapping[str, Any] | None) -> dict[str, Any]:
        values = cls.with_defaults(settings)
        internal = values["llm_endpoints"].get(values.get("internal_llm_endpoint_id"))
        if internal and internal["base_url"] == INTERNAL_LLM_URL and not Config.internal_llm_available:
            internal["enabled"] = False
        return values

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        public_settings = deepcopy(self.effective_settings(self.settings))
        public_settings.pop("collector_state", None)
        public_settings.pop("internal_llm_endpoint_id", None)
        from core.service.endpoint_health import get_status

        for endpoint_id, endpoint in public_settings["llm_endpoints"].items():
            endpoint["health"] = get_status("llm", endpoint_id, public_settings)
            endpoint["api_key_configured"] = bool(endpoint.pop("api_key", ""))
        data["settings"] = public_settings
        return data

    @classmethod
    def update(cls, data) -> tuple[dict, int]:
        if not isinstance(data, dict):
            return {"error": "Invalid settings payload"}, 400

        settings = cls.get_settings_entry(for_update=True)
        if settings is None:
            logger.debug("No Settings entry found")
            return {"error": "Error updating settings"}, 404

        raw_update_data = data.get("settings", {})
        if not isinstance(raw_update_data, Mapping):
            return {"error": "settings must be a JSON object"}, 400
        try:
            update_data = cls._normalize_update_data(dict(raw_update_data))
        except (TypeError, ValueError):
            return {"error": "Invalid timezone"}, 400
        try:
            cls._normalize_collection_settings(update_data)
        except (TypeError, ValueError):
            return {"error": "Collection threshold must be 1–100 and lookback days must be 1–36500"}, 400
        if "default_bot_lookback_days" in update_data:
            try:
                update_data["default_bot_lookback_days"] = cls._validate_non_negative_int(update_data["default_bot_lookback_days"])
            except (TypeError, ValueError):
                return {"error": "Invalid bot lookback setting"}, 400
        if "news_item_image_limit" in update_data:
            try:
                update_data["news_item_image_limit"] = cls._validate_image_limit(update_data["news_item_image_limit"])
            except (TypeError, ValueError):
                return {"error": f"Images per news item must be between 1 and {MAX_RETAINED_IMAGES}"}, 400
        if "rss_collector_max_entries" in update_data:
            try:
                update_data["rss_collector_max_entries"] = cls._validate_non_negative_int(update_data["rss_collector_max_entries"])
                if update_data["rss_collector_max_entries"] == 0:
                    raise ValueError
            except (TypeError, ValueError):
                return {"error": "Invalid RSS collector entry limit"}, 400
        if "onboarding_enabled" in update_data:
            try:
                update_data["onboarding_enabled"] = cls._validate_bool(update_data["onboarding_enabled"])
            except ValueError:
                return {"error": "Invalid onboarding setting"}, 400

        current_settings = cls.with_defaults(settings.settings)
        if {"llm_endpoints", "internal_llm_endpoint_id"}.intersection(update_data) or any(key.startswith("chat_llm_") for key in update_data):
            return {"error": "Manage providers in LLM Endpoints"}, 400
        for key in ("llm_default_endpoint", *(f"llm_{feature}_endpoint" for feature in LLM_FEATURES)):
            if key in update_data and (
                not isinstance(update_data[key], str) or (update_data[key] and update_data[key] not in current_settings["llm_endpoints"])
            ):
                return {"error": "Select an existing LLM endpoint"}, 400
        for feature in HRAG_FEATURES:
            if endpoint_id := update_data.get(f"llm_{feature}_endpoint"):
                provider = LLMProvider.model_validate(current_settings["llm_endpoints"][endpoint_id])
                if feature == "extraction_verification" and endpoint_id == current_settings["llm_extraction_verification_endpoint"]:
                    # Enabling verification is validated against the merged settings below.
                    continue
                if feature == "extraction_verification" and (not provider.enabled or not provider.supports(feature)):
                    return {"error": "HRAG relationship verification requires an enabled realtime Decisions endpoint."}, 400
                if (provider.for_feature(feature) or {}).get("processing_mode") != "realtime":
                    return {"error": "HRAG requires a compatible realtime endpoint"}, 400
        assignments = {**current_settings, **update_data}
        if cls._chat_uses_batch(assignments):
            return {"error": "Chat requires a realtime LLM endpoint. Assign Chat explicitly before using a batch default."}, 400
        if cls._generative_feature_uses_decisions(assignments):
            return {
                "error": "Decisions endpoints support sentiment, topic classification and HRAG relationship verification. Use a Responses or Chat Completions default."
            }, 400
        for feature in DECISIONS_FEATURES:
            key = f"llm_{feature}_endpoint"
            if key not in update_data and "llm_default_endpoint" not in update_data:
                continue
            if endpoint_id := assignments.get(key):
                if key in update_data and not LLMProvider.model_validate(assignments["llm_endpoints"][endpoint_id]).supports(feature):
                    return {"error": f"{LLM_FEATURES[feature]} requires a realtime Decisions endpoint."}, 400
                continue
            if not assignments.get("llm_default_endpoint") or cls.get_llm_endpoint(feature, assignments):
                continue
            if cls.get_llm_endpoint(feature, current_settings):
                from core.model.bot import Bot

                if any(bot.llm_feature == feature and not bot.parameters.get("LLM_ENDPOINT") for bot in db.session.scalars(db.select(Bot))):
                    return {
                        "error": f"Assign {LLM_FEATURES[feature].lower()} to an enabled Decisions endpoint before changing its default."
                    }, 400
        if Config.HRAG_ENABLED:
            default_id = assignments["llm_default_endpoint"] or None
            for feature in HRAG_FEATURES:
                if assignments[f"llm_{feature}_endpoint"] or cls.get_llm_endpoint_id(feature, current_settings) == default_id:
                    continue
                previous = cls.get_llm_endpoint(feature, current_settings) or {}
                inherited = cls.get_llm_endpoint(feature, assignments) or {}
                if previous.get("processing_mode") == "realtime" and inherited.get("processing_mode") != "realtime":
                    return {"error": f"Assign a compatible realtime endpoint to {LLM_FEATURES[feature]} before changing its default."}, 400
        if "chat_max_stories" in update_data:
            try:
                value = cls._validate_non_negative_int(update_data["chat_max_stories"])
                if not 1 <= value <= 20:
                    raise ValueError
                update_data["chat_max_stories"] = value
            except (TypeError, ValueError):
                return {"error": "Maximum stories must be between 1 and 20"}, 400
        if "hrag_relationship_verification_enabled" in update_data:
            try:
                update_data["hrag_relationship_verification_enabled"] = TypeAdapter(bool).validate_python(
                    update_data["hrag_relationship_verification_enabled"]
                )
            except ValueError:
                return {"error": "Invalid HRAG relationship verification setting"}, 400
        verification_settings = {**current_settings, **update_data}
        if (
            verification_settings["hrag_relationship_verification_enabled"]
            and (
                {"hrag_relationship_verification_enabled", "llm_extraction_verification_endpoint"}.intersection(update_data)
                or (Config.HRAG_ENABLED and "llm_default_endpoint" in update_data)
            )
            and not cls.get_llm_endpoint("extraction_verification", verification_settings)
        ):
            return {
                "error": "Enable a realtime Decisions endpoint and assign it to HRAG relationship verification before enabling verification."
            }, 400
        if "hrag_index_interval_minutes" in update_data:
            try:
                update_data["hrag_index_interval_minutes"] = TypeAdapter(HragIndexIntervalMinutes).validate_python(
                    update_data["hrag_index_interval_minutes"]
                )
            except ValueError:
                return {"error": "HRAG indexing interval must be between 0 and 525600 minutes"}, 400
        if embedding_keys := EmbeddingSettings.model_fields.keys() & update_data.keys():
            try:
                update_data.update(EmbeddingSettings.model_validate(assignments).model_dump(include=embedding_keys))
            except ValueError:
                return {"error": "Invalid semantic search settings. Use valid limits and overlap less than half the chunk size."}, 400
        if "hrag_extraction_reasoning_effort" in update_data:
            try:
                update_data["hrag_extraction_reasoning_effort"] = TypeAdapter(ExtractionReasoningEffort).validate_python(
                    update_data["hrag_extraction_reasoning_effort"]
                )
            except ValueError:
                return {"error": "Select a supported HRAG extraction reasoning effort"}, 400

        if "collector_state" in update_data:
            return {"error": "Manage the collector stop on OSINT Sources"}, 400
        previous_extraction_endpoint = cls.get_llm_endpoint_id("extraction", current_settings)
        if update_data:
            onboarding_changed = (
                "onboarding_enabled" in update_data and update_data["onboarding_enabled"] != current_settings["onboarding_enabled"]
            )
            current_settings.update(update_data)
            settings.settings = current_settings
            if onboarding_changed:
                from core.model.user import User

                User.set_onboarding_enabled_for_all(current_settings["onboarding_enabled"])
        db.session.commit()
        if any(key == "llm_default_endpoint" or key.startswith("llm_") and key.endswith("_endpoint") for key in update_data):
            from core.model.bot import Bot

            Bot.schedule_all_bots()
        probe_failure = {}
        probe_keys = {"hrag_extraction_reasoning_effort", "llm_default_endpoint", "llm_extraction_endpoint"}
        if Config.HRAG_ENABLED and probe_keys.intersection(update_data):
            from core.service.endpoint_health import read_state, schedule_check

            # Redis may still hold the old assignment if the previous save could not queue its check.
            endpoint_id = cls.get_llm_endpoint_id("extraction", current_settings)
            for checked_id, config in current_settings["llm_endpoints"].items():
                if not config["enabled"]:
                    continue
                if checked_id not in (previous_extraction_endpoint, endpoint_id) and not read_state("llm", checked_id).get("extraction"):
                    continue
                if not schedule_check("llm", checked_id, preserve_active=True, preserve_success=True):
                    probe_failure = {"probe_queued": False}
        if "hrag_index_interval_minutes" in update_data and Config.HRAG_ENABLED:
            from core.managers.queue_manager import queue_manager

            if not queue_manager.schedule_hrag_indexing():
                return {
                    **probe_failure,
                    "saved": True,
                    "error": "Settings saved, but the indexing schedule could not be applied. Retry saving the interval.",
                }, 503
        message = "Settings saved, but an extraction health check could not be queued." if probe_failure else "Successfully updated settings"
        return {"message": message, "settings": settings.to_dict()["settings"], **probe_failure}, 200

    @classmethod
    def _validate_llm_settings(cls, values: dict) -> None:
        values["hrag_relationship_verification_enabled"] = TypeAdapter(bool).validate_python(values["hrag_relationship_verification_enabled"])
        values["hrag_index_interval_minutes"] = TypeAdapter(HragIndexIntervalMinutes).validate_python(values["hrag_index_interval_minutes"])
        endpoints = {key: LLMProvider.model_validate(value).model_dump() for key, value in values["llm_endpoints"].items()}
        names = [endpoint["name"].casefold() for endpoint in endpoints.values()]
        if len(names) != len(set(names)):
            raise ValueError("Duplicate LLM endpoint names")
        for key in ("llm_default_endpoint", *(f"llm_{feature}_endpoint" for feature in LLM_FEATURES)):
            if values[key] and values[key] not in endpoints:
                raise ValueError("Unknown LLM endpoint assignment")
        values["llm_endpoints"] = endpoints
        if cls._chat_uses_batch(values):
            raise ValueError("Chat requires a realtime LLM endpoint")
        if cls._generative_feature_uses_decisions(values):
            raise ValueError("Decisions endpoints support sentiment, topic classification and HRAG relationship verification")
        values["chat_max_stories"] = cls._validate_non_negative_int(values["chat_max_stories"])
        values["hrag_extraction_reasoning_effort"] = TypeAdapter(ExtractionReasoningEffort).validate_python(
            values["hrag_extraction_reasoning_effort"]
        )
        if not 1 <= values["chat_max_stories"] <= 20:
            raise ValueError("Maximum stories must be between 1 and 20")

    @classmethod
    def _chat_uses_batch(cls, values: dict) -> bool:
        endpoint_id = values.get("llm_chat_endpoint") or values.get("llm_default_endpoint")
        endpoint = values.get("llm_endpoints", {}).get(endpoint_id)
        return bool(endpoint and endpoint.get("processing_mode") == "openrouter_batch")

    @classmethod
    def _generative_feature_uses_decisions(cls, values: dict) -> bool:
        for feature in LLM_FEATURES.keys() - {*DECISIONS_FEATURES, *HRAG_FEATURES}:
            endpoint_id = values.get(f"llm_{feature}_endpoint")
            # A saved Decisions-only default can predate the optional Image2Text feature.
            if not endpoint_id and feature != "image2text":
                endpoint_id = values.get("llm_default_endpoint")
            endpoint = values.get("llm_endpoints", {}).get(endpoint_id, {})
            if endpoint and not LLMProvider.model_validate(endpoint).supports(feature):
                return True
        return False

    @classmethod
    def get_llm_endpoint_id(cls, feature: str, settings: dict) -> str | None:
        return settings.get(f"llm_{feature}_endpoint") or settings.get("llm_default_endpoint") or None

    @classmethod
    def get_llm_endpoint(cls, feature: str, settings: dict | None = None) -> dict | None:
        if feature not in LLM_FEATURES:
            return None
        values = settings if settings is not None else cls.get_settings()
        endpoint_id = cls.get_llm_endpoint_id(feature, values)
        endpoint = values.get("llm_endpoints", {}).get(endpoint_id)
        return LLMProvider.model_validate(endpoint).for_feature(feature) if endpoint and endpoint.get("enabled", True) else None

    @classmethod
    def save_llm_endpoint(cls, data: dict | None, endpoint_id: str | None = None, *, delete: bool = False) -> tuple[dict, int]:
        """Require callers to name the delete flag because it removes the endpoint and its stored credentials."""
        entry = cls.get_settings_entry(for_update=True)
        if entry is None:
            return {"error": "Settings not found"}, 404
        values = cls.with_defaults(entry.settings)
        endpoints = dict(values["llm_endpoints"])
        previous = LLMProvider.model_validate(endpoints[endpoint_id]) if endpoint_id in endpoints else None
        if delete:
            from core.model.bot import Bot

            if endpoint_id is None or endpoint_id not in endpoints:
                return {"error": "LLM endpoint not found"}, 404
            if endpoint_id in [values.get("llm_default_endpoint"), *(values.get(f"llm_{feature}_endpoint") for feature in LLM_FEATURES)]:
                return {"error": "Reassign this endpoint before deleting it"}, 409
            if any(bot.parameters.get("LLM_ENDPOINT") == endpoint_id for bot in db.session.execute(db.select(Bot)).scalars()):
                return {"error": "Reassign this endpoint before deleting it"}, 409
            endpoints.pop(endpoint_id)
        else:
            if endpoint_id is not None and endpoint_id not in endpoints:
                return {"error": "LLM endpoint not found"}, 404
            if not isinstance(data, dict):
                return {"error": "Invalid LLM endpoint"}, 400
            submitted = dict(data)
            if submitted.get("api_formats") == {}:
                return {"error": "Enable at least one API format for this endpoint."}, 400
            try:
                clear_key = cls._validate_bool(submitted.pop("api_key_clear", False))
                existing = endpoints.get(endpoint_id, {})
                if "api_formats" not in submitted and ("api_format" in submitted or "model" in submitted):
                    # Preserve the existing single-format API for integrations and saved configurations.
                    current_format = next(iter(existing.get("api_formats", {"responses": {}})))
                    api_format = submitted.pop("api_format", current_format)
                    api_config = dict(existing.get("api_formats", {}).get(api_format, {}))
                    api_config.setdefault("model", existing.get("api_formats", {}).get(current_format, {}).get("model", ""))
                    if "model" in submitted:
                        api_config["model"] = submitted.pop("model")
                    formats = dict(existing.get("api_formats", {})) if api_format == current_format else {}
                    submitted["api_formats"] = {**formats, api_format: api_config}
                if "enabled" in submitted:
                    submitted["enabled"] = cls._validate_bool(submitted["enabled"])
                elif endpoint_id is None:
                    submitted["enabled"] = not Config.DEBUG
                if clear_key:
                    submitted["api_key"] = ""
                elif "api_key" not in submitted or (isinstance(submitted["api_key"], str) and not submitted["api_key"].strip()):
                    submitted["api_key"] = existing.get("api_key", "")
                endpoint = LLMProvider.model_validate({**existing, **submitted}).model_dump()
            except (TypeError, ValueError):
                return {
                    "error": "Invalid LLM endpoint. Check the name, base URL, model, API format, dimensions (1–16000), processing mode, and positive timeout."
                }, 400
            if any(item["name"].casefold() == endpoint["name"].casefold() for key, item in endpoints.items() if key != endpoint_id):
                return {"error": "An LLM endpoint with this name already exists"}, 400
            endpoint_id = endpoint_id or cls.uuid7_str()
            endpoints[endpoint_id] = endpoint
        values["llm_endpoints"] = endpoints
        if cls._chat_uses_batch(values):
            return {"error": "Chat requires a realtime LLM endpoint. Reassign Chat before changing this endpoint to batch."}, 400
        if cls._generative_feature_uses_decisions(values):
            return {
                "error": "Decisions endpoints support sentiment, topic classification and HRAG relationship verification. Reassign other features first."
            }, 400
        from core.model.bot import Bot

        provider = LLMProvider.model_validate(endpoints[endpoint_id]) if endpoint_id in endpoints else None
        lost_features = {
            feature for feature in LLM_FEATURES if provider and previous and previous.supports(feature) and not provider.supports(feature)
        }
        for feature in HRAG_FEATURES:
            if Config.HRAG_ENABLED and provider and endpoint_id == cls.get_llm_endpoint_id(feature, values):
                was_realtime = previous and (previous.for_feature(feature) or {}).get("processing_mode") == "realtime"
                if (values.get(f"llm_{feature}_endpoint") or was_realtime) and (provider.for_feature(feature) or {}).get(
                    "processing_mode"
                ) != "realtime":
                    return {"error": "Reassign HRAG before changing this endpoint's capability or processing mode"}, 400
        for feature in DECISIONS_FEATURES:
            if feature in lost_features and endpoint_id == (values.get(f"llm_{feature}_endpoint") or values.get("llm_default_endpoint")):
                return {"error": f"Reassign {LLM_FEATURES[feature].lower()} before changing this endpoint's API format."}, 400
        for bot in db.session.execute(db.select(Bot)).scalars():
            if bot.llm_feature in lost_features and bot.get_llm_endpoint_id(values) == endpoint_id:
                return {"error": "Reassign incompatible bots before changing this endpoint's API format."}, 400
        entry.settings = values
        db.session.commit()
        from core.service.endpoint_health import schedule_check

        Bot.schedule_all_bots()
        scheduled = schedule_check("llm", endpoint_id)
        if not scheduled and provider and provider.enabled:
            return {"message": "LLM endpoint saved, but its health check could not be queued.", "probe_queued": False, "id": endpoint_id}, 200
        return {"message": "LLM endpoint deleted" if delete else "LLM endpoint saved", "id": endpoint_id}, 200

    @classmethod
    def initialize(cls):
        if settings := cls.get_settings_entry(for_update=True):
            onboarding_missing = "onboarding_enabled" not in (settings.settings or {})
            settings.settings = cls.with_defaults(settings.settings)
            cls._validate_llm_settings(settings.settings)
        else:
            seed = cls._normalize_update_data(Config.PRE_SEED_SETTINGS)
            cls._normalize_collection_settings(seed)
            for key in ("default_bot_lookback_days", "rss_collector_max_entries"):
                if key in seed:
                    seed[key] = cls._validate_non_negative_int(seed[key])
            if "news_item_image_limit" in seed:
                seed["news_item_image_limit"] = cls._validate_image_limit(seed["news_item_image_limit"])
            if seed.get("rss_collector_max_entries") == 0:
                raise ValueError("Invalid RSS collector entry limit")
            if "onboarding_enabled" in seed:
                seed["onboarding_enabled"] = cls._validate_bool(seed["onboarding_enabled"])
            settings = cls(seed)
            onboarding_missing = True
            db.session.add(settings)

        if onboarding_missing:
            from core.model.user import User

            User.set_onboarding_enabled_for_all(settings.settings["onboarding_enabled"])

        db.session.commit()

    @classmethod
    def get_collector_state(cls, for_update: bool = False) -> QueueState:
        # Read just the control state. Workers must fail closed if the singleton is missing.
        query = db.select(cls.settings["collector_state"]).filter_by(singleton_key=cls.SINGLETON_KEY)
        state = db.session.execute(cls._lock_settings_row(query) if for_update else query).scalar_one()
        return QueueState.model_validate(state) if state is not None else QueueState(stopped=False, resumed_at=0)

    @classmethod
    def get_settings(cls) -> dict:
        session = db.session()
        # Keep normal query autoflush semantics when there are pending writes.
        if _SETTINGS_CACHE_KEY in session.info and not (session.new or session.dirty or session.deleted):
            return deepcopy(session.info[_SETTINGS_CACHE_KEY])
        settings = cls.get_settings_entry()
        if settings is None:
            logger.debug("No Settings entry found")
            return {}
        snapshot = deepcopy(cls.effective_settings(settings.settings))
        session.info[_SETTINGS_CACHE_KEY] = snapshot
        return deepcopy(snapshot)

    @classmethod
    def _normalize_update_data(cls, data: dict) -> dict:
        normalized = dict(data)
        if "default_timezone" in normalized:
            normalized["default_timezone"] = cls._validate_timezone(normalized.get("default_timezone"))
        return normalized

    @staticmethod
    def _validate_timezone(value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise TypeError("Invalid timezone: must be a string")
        timezone_name = value.strip()
        if not timezone_name:
            return None
        try:
            ZoneInfo(timezone_name)
        except ZoneInfoNotFoundError:
            raise ValueError(f"Invalid timezone: {timezone_name}") from None
        return timezone_name

    @staticmethod
    def _validate_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
            return value.strip().lower() == "true"
        raise ValueError("Invalid boolean")

    @staticmethod
    def _validate_non_negative_int(value: Any) -> int:
        if isinstance(value, bool):
            raise TypeError("Invalid non-negative integer")
        if isinstance(value, int):
            normalized = value
        elif isinstance(value, str) and value.strip().isdecimal():
            normalized = int(value.strip())
        else:
            raise ValueError("Invalid non-negative integer")
        if normalized < 0:
            raise ValueError("Invalid non-negative integer")
        return normalized

    @classmethod
    def _validate_image_limit(cls, value: Any) -> int:
        limit = cls._validate_non_negative_int(value)
        if not 1 <= limit <= MAX_RETAINED_IMAGES:
            raise ValueError("Invalid image limit")
        return limit

    @classmethod
    def _normalize_collection_settings(cls, data: dict) -> None:
        for key, maximum in (("collection_group_threshold", 100), ("collection_lookback_days", 36500)):
            if key in data:
                value = cls._validate_non_negative_int(data[key])
                if not 1 <= value <= maximum:
                    raise ValueError("Invalid collection setting")
                data[key] = value

    @classmethod
    def _lock_settings_row(cls, query):
        if db.engine.dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. Acquire the write lock before reading the shared JSON.
            db.session.execute(db.update(cls).where(cls.singleton_key == cls.SINGLETON_KEY).values(singleton_key=cls.SINGLETON_KEY))
        return query.with_for_update().execution_options(populate_existing=True)

    @classmethod
    def get_settings_entry(cls, for_update: bool = False) -> "Settings | None":
        query = db.select(cls).filter_by(singleton_key=cls.SINGLETON_KEY)
        return cls.get_first(cls._lock_settings_row(query) if for_update else query)

    @classmethod
    def get(cls, item_id):
        if item_id in (1, "1", cls.SINGLETON_KEY):
            return cls.get_settings_entry()
        return super().get(item_id)
