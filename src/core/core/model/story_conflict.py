import json
from dataclasses import dataclass
from typing import Any, ClassVar

from models.dashboard import StoryConflict as StoryConflictModel

from core.log import logger
from core.model.settings import Settings


STORY_CONFLICT_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "attributes",
        "description",
        "id",
        "news_items",
        "summary",
        "tags",
        "title",
        "author",
        "content",
        "hash",
        "link",
        "review",
        "source",
        "osint_source_id",
    }
)


@dataclass
class StoryConflict:
    story_id: str
    incoming_story: dict[str, Any]
    has_proposals: str | None = None
    conflict_store: ClassVar[dict[str, "StoryConflict"]] = {}

    def to_dict(self, local: dict, version: str) -> dict[str, Any]:
        existing, incoming = self.normalize_data(local, self.incoming_story)
        return StoryConflictModel(
            story_id=self.story_id,
            version=version,
            existing_story=existing,
            incoming_story=incoming,
            has_proposals=self.has_proposals,
        ).model_dump()

    @classmethod
    def flush_store(cls) -> None:
        cls.conflict_store.clear()
        logger.debug("Conflict store flushed")

    @classmethod
    def get_proposal_count(cls) -> int:
        logger.debug(f"with count {len(cls.conflict_store.values())}")
        return sum(bool(conflict.has_proposals) for conflict in cls.conflict_store.values())

    @classmethod
    def keep_keys_deep(cls, obj: Any, allowed_keys: frozenset[str]) -> Any:
        if isinstance(obj, list):
            return [cls.keep_keys_deep(item, allowed_keys) for item in obj]

        if isinstance(obj, dict):
            return {key: cls.keep_keys_deep(value, allowed_keys) for key, value in obj.items() if key in allowed_keys}

        return obj

    @classmethod
    def stable_stringify(cls, obj: Any, indent: int = 2) -> str:
        return json.dumps(obj, sort_keys=True, indent=indent, ensure_ascii=False)

    @classmethod
    def normalize_data(cls, current_data: dict[str, Any], new_data: dict[str, Any]) -> tuple[str, str]:
        normalized_current = cls.keep_keys_deep(current_data, STORY_CONFLICT_ALLOWED_KEYS)
        normalized_new = cls.keep_keys_deep(new_data, STORY_CONFLICT_ALLOWED_KEYS)
        for data in (normalized_current, normalized_new):
            if isinstance(data.get("news_items"), list) and all(isinstance(item, dict) for item in data["news_items"]):
                data["news_items"] = sorted(data["news_items"], key=lambda item: item.get("id") or "")
        return cls.stable_stringify(normalized_current), cls.stable_stringify(normalized_new)

    @classmethod
    def enforce_quota(cls) -> None:
        """Keep only the most recent N conflicts."""
        settings = Settings.get_settings()
        max_items = int(settings.get("default_story_conflict_retention", "200"))

        if len(cls.conflict_store) > max_items:
            excess = len(cls.conflict_store) - max_items

            # NOTE: dict insertion order == insertion order (Python 3.7+)
            oldest_keys = list(cls.conflict_store.keys())[:excess]
            for k in oldest_keys:
                cls.conflict_store.pop(k, None)

            logger.info(f"Trimmed {excess} oldest conflicts from Story conflicts store")
