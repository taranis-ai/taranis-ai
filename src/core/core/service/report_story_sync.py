from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Literal

from core.managers.db_manager import db
from core.model.attribute import AttributeType
from core.model.revision import advance_revision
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

    @staticmethod
    def advance_story_revisions(stories: Iterable[Story]) -> dict[str, int]:
        # Source deletion updates stories in ID order before detaching emptied stories from their reports.
        # Match that order before changing the collection, since a flush writes its links.
        return {story.id: advance_revision(story) for story in sorted(set(stories), key=lambda story: story.id)}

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
        revisions: dict[str, int] | None = None,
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
                # Bulk deletion may detach the same story from several reports.
                number = revisions.pop(story.id, None) if revisions is not None else None
                story.record_revision(user, note=f"report_{action}", number=number)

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
        reports = ReportItem.get_for_stories(story_ids)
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
    def detach_from_reports(cls, stories: list[Story], note: str) -> None:
        """Detach stories that are about to be deleted from all their reports and record a report revision.

        Callers must first reserve the revisions of all stories they are going to delete, because
        `ReportItem.get_for_stories` refreshes loaded stories through `populate_existing`.
        """
        # Local import: core.model.report_item imports this module at module level.
        from core.model.report_item import ReportItem

        reports = ReportItem.get_for_stories([story.id for story in stories])
        for report in reports:
            detached = [story for story in stories if story in report.stories]
            report.stories = [story for story in report.stories if story not in detached]
            cls.sync_report_membership(report, detached, "detach", record_revision=False)
        cls.record_report_revisions(reports, None, note)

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
