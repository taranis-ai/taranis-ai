import json
from typing import Any

from models.assess import NEWS_ITEM_IMPORT_FIELDS
from models.dashboard import StoryConflict as StoryConflictModel
from sqlalchemy.orm import Mapped

from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH
from core.model.pending_conflict import PendingConflict


EDITABLE_STORY_FIELDS = {"attributes", "description", "news_items", "summary", "title"}
EDITABLE_ARTICLE_FIELDS = NEWS_ITEM_IMPORT_FIELDS - {"hash", "last_change", "story_id"}


class StoryConflict(PendingConflict):
    __tablename__ = "story_conflict"
    retention_setting = "default_story_conflict_retention"
    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("story.id", ondelete="CASCADE"), primary_key=True)
    has_proposals: Mapped[str | None] = db.Column(db.String)

    def editor_form(self, local: dict, version: str) -> dict[str, Any]:
        existing, incoming = self.normalize_data(local, self.incoming_story, misp=self.replace_membership)
        return StoryConflictModel(
            story_id=self.id,
            version=version,
            existing_story=existing,
            incoming_story=incoming,
            has_proposals=self.has_proposals,
        ).model_dump()

    @classmethod
    def get_proposal_count(cls) -> int:
        return cls.get_filtered_count(db.select(cls.id).where(cls.has_proposals != ""))

    @classmethod
    def stable_stringify(cls, obj: Any, indent: int = 2) -> str:
        return json.dumps(obj, sort_keys=True, indent=indent, ensure_ascii=False)

    @classmethod
    def normalize_data(cls, current_data: dict[str, Any], new_data: dict[str, Any], misp: bool = False) -> tuple[str, str]:
        article_fields = EDITABLE_ARTICLE_FIELDS | {"hash"} if misp else EDITABLE_ARTICLE_FIELDS

        def editor_document(story: dict[str, Any]) -> str:
            data = {key: value for key, value in story.items() if key in EDITABLE_STORY_FIELDS or key == "id"}
            items = data.get("news_items")
            if isinstance(items, list) and all(isinstance(item, dict) for item in items):
                data["news_items"] = [
                    {key: value for key, value in item.items() if key in article_fields}
                    for item in sorted(items, key=lambda item: item.get("id") or "")
                ]
            return cls.stable_stringify(data)

        return editor_document(current_data), editor_document(new_data)
