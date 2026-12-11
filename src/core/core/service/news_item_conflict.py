from collections.abc import Iterable

from models.dashboard import NewsItemConflictResolution
from pydantic import ValidationError
from sqlalchemy import select, tuple_

from core.log import logger
from core.managers.db_manager import TRANSACTION_ERRORS, db
from core.model.import_locks import reserve_article_identities, reserve_import_destination
from core.model.news_item import NewsItem
from core.model.news_item_conflict import AMBIGUOUS_ARTICLE_IDENTITY, NewsItemConflict
from core.model.pending_conflict import ConflictAccess
from core.model.story import Story
from core.model.user import User
from core.service.misp_auto_update import cancel_misp_auto_update_jobs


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
        reserve_import_destination(story_id)
        pending = db.session.get(NewsItemConflict, story_id, populate_existing=True)
        if pending:
            reserve_article_identities(pending.incoming_story.get("news_items") or [])
        destination = Story.lock_for_update([story_id]).get(story_id)
        conflict = NewsItemConflict.lock_version(story_id, version)
        if conflict is None or conflict.requires_analyst_decision:
            db.session.rollback()
            return
        if destination is None and conflict.destination_revision is not None:
            # Keep the draft under review even if a different story later uses the same ID.
            conflict.requires_analyst_decision = True
            conflict.version = conflict.uuid7_str()
        elif destination is not None and conflict.destination_revision != destination.revision:
            result, _ = Story.update_with_conflicts(destination, conflict.incoming_story, conflict.replace_membership)
            if "conflict" not in result:
                db.session.rollback()
                return
            db.session.delete(conflict)
        else:
            result, status = Story.import_story(
                conflict.incoming_story,
                replace_membership=conflict.replace_membership,
                create_only=destination is None,
            )
            if status == 200:
                db.session.delete(conflict)
            elif not (isinstance(result.get("error"), dict) and result["error"].get("conflicts_number")):
                db.session.rollback()
                return
        db.session.commit()

    @classmethod
    def ingest_incoming_ungroup_internal_clear_store(cls, data: dict, user: User) -> tuple[dict, int]:
        try:
            selection = NewsItemConflictResolution.model_validate(data)
        except ValidationError as exc:
            return NewsItemConflictResolution.validation_error_response(exc, prefix="Invalid conflict selection"), 400
        incoming_story_id = selection.incoming_story.get("id")
        if not isinstance(incoming_story_id, str) or not incoming_story_id:
            return {"error": "Missing incoming story ID"}, 400

        stale = {"error": "The conflict changed. Reload before resolving it."}
        story_ids = selection.existing_story_ids
        try:
            reserve_import_destination(incoming_story_id)
            submitted = selection.incoming_story.get("news_items")
            if isinstance(submitted, list):
                reserve_article_identities(submitted)
            locked = Story.lock_for_update(story_ids | {incoming_story_id})
            conflict = NewsItemConflict.lock_version(incoming_story_id, selection.version.partition(":")[0])
            if conflict is None or conflict.incoming_story != selection.incoming_story:
                db.session.rollback()
                return stale, 409
            matches = conflict.current_matches()
            unowned_state = matches.unowned_review_state(matches.unowned, for_update=True)
            if conflict.form_version(locked, matches, unowned_state) != selection.version:
                db.session.rollback()
                return stale, 409
            snapshot = conflict.incoming_story
            expected_owners = {entry["news_item_id"]: entry["existing_story_id"] for entry in matches.owned}
            if selection.incoming_news_item_ids != expected_owners.keys() or story_ids != set(expected_owners.values()):
                db.session.rollback()
                return stale, 409
            access = ConflictAccess(user, write=True)
            if not access.permits(snapshot) or any(not access.permits_unowned(item) for _, item in matches.unowned):
                db.session.rollback()
                return {"error": "User is not allowed to import these articles"}, 403
            if not story_ids.issubset(locked):
                db.session.rollback()
                return stale, 409
            if any(not story.allowed_to_update(user) or not access.permits_articles(story) for story in locked.values()):
                db.session.rollback()
                return {"error": "User is not allowed to update story"}, 403
            if matches.ambiguous:
                db.session.rollback()
                return {"error": AMBIGUOUS_ARTICLE_IDENTITY}, 409
            # Keep the matched rows locked through ORM deletion, including its attribute and tag cascades.
            query = select(NewsItem).where(tuple_(NewsItem.id, NewsItem.story_id).in_(list(expected_owners.items())))
            matched = db.session.scalars(query.order_by(NewsItem.id).with_for_update()).all()
            if len(matched) != len(expected_owners):
                db.session.rollback()
                return stale, 409
            NewsItem.delete_imported_items([item for item in matched if item.story_id != incoming_story_id])
            # Deleting item rows does not invalidate previously loaded memberships.
            db.session.expire_all()
            for story_id in sorted(story_ids - {incoming_story_id}):
                response, code = Story.ungroup_story(story_id, user, commit=False)
                if code != 200:
                    db.session.rollback()
                    return response, code
            db.session.flush()
            # The worker derives deletion and conflict directives itself. A resolution contains story fields only.
            payload = {key: value for key, value in snapshot.items() if key not in {"conflict", "news_items_to_delete", "revision"}}
            response, code = Story.import_story(
                payload,
                replace_membership=conflict.replace_membership,
                edit_articles=True,
                user=user,
                create_only=incoming_story_id not in locked,
                replaced_positions=frozenset(m["incoming_index"] for m in matches.owned if m["existing_story_id"] != incoming_story_id),
            )
            if code != 200:
                db.session.rollback()
                if isinstance(response.get("error"), dict) and response["error"].get("conflicts_number"):
                    return stale, 409
                return response, code
            db.session.delete(conflict)
            db.session.commit()
        except TRANSACTION_ERRORS:
            raise
        except Exception:
            db.session.rollback()
            logger.exception("Resolving news item conflict failed")
            return {"error": "Resolving news item conflict failed"}, 500

        try:
            cancel_misp_auto_update_jobs(story_id for story_id in story_ids if Story.get(story_id) is None)
        except Exception:
            db.session.rollback()
            logger.exception("Could not cancel MISP jobs for the replaced stories")
        cls.reevaluate_conflicts(story_to_skip=incoming_story_id)
        return response, code

    @classmethod
    def add_news_items_and_clear_from_store(cls, data_json: dict, user: User) -> tuple[dict, int]:
        story_id = data_json.get("incoming_story_id") or data_json.get("story_id")
        if not isinstance(story_id, str) or not isinstance(data_json.get("version"), str):
            return {"error": "Reload the conflict before resolving it."}, 409
        reserve_import_destination(story_id)
        pending = db.session.get(NewsItemConflict, story_id, populate_existing=True)
        locked = {}
        if pending:
            reserve_article_identities(pending.incoming_story.get("news_items") or [])
            matches = pending.current_matches()
            locked = Story.lock_for_update(pending.local_story_ids(matches))
            # Refresh any identities read before waiting for the owner locks.
            db.session.expire_all()
        conflict = NewsItemConflict.lock_version(story_id, data_json["version"].partition(":")[0])
        if conflict is None:
            return {"error": "The conflict changed. Reload before resolving it."}, 409
        review = next(NewsItemConflict.visible_reviews(ConflictAccess(user), [conflict]), None)
        if review is None:
            return {"error": "User is not allowed to resolve this conflict"}, 403
        _, matches, visible = review
        submitted = data_json.get("news_items")
        discard_deleted = submitted == [] and not locked and conflict.destination_deleted(visible)
        unowned_state = matches.unowned_review_state(matches.unowned, for_update=discard_deleted)
        if conflict.form_version(visible, matches, unowned_state) != data_json["version"] or visible.keys() != locked.keys():
            return {"error": "The conflict changed. Reload before resolving it."}, 409
        if not isinstance(submitted, list):
            return {"error": "Invalid selection of incoming articles"}, 400
        remaining = submitted.copy()
        selected = []
        # The form evaluates URL-only matches in snapshot order. Insert the chosen articles in that same order.
        for index in matches.unique_indices():
            item = conflict.incoming_story["news_items"][index]
            if item in remaining:
                remaining.remove(item)
                selected.append(item)
        if remaining:
            return {"error": "Invalid selection of incoming articles"}, 400
        if selected and "ASSESS_CREATE" not in user.get_permissions():
            return {"error": "User is not allowed to create articles"}, 403
        if not selected and not locked and not discard_deleted:
            return {"error": "No local story to keep"}, 409
        access = ConflictAccess(user, write=True)
        if discard_deleted:
            may_write = access.permits(conflict.incoming_story) and all(access.permits_unowned(item) for _, item in matches.unowned)
        else:
            may_write = access.permits({"news_items": selected})
        if not may_write:
            return {"error": "User is not allowed to import these articles"}, 403
        if any(not story.allowed_to_update(user) for sid, story in locked.items() if not selected or sid == story_id):
            return {"error": "User is not allowed to resolve this conflict"}, 403
        added_ids = []
        for item in selected:
            result, status = Story.add_single_news_item(item, user=user, commit=False)
            if status != 200:
                db.session.rollback()
                return {"error": result["error"]}, status
            added_ids.extend(result["news_item_ids"])
        db.session.delete(conflict)
        db.session.commit()
        cls.reevaluate_conflicts(story_to_skip=story_id)
        message = "Incoming story discarded" if discard_deleted else "News items added successfully"
        return {"message": message, "added_ids": added_ids}, 200
