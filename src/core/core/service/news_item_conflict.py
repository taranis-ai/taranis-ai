from collections.abc import Iterable

from models.dashboard import NewsItemConflictResolution
from pydantic import ValidationError
from sqlalchemy import select

from core.log import logger
from core.managers.db_manager import db
from core.model.news_item import NewsItem
from core.model.news_item_conflict import AMBIGUOUS_ARTICLE_IDENTITY, LiveArticleMatches, NewsItemConflict
from core.model.pending_conflict import ConflictAccess
from core.model.revision import StoryRevision
from core.model.story import Story
from core.model.user import User
from core.service.misp_auto_update import cancel_misp_auto_update_jobs
from core.service.story_operations import StoryOperationsService


class NewsItemConflictService:
    @staticmethod
    def reevaluate_conflicts(story_ids: Iterable[str] | None = None, story_to_skip: str = "") -> None:
        # The analyst's decision is already committed. Each retry has its own transaction.
        query = select(NewsItemConflict.id, NewsItemConflict.version).where(
            NewsItemConflict.id != story_to_skip, NewsItemConflict.requires_analyst_decision.is_(False)
        )
        if story_ids is not None:
            query = query.where(NewsItemConflict.id.in_(list(story_ids)))
        try:
            pending = db.session.execute(query.order_by(NewsItemConflict.created, NewsItemConflict.id)).all()
        except Exception:
            db.session.rollback()
            logger.exception("Could not load pending article conflicts for reevaluation")
            return
        for story_id, version in pending:
            try:
                NewsItemConflictService._retry_conflict(story_id, version)
            except Exception:
                db.session.rollback()
                logger.exception(f"Could not reevaluate article conflict for story {story_id}")

    @staticmethod
    def _retry_conflict(story_id: str, version: str) -> None:
        conflict = NewsItemConflict.reviewed(story_id, version)
        destination = Story.get(story_id)
        if conflict is None or conflict.requires_analyst_decision:
            db.session.rollback()
            return
        if conflict.hold_for_analyst(destination):
            db.session.commit()
            return
        result, status = Story.import_story(
            conflict.incoming_story,
            replace_membership=conflict.replace_membership,
            create_only=destination is None,
        )
        if status == 200 or "conflict" in result:
            db.session.delete(conflict)
        elif not (isinstance(result.get("error"), dict) and result["error"].get("conflicts_number")):
            db.session.rollback()
            return
        db.session.commit()

    @classmethod
    def resolve(cls, data: dict, user: User) -> tuple[dict, int]:
        try:
            decision = NewsItemConflictResolution.model_validate(data)
        except ValidationError as exc:
            return NewsItemConflictResolution.validation_error_response(exc, prefix="Invalid conflict selection"), 400

        story_id = decision.incoming_story_id
        stale = {"error": "The conflict changed. Reload before resolving it."}
        conflict = NewsItemConflict.reviewed(story_id, decision.version.partition(":")[0])
        if conflict is None:
            return stale, 409
        review = next(NewsItemConflict.visible_reviews(ConflictAccess(user), [conflict]), None)
        if review is None:
            return {"error": "User is not allowed to resolve this conflict"}, 403
        _, matches, stories = review
        if conflict.form_version(StoryRevision.review_versions(stories.values()), matches) != decision.version:
            return stale, 409

        replace = decision.action == "take_incoming"
        indices = decision.news_item_indices
        if indices and (replace or not indices.issubset(matches.unique_indices())):
            return {"error": "Invalid selection of incoming articles"}, 400
        if any(not story.allowed_to_update(user) for sid, story in stories.items() if not indices or sid == story_id):
            return {"error": "User is not allowed to update story"}, 403

        selected = [conflict.incoming_story["news_items"][index] for index in sorted(indices)]
        discard = not replace and not selected and not stories
        if discard and not conflict.destination_deleted(stories):
            return {"error": "No local story to keep"}, 409
        access = ConflictAccess(user, write=True)
        if replace or discard:
            if not access.permits(conflict.incoming_story) or any(not access.permits_unowned(item) for _, item in matches.unowned):
                return {"error": "User is not allowed to import these articles"}, 403
        elif selected and ("ASSESS_CREATE" not in user.get_permissions() or not access.permits({"news_items": selected})):
            return {"error": "User is not allowed to create articles"}, 403

        if replace:
            response, code = cls._take_incoming(conflict, matches, stories, user)
            if code != 200:
                db.session.rollback()
                if isinstance(response.get("error"), dict) and response["error"].get("conflicts_number"):
                    return stale, 409
                return response, code
        else:
            added_ids = []
            for item in selected:
                result, status = Story.add_single_news_item(item, user=user, commit=False)
                if status != 200:
                    db.session.rollback()
                    return {"error": result["error"]}, status
                added_ids.extend(result["news_item_ids"])
            response = {"message": "Incoming story discarded" if discard else "News items added successfully", "added_ids": added_ids}

        db.session.delete(conflict)
        db.session.commit()
        if replace:
            try:
                cancel_misp_auto_update_jobs(sid for sid in stories if sid != story_id and Story.get(sid) is None)
            except Exception:
                db.session.rollback()
                logger.exception("Could not cancel MISP jobs for the replaced stories")
        cls.reevaluate_conflicts(story_to_skip=story_id)
        return response, 200

    @staticmethod
    def _take_incoming(conflict: NewsItemConflict, matches: LiveArticleMatches, stories: dict[str, Story], user: User) -> tuple[dict, int]:
        if matches.ambiguous:
            return {"error": AMBIGUOUS_ARTICLE_IDENTITY}, 409
        replaced = [m for m in matches.owned if m["existing_story_id"] != conflict.id]
        owners = {m["news_item_id"]: m["existing_story_id"] for m in replaced}
        if owners:
            NewsItem.delete_imported_items(StoryOperationsService.selected_news_items(owners))
            for story_id in sorted(set(owners.values())):
                db.session.expire(stories[story_id], ["news_items"])
                response, code = Story.ungroup_story(story_id, user, commit=False)
                if code != 200:
                    return response, code
            db.session.flush()

        # An import cannot issue user-specific actions on behalf of the reviewer.
        payload = {
            key: value
            for key, value in conflict.incoming_story.items()
            if key not in {"conflict", "news_items_to_delete", "revision", "vote", "misp_auto_update"}
        }
        return Story.import_story(
            payload,
            replace_membership=conflict.replace_membership,
            edit_articles=True,
            user=user,
            create_only=conflict.id not in stories,
            replaced_positions=frozenset(m["incoming_index"] for m in replaced),
        )
