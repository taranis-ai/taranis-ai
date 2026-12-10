import json
from collections.abc import Iterator
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from models.assess import NewsItem as IncomingNewsItem
from sqlalchemy import func, select
from sqlalchemy.orm import Mapped

from core.managers.db_manager import db
from core.model.pending_conflict import ConflictAccess, PendingConflict
from core.model.settings import Settings


if TYPE_CHECKING:
    from core.model.story import Story


class NewsItemConflict(PendingConflict):
    __tablename__ = "news_item_conflict"

    matches: Mapped[list[dict]] = db.Column(db.JSON, nullable=False)
    destination_revision: Mapped[int | None] = db.Column(db.Integer)
    edit_articles: Mapped[bool] = db.Column(db.Boolean, nullable=False)

    def current_matches(self) -> tuple[list[dict], bool]:
        from core.model.news_item import NewsItem

        matches = []
        ambiguous_identity = False
        for index, raw in enumerate(self.incoming_story["news_items"]):
            incoming = IncomingNewsItem.from_input(raw)
            by_id, by_content = NewsItem.import_identity_matches(incoming)
            ambiguous = by_id is not None and by_content is not None and by_id.id != by_content.id
            ambiguous_identity |= ambiguous
            for item in (by_id, by_content) if ambiguous else (by_id or by_content,):
                if item is not None and item.story_id is not None:
                    match = {
                        "incoming_index": index,
                        "incoming_news_item_id": incoming.id,
                        "news_item_id": item.id,
                        "existing_story_id": item.story_id,
                    }
                    matches.append(match)
        return matches, ambiguous_identity

    def local_story_ids(self, matches: list[dict]) -> set[str]:
        return {self.id, *(match["existing_story_id"] for match in matches)}

    def form_version(self, stories: dict[str, "Story"], matches: list[dict], ambiguous: bool) -> str:
        revisions = sorted((sid, story.revision) for sid, story in stories.items())
        ownership = [(m["incoming_index"], m["news_item_id"], m["existing_story_id"]) for m in matches]
        digest = sha256(json.dumps([revisions, ownership, ambiguous]).encode()).hexdigest()
        return f"{self.version}:{digest}"

    def form_for(self, access: ConflictAccess) -> dict[str, Any] | None:
        from core.model.story import Story

        matches, ambiguous = self.current_matches()
        stories, missing = Story.get_visible_bulk(sorted(self.local_story_ids(matches)), access.user)
        owners = {m["existing_story_id"] for m in matches}
        if any(sid in owners or Story.get(sid) is not None for sid in missing):
            return None
        if any(not access.permits_articles(story) for story in stories) or not access.permits(self.incoming_story):
            return None
        return {
            "incoming_story_id": self.id,
            "version": self.form_version({story.id: story for story in stories}, matches, ambiguous),
            "incoming_story": self.incoming_story,
            "matches": matches,
            "local_story_ids": [story.id for story in stories],
        }

    @classmethod
    def visible_forms(cls, access: ConflictAccess) -> Iterator[dict]:
        for conflict in cls.pending():
            if form := conflict.form_for(access):
                yield form

    @classmethod
    def item_count(cls, access: ConflictAccess | None = None) -> int:
        matches = (form["matches"] for form in cls.visible_forms(access)) if access else (row.current_matches()[0] for row in cls.pending())
        return sum(len({match["news_item_id"] for match in group}) for group in matches)

    @classmethod
    def enforce_quota(cls) -> None:
        limit = int(Settings.get_settings()["default_news_item_conflict_retention"])
        rows = db.session.execute(select(cls.id, func.json_array_length(cls.matches)).order_by(cls.created.desc(), cls.id.desc()))
        retained = 0
        expired = []
        for story_id, count in rows:
            # Keep a conflict together so every offered replacement includes all expected owners.
            if (retained and retained + count > limit) or limit <= 0:
                expired.append(story_id)
            retained += count
        if expired:
            db.session.execute(db.delete(cls).where(cls.id.in_(expired)))
