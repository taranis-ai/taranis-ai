import json
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from models.assess import NEWS_ITEM_IMPORT_FIELDS
from models.assess import Story as StoryPayload
from models.dashboard import StoryConflict as StoryConflictModel
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Mapped

from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH
from core.model.import_locks import reserve_article_identities, reserve_import_destination
from core.model.pending_conflict import ConflictAccess, PendingConflict
from core.model.settings import Settings
from core.model.user import User


if TYPE_CHECKING:
    from core.model.story import Story


EDITABLE_STORY_FIELDS = frozenset({"attributes", "description", "news_items", "summary", "title"})
EDITABLE_ARTICLE_FIELDS = NEWS_ITEM_IMPORT_FIELDS - {"hash", "last_change", "story_id"}


class StoryConflict(PendingConflict):
    __tablename__ = "story_conflict"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("story.id", ondelete="CASCADE"), primary_key=True)
    has_proposals: Mapped[str | None] = db.Column(db.String)

    @classmethod
    def visible(cls, access: ConflictAccess, story_id: str | None = None) -> Iterator[tuple["Story", "StoryConflict"]]:
        from core.model.story import Story

        query = Story.visible_query(access.user, select(Story, cls).join(cls, cls.id == Story.id))
        if story_id is not None:
            query = query.where(Story.id == story_id)
        for story, conflict in db.session.execute(query.order_by(cls.created, cls.id)):
            if access.permits_articles(story) and access.permits(conflict.incoming_story):
                yield story, conflict

    def editor_form(self, story) -> dict[str, Any]:
        existing, incoming = self.normalize_data(story.to_worker_dict(), self.incoming_story)
        return StoryConflictModel(
            story_id=self.id,
            version=f"{self.version}:{story.revision}",
            existing_story=existing,
            incoming_story=incoming,
            has_proposals=self.has_proposals,
        ).model_dump()

    @classmethod
    def resolve(cls, story_id: str, version: str, resolution: dict[str, Any], user: User) -> tuple[dict[str, Any], int]:
        from core.model.story import Story

        if not isinstance(resolution, dict):
            return {"error": "Invalid story resolution"}, 400
        reserve_import_destination(story_id)
        pending = db.session.get(cls, story_id, populate_existing=True)
        incoming = pending.incoming_story.get("news_items") or [] if pending else []
        submitted = resolution.get("news_items")
        reserve_article_identities([*incoming, *submitted] if isinstance(submitted, list) else incoming)
        story = Story.lock_for_update([story_id]).get(story_id)
        if not story:
            return {"error": "Story not found"}, 404
        if not story.allowed_to_update(user):
            return {"error": "User is not allowed to update story"}, 403
        incoming_version, _, revision = version.partition(":")
        conflict = cls.lock_version(story_id, incoming_version)
        if conflict is None or revision != str(story.revision):
            return {"error": "The conflict changed. Reload before resolving it."}, 409
        access = ConflictAccess(user, write=True)
        if not access.permits_articles(story) or not access.permits(conflict.incoming_story):
            return {"error": "User is not allowed to update story"}, 403
        if "tags" in resolution:
            return {"error": "Edit tags on individual articles."}, 400
        updated_data = {key: value for key, value in conflict.incoming_story.items() if key in EDITABLE_STORY_FIELDS}
        updated_data.update({key: value for key, value in resolution.items() if key in EDITABLE_STORY_FIELDS})
        if "news_items" in updated_data and updated_data["news_items"] is None:
            return {"error": "news_items must be an array"}, 400
        try:
            resolved = StoryPayload.model_validate(updated_data)
        except ValidationError as exc:
            return StoryPayload.validation_error_response(exc, prefix="Invalid story resolution"), 400
        if not access.permits(updated_data):
            return {"error": "User is not allowed to update story"}, 403
        payload = resolved.model_dump(mode="json", include=EDITABLE_STORY_FIELDS - {"news_items"}, exclude_unset=True, exclude_none=False)
        if resolved.news_items is not None:
            payload["news_items"] = [
                item.model_dump(mode="json", include=EDITABLE_ARTICLE_FIELDS, exclude_unset=True, exclude_none=False)
                for item in resolved.news_items
            ]
        response, code = Story.import_story(
            {**payload, "id": story_id}, replace_membership=conflict.replace_membership, edit_articles=True, user=user
        )
        if code == 200 or isinstance(response.get("error"), dict) and response["error"].get("conflicts_number"):
            db.session.delete(conflict)
            db.session.commit()
        else:
            db.session.rollback()
        if code == 200:
            return {"message": "Stories added or updated successfully", "details": {"story_ids": [story_id]}}, 200
        return {"error": "Some stories could not be added", "details": {"errors": [{"error": response["error"]}], "story_ids": []}}, code

    @classmethod
    def get_proposal_count(cls) -> int:
        return cls.get_filtered_count(select(cls.id).where(cls.has_proposals.is_not(None), cls.has_proposals != ""))

    @classmethod
    def stable_stringify(cls, obj: Any, indent: int = 2) -> str:
        return json.dumps(obj, sort_keys=True, indent=indent, ensure_ascii=False)

    @classmethod
    def normalize_data(cls, current_data: dict[str, Any], new_data: dict[str, Any]) -> tuple[str, str]:
        def editor_document(story: dict[str, Any]) -> str:
            data = {key: value for key, value in story.items() if key in EDITABLE_STORY_FIELDS or key == "id"}
            items = data.get("news_items")
            if isinstance(items, list) and all(isinstance(item, dict) for item in items):
                data["news_items"] = [
                    {key: value for key, value in item.items() if key in EDITABLE_ARTICLE_FIELDS}
                    for item in sorted(items, key=lambda item: item.get("id") or "")
                ]
            return cls.stable_stringify(data)

        return editor_document(current_data), editor_document(new_data)

    @classmethod
    def enforce_quota(cls) -> None:
        """Keep only the most recent N conflicts."""
        settings = Settings.get_settings()
        max_items = int(settings.get("default_story_conflict_retention", "200"))

        oldest = select(cls.id).order_by(cls.created.desc(), cls.id.desc()).offset(max_items)
        db.session.execute(db.delete(cls).where(cls.id.in_(oldest)))
