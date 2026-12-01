from __future__ import annotations

import copy
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import UniqueConstraint, func
from sqlalchemy.orm import Mapped, relationship

from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel


if TYPE_CHECKING:
    from core.model.report_item import ReportItem
    from core.model.story import Story
    from core.model.user import User


def _increment_parent_revision(item: Story | ReportItem) -> int:
    db.session.flush()

    table = getattr(item, "__table__")  # noqa: B009
    next_revision = cast(
        int,
        db.session.execute(
            table.update().where(table.c.id == item.id).values(revision=func.coalesce(table.c.revision, 0) + 1).returning(table.c.revision)
        ).scalar_one(),
    )
    item.revision = next_revision
    return next_revision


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

    @staticmethod
    def snapshot_story(story: Story) -> dict[str, Any]:
        return story.to_detail_dict()

    @classmethod
    def create_from_story(cls, story: Story, created_by_id: str | None = None, note: str | None = None) -> StoryRevision:
        next_revision = _increment_parent_revision(story)
        revision = cls()
        revision.story_id = story.id
        revision.revision = next_revision
        revision.created_by_id = created_by_id
        revision.note = note
        revision.data = cls.snapshot_story(story)
        db.session.add(revision)
        return revision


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

    @staticmethod
    def snapshot_report(report: ReportItem) -> dict[str, Any]:
        return report.to_detail_dict()

    @staticmethod
    def data_for_user(data: dict[str, Any], user: User) -> dict[str, Any]:
        """Return a report snapshot as the user may see it.

        Snapshots are stored without a user, so `stories` holds the title and links of every linked Story.
        Stories the user can't read keep only their ID, as in the live report. Snapshots taken before Story
        attributes stopped carrying titles still list them in `story_choices`; those titles are dropped.
        """
        from core.model.story import Story

        data = copy.deepcopy(data)
        if stories := data.get("stories"):
            story_ids = [story["id"] for story in stories if isinstance(story, dict) and isinstance(story.get("id"), str)]
            visible_stories, _ = Story.get_visible_bulk(story_ids, user)
            visible_ids = {story.id for story in visible_stories}
            data["stories"] = [
                story if not isinstance(story, dict) or story.get("id") in visible_ids else {"id": story.get("id")} for story in stories
            ]
        for group in data.get("grouped_attributes") or []:
            for attribute in group.get("attributes") or []:
                render_data = attribute.get("render_data")
                if isinstance(render_data, dict) and isinstance(choices := render_data.get("story_choices"), list):
                    render_data["story_choices"] = [{"id": choice.get("id")} if isinstance(choice, dict) else choice for choice in choices]
        return data

    @classmethod
    def create_from_report(cls, report: ReportItem, created_by_id: str | None = None, note: str | None = None) -> ReportRevision:
        next_revision = _increment_parent_revision(report)
        revision = cls()
        revision.report_item_id = report.id
        revision.revision = next_revision
        revision.created_by_id = created_by_id
        revision.note = note
        revision.data = cls.snapshot_report(report)
        db.session.add(revision)
        return revision
