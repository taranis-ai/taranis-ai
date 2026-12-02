from hashlib import sha256
from typing import TYPE_CHECKING, Any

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

    def local_story_ids(self) -> set[str]:
        return {self.id, *(match["existing_story_id"] for match in self.matches)}

    def form_version(self, stories: dict[str, "Story"]) -> str:
        revisions = [str(stories[sid].revision) if sid in stories else "absent" for sid in sorted(self.local_story_ids())]
        return f"{self.version}:{sha256(','.join(revisions).encode()).hexdigest()}"

    def form_for(self, access: ConflictAccess) -> dict[str, Any] | None:
        from core.model.story import Story

        stories, missing = Story.get_visible_bulk(sorted(self.local_story_ids()), access.user)
        owners = {m["existing_story_id"] for m in self.matches}
        if any(sid in owners or Story.get(sid) is not None for sid in missing):
            return None
        if any(not access.permits_articles(story) for story in stories) or not access.permits(self.incoming_story):
            return None
        return {
            "incoming_story_id": self.id,
            "version": self.form_version({story.id: story for story in stories}),
            "incoming_story": self.incoming_story,
            "matches": self.matches,
            "local_story_ids": [story.id for story in stories],
        }

    @classmethod
    def item_count(cls) -> int:
        return db.session.scalar(select(func.sum(func.json_array_length(cls.matches)))) or 0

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
