from __future__ import annotations

import json
from collections.abc import Collection, Iterable
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from models.revision_diff import report_revision_story_ids
from sqlalchemy import UniqueConstraint, select, tuple_
from sqlalchemy.orm import Mapped, relationship

from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel


if TYPE_CHECKING:
    from core.model.report_item import ReportItem
    from core.model.story import Story
    from core.model.user import User


def check_edit_revision(item: Story | ReportItem, data: dict) -> tuple[dict, int] | None:
    if "revision" not in data:
        return None
    expected = data["revision"]
    if type(expected) is not int or expected < 0:
        return {"error": "Revision must be a non-negative integer."}, 400
    if expected != item.revision:
        return {"error": "This item has changed since you opened it. Open the latest version and reapply your changes."}, 409
    return None


def advance_revisions(items: Iterable[Story | ReportItem]) -> None:
    # SQLAlchemy compares the previous revision on each UPDATE. A stale row aborts the transaction.
    for item in items:
        item.revision += 1
    db.session.flush()


def advance_revision(item: Story | ReportItem) -> int:
    advance_revisions([item])
    return item.revision


class StoryRevision(BaseModel):
    __tablename__ = "story_revision"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    story_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("story.id", ondelete="CASCADE"), nullable=False, index=True)
    revision: Mapped[int] = db.Column(db.Integer, nullable=False)
    created_at: Mapped[datetime] = db.Column(db.DateTime, server_default=db.func.now(), nullable=False)
    created_by_id: Mapped[str | None] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    created_by: Mapped[User | None] = relationship("User")
    note: Mapped[str | None] = db.Column(db.Text)
    data: Mapped[dict[str, Any]] = db.Column(db.JSON, nullable=False)

    __table_args__ = (UniqueConstraint("story_id", "revision", name="uq_story_revision_story_rev"),)

    @classmethod
    def review_versions(cls, stories: Collection[Story]) -> dict[str, str]:
        """Bind approval to the actual history row and publication dates that can advance without a content revision."""
        if not stories:
            return {}
        keys = [(story.id, story.revision) for story in stories]
        query = select(cls.story_id, cls.id).where(tuple_(cls.story_id, cls.revision).in_(keys))
        snapshots = dict(db.session.execute(query).all())
        versions = {}
        for story in stories:
            dates = sorted((item.id, item.published.isoformat() if item.published else None) for item in story.news_items)
            state = (story.id, story.revision, snapshots.get(story.id), dates)
            versions[story.id] = sha256(json.dumps(state).encode()).hexdigest()
        return versions


class ReportRevision(BaseModel):
    __tablename__ = "report_revision"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    report_item_id: Mapped[str] = db.Column(
        db.String(UUID_STR_LENGTH), db.ForeignKey("report_item.id", ondelete="CASCADE"), nullable=False, index=True
    )
    revision: Mapped[int] = db.Column(db.Integer, nullable=False)
    created_at: Mapped[datetime] = db.Column(db.DateTime, server_default=db.func.now(), nullable=False)
    created_by_id: Mapped[str | None] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("user.id", ondelete="SET NULL"), nullable=True)
    created_by: Mapped[User | None] = relationship("User")
    note: Mapped[str | None] = db.Column(db.Text)
    data: Mapped[dict[str, Any]] = db.Column(db.JSON, nullable=False)

    __table_args__ = (UniqueConstraint("report_item_id", "revision", name="uq_report_revision_report_rev"),)

    def data_for_api(self) -> dict[str, Any]:
        # Older snapshots can contain Story objects. Project only IDs without modifying persisted history.
        data = deepcopy(self.data)
        data["stories"] = report_revision_story_ids(data.get("stories"))
        for group in data.get("grouped_attributes") or []:
            for attribute in group.get("attributes") or []:
                render_data = attribute.get("render_data")
                if isinstance(render_data, dict) and isinstance(choices := render_data.get("story_choices"), list):
                    render_data["story_choices"] = [{"id": story_id} for story_id in report_revision_story_ids(choices)]
        return data
