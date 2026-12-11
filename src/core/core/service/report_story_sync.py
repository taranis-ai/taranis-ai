from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Literal

from core.managers.db_manager import db
from core.model.attribute import AttributeType
from core.service.misp_auto_update import refresh_misp_auto_update_jobs
from core.service.story import StoryService


if TYPE_CHECKING:
    from core.model.report_item import ReportItem
    from core.model.story import Story
    from core.model.user import User


ReportStoryAction = Literal["attach", "detach"]


class ReportStorySyncService:
    @staticmethod
    def parse_story_ids(raw_value: Any) -> list[str]:
        if not raw_value:
            return []
        return [story_id.strip() for story_id in str(raw_value).split(",") if story_id and story_id.strip()]

    @staticmethod
    def refresh_auto_update_jobs(stories: Iterable[Story]) -> None:
        refresh_misp_auto_update_jobs(story.id for story in stories)

    @classmethod
    def _clear_detached_story_attributes(cls, report: ReportItem, stories: Iterable[Story]) -> None:
        detached_story_ids = {story.id for story in stories if story.id}
        if not detached_story_ids:
            return

        for attribute in report.attributes or []:
            if attribute.attribute_type != AttributeType.STORY or not attribute.value:
                continue
            current_ids = cls.parse_story_ids(attribute.value)
            if not any(story_id in detached_story_ids for story_id in current_ids):
                continue
            remaining_ids = [story_id for story_id in current_ids if story_id not in detached_story_ids]
            attribute.value = ",".join(remaining_ids)

    @classmethod
    def _replace_absorbed_story_attributes(cls, report: ReportItem, absorbed_story_ids: set[str], target_story_id: str) -> None:
        """Point STORY attribute selections of absorbed stories to the surviving story, keeping order without duplicates."""
        for attribute in report.attributes or []:
            if attribute.attribute_type != AttributeType.STORY or not attribute.value:
                continue
            current_ids = cls.parse_story_ids(attribute.value)
            if not any(story_id in absorbed_story_ids for story_id in current_ids):
                continue
            replaced_ids = [target_story_id if story_id in absorbed_story_ids else story_id for story_id in current_ids]
            attribute.value = ",".join(dict.fromkeys(replaced_ids))

    @classmethod
    def sync_report_membership(
        cls,
        report: ReportItem,
        stories: Iterable[Story],
        action: ReportStoryAction,
        user: User | None = None,
        record_revision: bool = True,
    ) -> None:
        stories = list(stories)
        if not stories:
            return

        if action == "detach":
            cls._clear_detached_story_attributes(report, stories)
        for story in stories:
            if action == "attach":
                StoryService.add_report_attribute(story, report)
            else:
                StoryService.remove_report_attribute(story, report.id)

        db.session.flush()
        for story in stories:
            story.recompute_relevance()
            if record_revision:
                story.record_revision(user, note=f"report_{action}")

    @classmethod
    def keep_memberships_after_merge(
        cls,
        target_story: Story,
        source_stories: list[Story],
        absorbed_story_ids: list[str],
    ) -> list[ReportItem]:
        """Keep report links when stories are merged and return every report that contains a merged story."""
        if not source_stories:
            return []

        # Local import: core.model.report_item imports this module at module level.
        from core.model.report_item import ReportItem

        story_ids = [target_story.id, *(story.id for story in source_stories)]
        absorbed = set(absorbed_story_ids)
        # The caller has locked the stories; lock the reports before their stories and STORY fields are read.
        reports = ReportItem.lock_for_stories(story_ids)
        for report in reports:
            cls._replace_absorbed_story_attributes(report, absorbed, target_story.id)
            remaining = [story for story in report.stories if story.id not in absorbed]
            if len(remaining) != len(report.stories) and target_story not in remaining:
                report.stories = [*remaining, target_story]
                cls.sync_report_membership(report, [target_story], "attach", record_revision=False)
            else:
                report.stories = remaining
        return reports

    @classmethod
    def detach_stories(cls, story_ids: Iterable[str]) -> list[ReportItem]:
        """Lock every report that contains one of the stories and detach them, clearing their IDs from STORY fields.

        The caller has locked the stories (stories before reports, #1258) and records the returned reports' revisions.
        """
        from core.model.report_item import ReportItem

        detached_ids = set(story_ids)
        reports = ReportItem.lock_for_stories(list(detached_ids))
        for report in reports:
            detached = [story for story in report.stories if story.id in detached_ids]
            report.stories = [story for story in report.stories if story.id not in detached_ids]
            cls._clear_detached_story_attributes(report, detached)
        db.session.flush()
        return reports

    @classmethod
    def delete_empty_stories(cls, story_ids: Iterable[str]) -> tuple[list[str], list[ReportItem]]:
        """Delete the given locked stories that have no news items left, detaching them from their reports first.

        Every persisted story has at least one news item (#1258). Returns the deleted story IDs and the reports they
        were detached from; the caller records those reports' revisions.
        """
        from core.model.news_item import NewsItem
        from core.model.story import Story

        candidate_ids = list(story_ids)
        if not candidate_ids:
            return [], []
        empty = db.select(Story.id).where(Story.id.in_(candidate_ids), ~db.exists().where(NewsItem.story_id == Story.id))
        if not (empty_ids := list(db.session.execute(empty).scalars())):
            return [], []
        reports = cls.detach_stories(empty_ids)
        db.session.execute(db.delete(Story).where(Story.id.in_(empty_ids)))
        return empty_ids, reports

    @classmethod
    def clear_product_renders(cls, reports: Iterable[ReportItem]) -> None:
        """Discard renders that could expose content from an earlier version of these Reports."""
        from core.model.product import Product, ProductReportItem

        if report_ids := [report.id for report in reports]:
            product_ids = db.select(ProductReportItem.product_id).where(ProductReportItem.report_item_id.in_(report_ids))
            db.session.execute(db.update(Product).where(Product.id.in_(product_ids)).values(render_result=None, last_rendered=None))

    @classmethod
    def record_report_revisions(cls, reports: Iterable[ReportItem], user: User | None, note: str) -> None:
        """Record a revision for each report after Assess moved News Items between their Stories.

        Call after story status is recomputed so snapshots are current. News Items may have left the Reports, so their
        Products' renders are cleared.
        """
        reports = list(reports)
        cls.clear_product_renders(reports)
        for report in reports:
            report.record_revision(user, note=note)
