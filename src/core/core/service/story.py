import json
import os
from collections.abc import Iterable, Iterator, Sequence
from contextlib import ExitStack
from datetime import timedelta
from hashlib import sha256
from itertools import batched, groupby
from operator import itemgetter
from tempfile import TemporaryFile
from threading import BoundedSemaphore
from typing import TYPE_CHECKING, Any, BinaryIO

from flask import Response, abort, jsonify
from flask.typing import ResponseReturnValue
from flask_jwt_extended import current_user
from models.admin import ExportStoriesQuery, story_membership
from models.assess import Story as StoryPayload
from sqlalchemy import bindparam, func, select, text
from sqlalchemy.orm import joinedload, load_only, selectinload
from sqlalchemy.sql import Select
from werkzeug.exceptions import BadRequest, NotFound

from core.log import logger
from core.managers.db_manager import TRANSACTION_ERRORS, db
from core.model.news_item import NewsItem
from core.model.news_item_attribute import NewsItemAttribute
from core.model.revision import StoryRevision
from core.model.story import Story
from core.model.user import User
from core.service.cache_invalidation import invalidate_frontend_cache_on_success
from core.service.misp_auto_update import cancel_misp_auto_update_jobs, refresh_misp_auto_update_jobs


if TYPE_CHECKING:
    from core.model.report_item import ReportItem


EXPORT_PAGE_SIZE = 100
_export_slot = BoundedSemaphore(1)


def check_temp_space(file: BinaryIO, required: int = 0) -> None:
    space = os.fstatvfs(file.fileno())
    if space.f_bavail * space.f_frsize < required + 256 * 1024 * 1024:
        raise OSError("Insufficient temporary storage")


class StoryService:
    @staticmethod
    def order_news_items(
        story_id: str, news_item_ids: list[str], expected_news_item_ids: list[str], user: User, revision: int
    ) -> tuple[dict, int]:
        story = Story.get(story_id)
        if story is None:
            return {"error": "Story not found"}, 404
        if not story.allowed_to_update(user):
            return {"error": "User is not allowed to update story"}, 403
        current_ids = [item.id for item in story.ordered_news_items]
        if expected_news_item_ids != current_ids or revision != story.revision:
            db.session.rollback()
            return {"error": "News items changed. Reload the list before saving its order."}, 409
        if len(news_item_ids) != len(current_ids) or set(news_item_ids) != set(current_ids):
            return {"error": "Include every news item exactly once"}, 400
        if news_item_ids != current_ids:
            story.news_item_order = news_item_ids
            story.record_revision(user, note="order_news_items")
        saved_revision = story.revision
        db.session.commit()
        return {"message": "News item order saved", "revision": saved_revision}, 200

    @staticmethod
    def _refresh_auto_update_jobs_on_success(result: tuple[dict, int], story_ids: Sequence[str]) -> tuple[dict, int]:
        if result[1] == 200:
            refresh_misp_auto_update_jobs(story_ids)
        return result

    @classmethod
    def update(
        cls,
        story_id: str,
        data: dict[str, Any],
        user: User | None = None,
        actor: str | None = None,
    ) -> tuple[dict, int]:
        return cls._refresh_auto_update_jobs_on_success(Story.update(story_id, data, user=user, actor=actor), [story_id])

    @staticmethod
    def update_many(story_ids: list[str], data: dict[str, Any], user: User) -> tuple[dict, int]:
        story_ids = list(dict.fromkeys(story_ids))
        try:
            stories = Story.get_bulk(story_ids)
            by_id = {story.id: story for story in stories}
            successes = []
            for story_id in story_ids:
                if story_id not in by_id:
                    db.session.rollback()
                    return {"error": "Story not found"}, 404
                response, status = Story.apply_update(by_id[story_id], data, user=user)
                if status != 200:
                    db.session.rollback()
                    return response, status
                successes.append({"story_id": story_id, "response": response})
            db.session.commit()
        except TRANSACTION_ERRORS:
            raise
        except Exception:
            db.session.rollback()
            logger.exception("Failed to update selected stories")
            return {"error": "Unable to update selected stories. No changes were saved."}, 500
        message = f"Bulk action completed. {len(successes)} stories updated."
        try:
            refresh_misp_auto_update_jobs(story_ids)
        except Exception:
            logger.exception("Stories were committed but automatic synchronization could not be scheduled")
            message += " Automatic synchronization could not be scheduled."
        return {
            "message": message,
            "updated": len(successes),
            "success": successes,
            "errors": [],
        }, 200

    @classmethod
    def delete(cls, story_id: str, user: User) -> tuple[dict, int]:
        result = Story.delete_by_id(story_id, user)
        if result[1] == 200:
            cancel_misp_auto_update_jobs([story_id])
        return result

    @classmethod
    def delete_all(cls) -> tuple[dict, int]:
        story_ids = db.session.execute(db.select(Story.id)).scalars().all()
        result = Story.delete_all()
        if result[1] == 200:
            cancel_misp_auto_update_jobs(story_ids)
        return result

    @classmethod
    def group_stories(
        cls,
        story_ids: list[str],
        user: User | None = None,
        actor: str | None = None,
        expected_revisions: dict[str, tuple[int, str]] | None = None,
    ) -> tuple[dict, int]:
        return cls._refresh_auto_update_jobs_on_success(
            Story.group_stories(story_ids, user=user, actor=actor, expected_revisions=expected_revisions), story_ids
        )

    @classmethod
    def group_multiple_stories(
        cls,
        story_mappings: list[list[str]],
        user: User | None = None,
        actor: str | None = None,
    ) -> tuple[dict, int]:
        story_ids = [story_id for mapping in story_mappings for story_id in mapping]
        return cls._refresh_auto_update_jobs_on_success(
            Story.group_multiple_stories(story_mappings, user=user, actor=actor),
            story_ids,
        )

    @classmethod
    def ungroup_stories(cls, revisions: dict[str, int], user: User) -> tuple[dict, int]:
        story_ids = list(revisions)
        return cls._refresh_auto_update_jobs_on_success(Story.ungroup_multiple_stories(story_ids, user, revisions), story_ids)

    @classmethod
    def ungroup_news_items(
        cls,
        selection: list[str] | dict[str, str],
        user: User | None = None,
        actor: str | None = None,
        confirm: bool = False,
        revisions: dict[str, int] | None = None,
    ) -> tuple[dict, int]:
        story_ids = list(revisions or {})
        result = Story.ungroup_news_items_from_story(selection, user=user, actor=actor, confirm=confirm, expected_revisions=revisions)
        if result[1] == 200 and result[0].get("new_stories_ids"):
            refresh_misp_auto_update_jobs(story_ids)
        return result

    @staticmethod
    def _export_query(filters: ExportStoriesQuery) -> Select[Story]:
        query = select(Story).order_by(Story.id)
        if filters.timefrom is not None:
            query = query.where(Story.created >= filters.timefrom)
        if filters.timeto is not None:
            query = query.where(Story.created <= filters.timeto)
        return query

    @classmethod
    def export_membership(cls, filters: ExportStoriesQuery, through: str) -> str:
        """Check all exported groups in one read, without reloading any content."""
        query = cls._export_query(filters).join(Story.news_items).where(Story.id <= through).with_only_columns(Story.id, NewsItem.id)
        rows = db.session.execute(query.execution_options(yield_per=1000))
        digest = sha256()
        for story_id, items in groupby(rows, itemgetter(0)):
            digest.update(story_membership(story_id, (item_id for _, item_id in items)))
        return digest.hexdigest()

    @classmethod
    def export_page(cls, filters: ExportStoriesQuery, after: str | None, limit: int) -> list[dict]:
        # Limit the parent query so a page boundary cannot split a story's news items.
        query = cls._export_query(filters).where(Story.news_items.any()).limit(limit)
        if after:
            query = query.where(Story.id > after)
        if filters.metadata:
            return [story.to_export_dict() for story in cls._load_export_stories(query)]
        query = query.options(
            load_only(Story.id, Story.created, Story.news_item_order),
            joinedload(Story.news_items).load_only(NewsItem.id, NewsItem.title, NewsItem.content),
        )
        return [
            {
                "id": story.id,
                "created": Story.serialize_datetime(story.created),
                "news_items": [{"id": item.id, "title": item.title, "content": item.content} for item in story.ordered_news_items],
            }
            for story in db.session.scalars(query).unique()
        ]

    @staticmethod
    def _load_export_stories(query: Select) -> list[Story]:
        items = joinedload(Story.news_items)
        query = query.options(
            selectinload(Story.attributes), selectinload(Story.misp_auto_update), items.joinedload(NewsItem.osint_source)
        ).options(items.selectinload(NewsItem.attributes), items.selectinload(NewsItem.tags), items.selectinload(NewsItem.attachments))
        return list(db.session.scalars(query).unique().all())

    @classmethod
    def _export_records(cls, source: ExportStoriesQuery | list[str], user: User, revisions: dict[str, int]) -> Iterator[dict]:
        if isinstance(source, ExportStoriesQuery):
            after = None
            while page := cls.export_page(source, after, EXPORT_PAGE_SIZE):
                yield from page
                if len(page) < EXPORT_PAGE_SIZE:
                    break
                after = page[-1]["id"]
            return

        for ids in batched(source, EXPORT_PAGE_SIZE):
            query = Story.visible_query(user).where(Story.id.in_(ids)).execution_options(populate_existing=True)
            stories = {story.id: story for story in cls._load_export_stories(query)}
            if len(stories) != len(ids):
                raise NotFound
            for story_id in ids:
                story = stories[story_id]
                revisions[story_id] = story.revision
                yield StoryPayload.model_validate(story.to_export_dict()).to_core_dict()

    @classmethod
    def export_file(cls, source: ExportStoriesQuery | list[str], filename: str) -> ResponseReturnValue:
        if isinstance(source, list):
            source = list(dict.fromkeys(source))
            if not source or not all(source):
                return {"error": "Select at least one story to export"}, 400
            start, end = f'{{"total_count":{len(source)},"items":['.encode(), b"]}"
            permission = "ASSESS_ACCESS"
        else:
            start, end = b"[", b"]"
            permission = "ADMIN_OPERATIONS"
        if not _export_slot.acquire(blocking=False):
            return {"error": "Another export is in progress. Try again shortly."}, 429, {"Retry-After": "30"}

        with ExitStack() as cleanup:
            cleanup.callback(_export_slot.release)
            try:
                file = cleanup.enter_context(TemporaryFile())
                check_temp_space(file)
                owner_id = current_user.id
                # End the auth read before taking one snapshot across all pages and relationship loads.
                if db.engine.dialect.name == "postgresql":
                    db.session.rollback()
                    db.session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
                elif not getattr(db.session.connection().connection.driver_connection, "in_transaction", False):
                    db.session.execute(text("BEGIN"))

                revisions: dict[str, int] = {}
                file.write(start)
                for index, record in enumerate(cls._export_records(source, current_user, revisions)):
                    if index:
                        file.write(b",")
                    data = json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
                    check_temp_space(file, len(data))
                    file.write(data)
                file.write(end)
                file.flush()
                db.session.commit()

                # The snapshot cannot see access revoked while the export was being built.
                user = User.get(owner_id)
                if user is None or permission not in user.get_permissions():
                    return {"error": "Access denied"}, 403
                if revisions:
                    visible = Story.visible_query(user).where(Story.id.in_(revisions)).with_only_columns(Story.id, Story.revision)
                    if dict(db.session.execute(visible).all()) != revisions:
                        raise NotFound

                size = file.tell()
                file.seek(0)
            except NotFound:
                return {"error": "One or more selected stories are unavailable"}, 404
            except OSError:
                return {"error": "Temporary storage unavailable. Try a smaller export."}, 507
            except Exception:
                logger.error("Failed to generate story export")
                return {"error": "Failed to export stories"}, 500

            def stream() -> Iterator[bytes]:
                try:
                    while chunk := file.read(64 * 1024):
                        yield chunk
                except OSError:
                    logger.error("Could not finish reading story export")
                finally:
                    resources.close()

            response = Response(stream(), mimetype="application/json")
            response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["X-Accel-Buffering"] = "no"
            response.content_length = size
            # HEAD and early disconnects can close a response without ever iterating it.
            resources = cleanup.pop_all()
            response.call_on_close(resources.close)
            return response

    @classmethod
    def get_story_clusters(cls, days: int = 7, limit: int = 10):
        start_date = Story.utcnow() - timedelta(days=days)
        if clusters := Story.get_filtered(
            db.select(Story)
            .join(NewsItem)
            .filter(NewsItem.published >= start_date)
            .group_by(Story.title, Story.id)
            .order_by(func.count().desc())
            .having(func.count() > 1)
            .limit(limit)
        ):
            return [
                {
                    "name": cluster.title,
                    "size": len(cluster.news_items),
                    "published": [ni.published.isoformat() for ni in cluster.news_items],
                }
                for cluster in clusters
            ]
        return []

    @staticmethod
    def _prepare_rebuild_search_vector_args(story_ids: Sequence[str] | None) -> tuple[bool, list[str]]:
        if db.engine.dialect.name != "postgresql":
            return False, []

        normalized_story_ids = [story_id for story_id in (story_ids or []) if story_id]
        if story_ids is not None and not normalized_story_ids:
            return False, []

        return True, normalized_story_ids

    @staticmethod
    def _build_rebuild_search_vector_statement(force: bool, story_ids: list[str]) -> tuple[Any, dict[str, Any]]:
        conditions: list[str] = []
        parameters: dict[str, Any] = {}

        if not force:
            conditions.append("s.search_vector = ''::tsvector")
        if story_ids:
            conditions.append("s.id IN :story_ids")
            parameters["story_ids"] = story_ids

        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""

        query = f"""
            UPDATE story AS s
            SET search_vector = fts_build_story_search_vector(s.id)
            {where_sql}
            RETURNING s.id
        """

        statement = db.text(query)
        if story_ids:
            statement = statement.bindparams(bindparam("story_ids", expanding=True))

        return statement, parameters

    @staticmethod
    def rebuild_search_vectors(force: bool = False, story_ids: Sequence[str] | None = None, commit: bool = True) -> int:
        can_update, normalized_story_ids = StoryService._prepare_rebuild_search_vector_args(story_ids)
        if not can_update:
            return 0

        statement, parameters = StoryService._build_rebuild_search_vector_statement(force, normalized_story_ids)

        db.session.flush()
        result = db.session.execute(statement, parameters)
        updated_ids = result.scalars().all()
        if commit:
            db.session.commit()

        return len(updated_ids)

    @staticmethod
    def delete_stories_with_no_items() -> int:
        # Local import: core.service.report_story_sync imports this module at module level.
        from core.service.report_story_sync import ReportStorySyncService

        stories = db.session.scalars(db.select(Story).where(~db.exists().where(NewsItem.story_id == Story.id))).all()
        ReportStorySyncService.advance_story_revisions(stories)
        deleted_ids = [story.id for story in stories if story.remove_empty_story()]
        db.session.commit()
        cancel_misp_auto_update_jobs(deleted_ids)

        return len(deleted_ids)

    @staticmethod
    def add_report_attribute(story: Story, report: "ReportItem") -> None:
        story.upsert_attribute(NewsItemAttribute(key=f"report_{report.id}", value=report.title))

    @staticmethod
    def remove_report_attribute(story: Story, report_id: str) -> None:
        story.remove_attributes([f"report_{report_id}"])

    @staticmethod
    def update_attributes(story: Story, attributes: Any, actor: str | None = None) -> None:
        story.patch_attributes(attributes)
        story.updated = story.utcnow()
        story.update_status(change=actor)
        story.record_revision(note="update_story_attributes")
        db.session.commit()
        refresh_misp_auto_update_jobs([story.id])

    @staticmethod
    def import_records(records: Iterable[dict], user: User) -> Iterator[Story | NewsItem]:
        """Stage a homogeneous stream. The caller commits only after exhausting the input."""
        importing_stories = None
        for data in records:
            if not isinstance(data, dict):
                abort(400, description="Invalid JSON data for import.")
            is_story = "news_items" in data
            if not is_story and not {"source", "title", "content"}.intersection(data):
                abort(400, description="Invalid JSON data for import.")
            if importing_stories is not None and importing_stories != is_story:
                abort(400, description="Cannot mix story and news item imports.")
            importing_stories = is_story
            if is_story:
                story = Story.from_dict(
                    {
                        "title": next((item.get("title") for item in data["news_items"] if item.get("title")), ""),
                        **data,
                        "news_items": [{"osint_source_id": "manual", **item} for item in data["news_items"]],
                    }
                )
                record = story
            else:
                record = NewsItem.from_dict({"osint_source_id": "manual", **data, "story_id": None})
                story = Story(title=record.title, news_items=[record])
            db.session.add(story)
            story.record_revision(user, note="created")
            yield record
        if importing_stories is None:
            abort(400, description="Invalid JSON data for import.")

    @staticmethod
    def import_stories(json_data: dict[str, Any] | list[dict[str, Any]], user: User) -> Response:
        if isinstance(json_data, dict) and "items" in json_data:
            json_data = json_data["items"]
            if not isinstance(json_data, list):
                abort(400, description="Invalid JSON data for import.")
        records = json_data if isinstance(json_data, list) else [json_data]
        try:
            imported = list(StoryService.import_records(records, user))
            db.session.commit()
        except BadRequest:
            db.session.rollback()
            raise
        except Exception:
            db.session.rollback()
            logger.exception("Failed to import stories")
            abort(400, description="Failed to import stories")
        invalidate_frontend_cache_on_success(200, full=True)
        key = "imported_stories" if isinstance(imported[0], Story) else "imported_news_items"
        return jsonify({key: [item.to_dict() for item in imported]})

    @staticmethod
    def _serialize_revision(revision: StoryRevision, include_data: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": revision.id,
            "revision": revision.revision,
            "created_at": revision.created_at.isoformat() if revision.created_at else None,
            "created_by": revision.created_by.username if revision.created_by else None,
            "created_by_id": revision.created_by_id,
            "note": revision.note,
        }
        if include_data:
            payload["data"] = revision.data
        return payload

    @classmethod
    def get_story_revisions(cls, story_id: str) -> tuple[dict[str, Any], int]:
        access_response, access_status = Story.get_for_api(story_id, current_user)
        if access_status != 200:
            return access_response, access_status

        revisions = (
            db.session.execute(db.select(StoryRevision).filter(StoryRevision.story_id == story_id).order_by(StoryRevision.revision.desc()))
            .scalars()
            .all()
        )

        return {"total_count": len(revisions), "items": [cls._serialize_revision(revision) for revision in revisions]}, 200

    @classmethod
    def get_story_revision_data(cls, story_id: str, revision_number: int) -> tuple[dict[str, Any], int]:
        access_response, access_status = Story.get_for_api(story_id, current_user)
        if access_status != 200:
            return access_response, access_status

        revision = db.session.execute(
            db.select(StoryRevision).filter(StoryRevision.story_id == story_id).filter(StoryRevision.revision == revision_number)
        ).scalar_one_or_none()
        if revision is None:
            return {"error": "Revision not found"}, 404

        # A removed item can have a higher TLP than the surviving story.
        allowed = current_user.get_highest_tlp().get_accessible_levels()
        snapshot = revision.data
        if snapshot.get("tlp_level") not in allowed or any(item.get("tlp_level") not in allowed for item in snapshot["news_items"]):
            return {"error": "Revision not found"}, 404
        return cls._serialize_revision(revision, include_data=True), 200
