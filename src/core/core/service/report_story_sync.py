from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Literal

from core.managers.db_manager import db
from core.model.attribute import AttributeType
from core.model.story import ReportItemStory
from core.service.misp_auto_update import refresh_misp_auto_update_jobs
from core.service.story import StoryService


if TYPE_CHECKING:
    from core.model.report_item import ReportItem
    from core.model.story import Story
    from core.model.user import User


ReportStoryAction = Literal["attach", "detach", "retag"]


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
    def update_affected_stories(cls, stories: Iterable[Story], flush: bool = True) -> list[Story]:
        stories = list(stories)
        if not stories:
            return []

        if flush:
            db.session.flush()

        for story in stories:
            story.recompute_relevance()

        return stories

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
    def sync_report_membership(cls, report: ReportItem, stories: Iterable[Story], action: ReportStoryAction) -> list[Story]:
        stories = list(stories)
        if not stories:
            return []

        if action == "attach":
            for story in stories:
                StoryService.add_report_attribute(story, report)
            cls.update_affected_stories(stories)
            return stories

        if action == "detach":
            cls._clear_detached_story_attributes(report, stories)
            cls.clear_product_renders([report])
            for story in stories:
                StoryService.remove_report_attribute(story, report.id)
            cls.update_affected_stories(stories)
            return stories

        if action == "retag":
            for story in stories:
                StoryService.remove_report_attribute(story, report.id)
                StoryService.add_report_attribute(story, report)
            return stories

        raise ValueError(f"Unsupported report story sync action: {action}")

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
        query = (
            db.select(ReportItem)
            .join(ReportItemStory, ReportItemStory.report_item_id == ReportItem.id)
            .where(ReportItemStory.story_id.in_(story_ids))
            .distinct()
        )
        absorbed = set(absorbed_story_ids)
        reports = list(db.session.execute(query).scalars())
        for report in reports:
            cls._replace_absorbed_story_attributes(report, absorbed, target_story.id)
            remaining = [story for story in report.stories if story.id not in absorbed]
            if len(remaining) != len(report.stories) and target_story not in remaining:
                report.stories = [*remaining, target_story]
                cls.sync_report_membership(report, [target_story], "attach")
            else:
                report.stories = remaining
        return reports

    @staticmethod
    def clear_product_renders(reports: Iterable[ReportItem]) -> None:
        """Clear the stored renders of Products using these Reports after content left them.

        A render keeps content that has since left the Reports, while render access is only checked against their current
        Stories, so a user who couldn't read that content could otherwise read the old render.
        """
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
