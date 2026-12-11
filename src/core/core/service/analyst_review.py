from typing import Any

from models.assess import AnalystReviewActionPayload

from core.log import logger
from core.managers.db_manager import TRANSACTION_ERRORS, db
from core.model.report_item import ReportItem
from core.model.story import Story
from core.model.user import User
from core.service.report_story_sync import ReportStorySyncService


class AnalystReviewService:
    @classmethod
    def triage(cls, payload: AnalystReviewActionPayload, user: User) -> tuple[dict[str, Any], int]:
        report = None
        story_attached = False
        try:
            # Lock the story so a concurrent deletion cannot drop the new report link (#1258),
            # then check visibility in a separate statement that sees changes made during the lock wait.
            # A story created after the lock was never locked and counts as missing.
            if payload.story_id not in Story.lock_many([payload.story_id]):
                db.session.rollback()
                return {"error": "Story not found"}, 404
            story = db.session.scalar(Story.visible_query(user).where(Story.id == payload.story_id))
            if not story:
                db.session.rollback()
                return {"error": "Story not found"}, 404
            if not story.allowed_to_update(user):
                db.session.rollback()
                return {"error": "User is not allowed to update story"}, 403
            if payload.action == "add":
                # The story is locked above; lock and reload the report so its title and membership are current.
                report, error, status = ReportItem.get_for_write(payload.report_id or "", user, lock=True)
                if error or not report:
                    db.session.rollback()
                    return error, status
            if report and story not in report.stories:
                report.stories.append(story)
                ReportStorySyncService.sync_report_membership(report, [story], "attach", record_revision=False)
                story_attached = True

            story.read = True
            story.important = False
            story.last_change = Story.last_change_for_user(user) or story.last_change
            story.update_timestamps()
            story.recompute_relevance()
            story.record_revision(user, note=f"analyst_review_{payload.action}")
            if report and story_attached:
                ReportStorySyncService.clear_product_renders([report])
                report.record_revision(user, note="analyst_review_add")
            db.session.commit()
        except TRANSACTION_ERRORS:
            raise
        except Exception:
            db.session.rollback()
            logger.exception("Failed to apply analyst review action for story %s", payload.story_id)
            return {"error": "Failed to apply analyst review action"}, 500

        try:
            ReportStorySyncService.refresh_auto_update_jobs([story])
        except Exception:
            logger.exception("Failed to refresh MISP auto-update after analyst review for story %s", payload.story_id)

        return {
            "message": "Story added to report" if payload.action == "add" else "Story dismissed",
            "story_id": story.id,
            "report_id": report.id if report else None,
        }, 200
