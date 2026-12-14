from __future__ import annotations

from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, Literal

from sqlalchemy import func, inspect, or_
from sqlalchemy.orm import Mapped, joinedload, lazyload, relationship, selectinload
from sqlalchemy.sql import Select
from sqlalchemy.sql.expression import false

from core.log import logger
from core.managers.db_manager import db
from core.model.attribute import AttributeEnum, AttributeType
from core.model.base_model import UUID_STR_LENGTH, BaseModel
from core.model.report_item_type import AttributeGroup, AttributeGroupItem, ReportItemType
from core.model.revision import ReportRevision, advance_revision, check_edit_revision
from core.model.role_based_access import ItemType, RoleBasedAccess
from core.model.story import ReportItemStory, Story
from core.model.user import User
from core.service.report_story_sync import ReportStorySyncService
from core.service.role_based_access import RBACQuery, RoleBasedAccessService
from core.service.story import StoryService


class ReportItem(BaseModel):
    __tablename__ = "report_item"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)

    title: Mapped[str] = db.Column(db.String())

    created: Mapped[datetime] = db.Column(db.DateTime, default=BaseModel.utcnow)
    last_updated: Mapped[datetime] = db.Column(db.DateTime, default=BaseModel.utcnow)
    completed: Mapped[bool] = db.Column(db.Boolean, default=False)
    revision: Mapped[int] = db.Column(db.Integer, nullable=False, default=0)
    __mapper_args__: ClassVar[dict] = {"version_id_col": revision, "version_id_generator": False}

    user_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("user.id"), nullable=True)
    user: Mapped[User] = relationship("User")

    report_item_type_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("report_item_type.id"), nullable=True)
    report_item_type: Mapped[ReportItemType] = relationship("ReportItemType")

    stories: Mapped[list[Story]] = relationship(
        "Story", secondary="report_item_story", cascade="save-update, merge", passive_deletes=True, single_parent=False
    )

    attributes: Mapped[list[ReportItemAttribute]] = relationship(
        "ReportItemAttribute",
        back_populates="report_item",
        cascade="all, delete-orphan",
        order_by="ReportItemAttribute.index",
        lazy="selectin",
    )

    report_item_cpes: Mapped[list[ReportItemCpe]] = relationship("ReportItemCpe", cascade="all, delete-orphan", back_populates="report_item")

    def __init__(
        self,
        title,
        report_item_type_id,
        stories=None,
        attributes=None,
        completed=False,
        revision: int = 0,
        report_item_cpes=None,
        id=None,
    ):
        self.id = self.normalize_uuid_id(id)
        self.title = title
        self.report_item_type_id = report_item_type_id
        self.attributes = attributes or []
        self.completed = completed
        self.revision = revision
        self.report_item_cpes = report_item_cpes or []
        if stories is not None:
            self.stories = Story.get_bulk(stories)

    @classmethod
    def count_all(cls, is_completed: bool) -> int:
        return cls.get_filtered_count(db.select(cls).filter_by(completed=is_completed))

    @classmethod
    def get_for_api(cls, item_id: str, user: User | None = None) -> tuple[dict[str, Any], int]:
        # sourcery skip: assign-if-exp, reintroduce-else, swap-if-else-branches, use-named-expression
        item = cls.get(item_id)
        if not item:
            return {"error": f"{cls.__name__} not found"}, 404
        if user and not item.access_allowed(user, False):
            return {"error": "User is not allowed to read report"}, 403

        return item.to_detail_dict(), 200

    @classmethod
    def get_story_ids(cls, item_id: str, user: User | None = None) -> tuple[dict[str, Any], int]:
        report_item = cls.get(item_id)
        if not report_item:
            return {"error": "Report Item not found"}, 404
        if user and not report_item.access_allowed(user, False):
            return {"error": "User is not allowed to read report"}, 403
        # Story IDs are never hidden, including those of stories the user can't read.
        return {"report": {"story_ids": [story.id for story in report_item.stories]}}, 200

    @classmethod
    def get_detail_json(cls, id: str) -> dict[str, Any] | None:
        report_item = cls.get(id)
        return report_item.to_detail_dict() if report_item else None

    def to_dict(self):
        data = super().to_dict()
        data["stories"] = [story.id for story in self.stories]
        data["report_item_type"] = self.report_item_type.title if self.report_item_type else ""
        return data

    @classmethod
    def get_all_for_api(cls, filter_args: dict[str, Any] | None, with_count: bool = False, user=None) -> tuple[dict[str, Any], int]:
        filter_args = dict(filter_args or {})
        base_query = cls.get_filter_query_with_acl(filter_args, user) if user else cls.get_filter_query(filter_args)
        query = base_query if cls._should_fetch_all(filter_args) else cls._add_paging_to_query(filter_args, base_query)
        query = cls._add_sorting_to_query(filter_args, query).options(
            lazyload(cls.attributes),
            joinedload(cls.report_item_type),
            selectinload(cls.stories).load_only(Story.id),
        )
        response: dict[str, Any] = {"items": cls.to_list(cls.get_filtered(query) or [])}
        if with_count:
            response["total_count"] = cls.get_filtered_count(base_query)
        return response, 200

    @classmethod
    def _add_sorting_to_query(cls, filter_args: dict[str, Any], query: Select) -> Select:
        order = filter_args.get("sort", filter_args.get("order", cls.default_sort_column())) or ""
        descending = order.endswith("_desc")
        if order in {"stories_asc", "stories_desc"}:
            story_count = db.select(func.count()).where(ReportItemStory.report_item_id == cls.id).correlate(cls).scalar_subquery()
            query = query.order_by(None).order_by(story_count.desc() if descending else story_count.asc())
        else:
            query = super()._add_sorting_to_query(filter_args, query)
        return query.order_by(cls.id.desc() if descending else cls.id.asc())

    @classmethod
    def get_editor_for_api(cls, item_id: str, user: User) -> tuple[dict[str, Any], int]:
        from core.model.news_item import NewsItem

        query = (
            db.select(cls)
            .where(cls.id == item_id)
            .options(
                selectinload(cls.stories)
                .load_only(Story.title, Story.summary, Story.important)
                .selectinload(Story.news_items)
                .load_only(NewsItem.link),
            )
        )
        item = cls.get_first(query)
        if not item:
            return {"error": "ReportItem not found"}, 404
        if not item.access_allowed(user, False):
            return {"error": "User is not allowed to read report"}, 403
        data = item.to_detail_dict()
        data["story_context"] = {story.id: story.to_report_dict() for story in item.get_visible_stories(user)}
        return data, 200

    def get_visible_stories(self, user: User | None) -> list[Story]:
        """Linked stories the user may read in Assess (source ACL and TLP), in report order; all of them without a user."""
        stories = [story for story in self.stories if story]
        if user is None:
            return stories
        visible_stories, _ = Story.get_visible_bulk([story.id for story in stories], user)
        return visible_stories

    def get_attribute_dict(self) -> list[dict[str, Any]]:
        # Story attributes only carry IDs; the frontend adds titles for the stories the user can read.
        story_choices = [{"id": story.id} for story in self.stories if story and story.id]

        attributes = []
        for attribute in self.attributes:
            attr = attribute.to_report_dict()
            raw_render_data = attr.get("render_data")
            render_data = dict(raw_render_data) if isinstance(raw_render_data, dict) else {}
            if attribute.attribute_type == AttributeType.STORY:
                render_data["story_choices"] = story_choices
            attr["render_data"] = render_data
            attributes.append(attr)

        return attributes

    @staticmethod
    def _get_used_story_ids(attributes: list[ReportItemAttribute]) -> list[str]:
        used_story_ids: list[str] = []
        for attribute in attributes:
            if attribute.attribute_type != AttributeType.STORY:
                continue
            used_story_ids.extend(ReportStorySyncService.parse_story_ids(attribute.value))
        return list(dict.fromkeys(used_story_ids))

    def get_grouped_attributes(self, attributes: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        attribute_dicts = attributes if attributes is not None else self.get_attribute_dict()
        grouped: OrderedDict[str | None, list[dict[str, Any]]] = OrderedDict()
        for attribute in attribute_dicts:
            group_title = attribute.get("group_title")
            grouped.setdefault(group_title, []).append(attribute)
        return [{"title": title, "attributes": items} for title, items in grouped.items()]

    def get_attribute_groups(self, attributes: list[dict[str, Any]] | None = None) -> list[str]:
        grouped_attributes = self.get_grouped_attributes(attributes)
        return [(group["title"] or "") for group in grouped_attributes]

    def to_detail_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data["grouped_attributes"] = self.get_grouped_attributes()
        data["stories"] = [story.id for story in self.stories if story]
        data["used_story_ids"] = self._get_used_story_ids(self.attributes or [])
        data["revision_count"] = self.get_revision_count()
        return data

    def to_supported_products_dict(self):
        """Serialize the fields the product editor's Report Items table needs; `stories` includes unreadable story IDs."""
        return {
            "id": self.id,
            "title": self.title,
            "type": self.report_item_type.title if self.report_item_type else "",
            "report_item_type_id": self.report_item_type_id,
            "created": self.serialize_datetime(self.created),
            "stories": [story.id for story in self.stories if story],
        }

    def to_product_dict(self):
        data = super().to_dict()

        if self.attributes:
            grouped_attributes = {}
            for attribute in self.attributes:
                group_title = attribute.group_title
                attribute_title = attribute.title
                attribute_value = attribute.value

                if group_title not in grouped_attributes:
                    grouped_attributes[group_title] = {}

                grouped_attributes[group_title][attribute_title] = attribute_value

            data["attributes"] = grouped_attributes
        else:
            data["attributes"] = {}

        data["stories"] = [story.to_worker_dict() for story in self.stories if story]
        return data

    def record_revision(self, user: User | None = None, note: str | None = None, number: int | None = None) -> ReportRevision | None:
        state = inspect(self)
        if not self.id or not state or state.deleted or state.detached or self in db.session.deleted:
            return None

        revision = ReportRevision()
        revision.report_item_id = self.id
        revision.revision = number if number is not None else advance_revision(self)
        revision.created_by_id = getattr(user, "id", None)
        revision.note = note
        revision.data = self.to_detail_dict()
        db.session.add(revision)
        return revision

    @classmethod
    def get_for_stories(cls, story_ids: list[str]) -> list[ReportItem]:
        """Load the current reports and memberships affected by a Story change."""
        if not story_ids:
            return []
        report_ids = db.select(ReportItemStory.report_item_id).where(ReportItemStory.story_id.in_(story_ids))
        query = db.select(cls).where(cls.id.in_(report_ids)).options(selectinload(cls.stories)).execution_options(populate_existing=True)
        return list(db.session.execute(query).scalars())

    @classmethod
    def lock_select(cls, report_ids: list[str] | Select) -> Select:
        """Lock report rows in id order, after the story locks (#1258). PostgreSQL rejects FOR UPDATE with DISTINCT.

        FOR NO KEY UPDATE (`key_share`) lets foreign-key checks of new links to the report, such as a product's, proceed;
        callers lock the report explicitly before linking stories.
        """
        query = db.select(cls).where(cls.id.in_(report_ids)).order_by(cls.id).with_for_update(key_share=True)
        return query.execution_options(populate_existing=True)

    @classmethod
    def lock_for_stories(cls, story_ids: list[str]) -> list[ReportItem]:
        """Lock and return every report that contains any of the given stories."""
        if not story_ids:
            return []
        report_ids = db.select(ReportItemStory.report_item_id).where(ReportItemStory.story_id.in_(story_ids))
        return list(db.session.execute(cls.lock_select(report_ids)).scalars())

    def get_revision_count(self) -> int:
        """Get the number of revisions for this report"""
        return self.revision or 0

    @staticmethod
    def _clean_title(raw_title: Any) -> str | None:
        if isinstance(raw_title, str):
            title = raw_title.strip()
            if title:
                return title
        return None

    @staticmethod
    def _extract_story_ids(stories: Any) -> list[str] | None:
        if not isinstance(stories, list):
            return None

        normalized: list[str] = []
        for story in stories:
            if isinstance(story, str):
                normalized.append(story)
                continue
            if isinstance(story, dict):
                story_id = story.get("id") or story.get("story_id")
                if isinstance(story_id, str):
                    normalized.append(story_id)
                    continue
            return None
        return normalized

    @classmethod
    def _sanitize_create_payload(cls, data: Any) -> tuple[dict[str, Any] | None, tuple[dict[str, Any], int] | None]:
        if not isinstance(data, dict):
            return None, ({"error": "Invalid request payload"}, 400)

        if (title := cls._clean_title(data.get("title"))) is None:
            return None, ({"error": "Title is required"}, 400)

        report_item_type_id_raw = data.get("report_item_type_id")
        if report_item_type_id_raw is None:
            return None, ({"error": "report_item_type_id is required"}, 400)
        report_item_type_id = str(report_item_type_id_raw)
        if not ReportItemType.get(report_item_type_id):
            return None, ({"error": "Invalid report item type"}, 400)

        sanitized: dict[str, Any] = {
            "title": title,
            "report_item_type_id": report_item_type_id,
        }

        if "completed" in data:
            completed = data.get("completed")
            if not isinstance(completed, bool):
                return None, ({"error": "completed must be a boolean"}, 400)
            sanitized["completed"] = completed

        if "stories" in data:
            normalized_stories = cls._extract_story_ids(data.get("stories"))
            if normalized_stories is None:
                return None, ({"error": "stories must be a list of story ids"}, 400)
            sanitized["stories"] = normalized_stories

        if raw_id := data.get("id"):
            if isinstance(raw_id, str) and raw_id.strip():
                sanitized["id"] = raw_id.strip()
            else:
                return None, ({"error": "id must be a non-empty string"}, 400)

        return sanitized, None

    def clone_report(self, user: User | None = None) -> ReportItem:
        attributes = [a.clone_attribute() for a in self.attributes]

        report = ReportItem(
            title=f"{self.title} ({datetime.now(UTC).isoformat()})",
            report_item_type_id=self.report_item_type_id,
            attributes=attributes,
            completed=self.completed,
            stories=[],
        )
        if user:
            report.user_id = user.id
        db.session.add(report)
        return report

    @classmethod
    def clone(cls, report_id: str, user: User) -> tuple[dict[str, Any], int]:
        report = cls.get(report_id)
        if not report:
            return {"error": "Report not found"}, 404

        if not report.access_allowed(user, True):
            return {"error": "Permission Denied"}, 403

        new_report = report.clone_report(user=user)
        new_report.record_revision(user, note="cloned")
        db.session.commit()
        return {
            "message": "Report cloned",
            "report": new_report.to_detail_dict(),
            "id": new_report.id,
        }, 200

    @classmethod
    def load_multiple(cls, data: list[dict[str, Any]]) -> list[ReportItem]:
        return [cls.from_dict(report_item) for report_item in data]

    @classmethod
    def add(cls, report_item_data: dict, user: User | None = None) -> tuple[ReportItem, Literal[200]] | tuple[dict[str, Any], int]:
        sanitized_data, error = cls._sanitize_create_payload(report_item_data)
        if error:
            return error[0], error[1]
        if not sanitized_data:
            return {"error": "Invalid data"}, 400

        story_ids = sanitized_data.pop("stories", None)
        report_item = cls.from_dict(sanitized_data)

        if user:
            if not report_item.access_allowed(user, True):
                return {"error": "User is not allowed to create report"}, 403

            report_item.user_id = user.id

        if story_ids:
            initial_stories, missing_story_ids = Story.get_visible_bulk(story_ids, user, lock=True)
            if user and missing_story_ids:
                return cls._stories_not_found_error(missing_story_ids)
            report_item.stories = initial_stories
        report_item.add_attributes()

        db.session.add(report_item)
        db.session.flush()
        if stories := list(report_item.stories):
            ReportStorySyncService.sync_report_membership(report_item, stories, "attach", user=user)
        report_item.record_revision(user, note="created")
        db.session.commit()
        ReportStorySyncService.refresh_auto_update_jobs(stories)
        return report_item, 200

    def add_attributes(self):
        """Adds attributes based on the report item type to the report item."""
        report_item_type = ReportItemType.get(self.report_item_type_id)
        if not report_item_type:
            return

        next_index = 0
        sorted_groups = sorted(report_item_type.attribute_groups, key=AttributeGroup.sort)
        for attribute_group in sorted_groups:
            sorted_items = sorted(attribute_group.attribute_group_items, key=AttributeGroupItem.sort)
            for attribute_group_item in sorted_items:
                attribute_enums = AttributeEnum.get_all_for_attribute(attribute_group_item.attribute.id)
                attribute_enum_data = [attribute_enum.to_small_dict() for attribute_enum in attribute_enums] if attribute_enums else None
                render_data: dict[str, Any] = {}
                attr: dict[str, Any] = {
                    "title": attribute_group_item.title,
                    "description": attribute_group_item.description,
                    "index": next_index,
                    "required": attribute_group_item.required,
                    "attribute_type": attribute_group_item.attribute.type,
                    "group_title": attribute_group.title,
                    "value": attribute_group_item.attribute.default_value or None,
                    "render_data": render_data,
                }
                if attribute_enum_data:
                    render_data["attribute_enums"] = attribute_enum_data
                if default_value := attribute_group_item.attribute.default_value:
                    render_data["default_value"] = default_value
                if attribute_group_item.attribute.type == AttributeType.TLP:
                    attr["value"] = "clear"
                self.attributes.append(ReportItemAttribute(**attr))
                next_index += 1

    def access_allowed(self, user, require_write_access=False) -> bool:
        if not user:
            return True

        return self._allowed_with_acl(user, require_write_access) and self._allowed_with_tlp(user)

    def _allowed_with_tlp(self, user) -> bool:
        user_tlp_level = user.get_highest_tlp()
        if user_tlp_level.value == "red":
            return True

        accessible_tlps = user_tlp_level.get_accessible_levels()
        if item_tlp_attributes := [attr for attr in self.attributes if attr.attribute_type == AttributeType.TLP]:
            return all(tlp_attr.value in accessible_tlps for tlp_attr in item_tlp_attributes)

        return True

    def _allowed_with_acl(self, user, require_write_access) -> bool:
        if not RoleBasedAccess.is_enabled() or not user:
            return True

        query = RBACQuery(
            user=user,
            resource_id=str(self.report_item_type_id),
            resource_type=ItemType.REPORT_ITEM_TYPE,
            require_write_access=require_write_access,
        )

        return RoleBasedAccessService.user_has_access_to_resource(query)

    @classmethod
    def get_filter_query(cls, filter_args: dict) -> Select:
        query = db.select(cls)
        query = query.join(ReportItemType, ReportItem.report_item_type_id == ReportItemType.id)

        if search := filter_args.get("search"):
            query = query.where(or_(ReportItemType.title.ilike(f"%{search}%"), ReportItem.title.ilike(f"%{search}%")))

        if filter_range := filter_args.get("range"):
            date_limit = cls.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)

            if filter_range.upper() == "WEEK":
                date_limit -= timedelta(days=date_limit.weekday())
                query = query.filter(ReportItem.created >= date_limit)

            if filter_range.upper() == "MONTH":
                date_limit = date_limit.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                query = query.filter(ReportItem.created >= date_limit)

        if story_id := filter_args.get("story_id"):
            query = query.filter(cls.stories.any(Story.id == story_id))

        completed = filter_args.get("completed", "").lower()
        if completed == "true":
            query = query.filter(ReportItem.completed)

        if completed == "false":
            query = query.filter(ReportItem.completed == false())

        report_item_type_id_raw = filter_args.get("report_item_type_id")
        report_item_type_id = str(report_item_type_id_raw) if report_item_type_id_raw is not None else None
        if report_item_type_id:
            query = query.filter(ReportItem.report_item_type_id == report_item_type_id)

        return query

    @classmethod
    def default_sort_column(cls) -> str:
        return "created_desc"

    @classmethod
    def get_filter_query_with_acl(cls, filter_args: dict, user: User) -> Select:
        return cls.visible_query(user, cls.get_filter_query(filter_args))

    @classmethod
    def visible_query(cls, user: User, query: Select | None = None) -> Select:
        if query is None:
            query = db.select(cls).outerjoin(ReportItemType, cls.report_item_type_id == ReportItemType.id)
        rbac = RBACQuery(user=user, resource_type=ItemType.REPORT_ITEM_TYPE)
        query = RoleBasedAccessService.filter_query_with_acl(query, rbac)
        return RoleBasedAccessService.filter_report_query_with_tlp(query, user)

    @classmethod
    def get_by_cpe(cls, cpes):
        query = db.select(cls).distinct().join(ReportItemCpe, ReportItem.id == ReportItemCpe.report_item_id)
        query = query.filter(ReportItemCpe.value.in_(cpes))
        return cls.get_filtered(query)

    @classmethod
    def get_for_write(cls, report_id: str, user: User, *, lock: bool = False) -> tuple[ReportItem | None, dict, int]:
        """With `lock`, lock and reload the report (after the caller's story locks, #1258) before checking write access."""
        if lock:
            report_item = db.session.execute(cls.lock_select([report_id])).scalar_one_or_none()
        else:
            report_item = db.session.get(cls, report_id, populate_existing=True)
        if not report_item:
            return None, {"error": "Report Item not Found"}, 404

        if not report_item.access_allowed(user, True):
            return None, {"error": "User is not allowed to update report"}, 403

        return report_item, {}, 200

    @staticmethod
    def _stories_not_found_error(story_ids: list[str]) -> tuple[dict[str, Any], int]:
        # Unknown and inaccessible stories get the same answer, so this can't be used to probe for hidden stories.
        return {"error": "One or more stories were not found", "story_ids": story_ids}, 404

    @classmethod
    def add_stories(cls, report_id: str, story_ids: list[str], user: User) -> tuple[dict, int]:
        normalized_ids = cls._extract_story_ids(story_ids)
        if normalized_ids is None:
            return {"error": "stories must be a list of story ids"}, 400
        # Stories before the report; read title and membership only from the locked report.
        locked_stories = Story.lock_many(normalized_ids)
        report_item, err, status = cls.get_for_write(report_id, user, lock=True)
        if err or not report_item:
            return err, status
        existing_ids = {story.id for story in report_item.stories}
        new_ids = [story_id for story_id in normalized_ids if story_id not in existing_ids]
        stories, missing_story_ids = Story.get_visible_bulk(new_ids, user, locked_ids=locked_stories.keys())
        if missing_story_ids:
            return cls._stories_not_found_error(missing_story_ids)
        number = advance_revision(report_item)
        report_item.stories.extend(stories)
        ReportStorySyncService.sync_report_membership(report_item, stories, "attach", user=user)
        if stories:
            ReportStorySyncService.clear_product_renders([report_item])
        report_item.record_revision(user, note="add_stories", number=number)
        db.session.commit()
        ReportStorySyncService.refresh_auto_update_jobs(stories)

        logger.debug(f"Added {story_ids} stories to Report Item {report_item.id}")
        return {"message": "Successfully added stories"}, 200

    @classmethod
    def remove_stories(cls, report_id: str, story_ids: list[str], user: User) -> tuple[dict, int]:
        report_item, err, status = cls.get_for_write(report_id, user)
        if err or not report_item:
            return err, status

        selected_ids = set(story_ids)
        stories_to_remove = [story for story in report_item.stories if story.id in selected_ids]
        number = advance_revision(report_item)
        report_item.stories = [story for story in report_item.stories if story not in stories_to_remove]
        ReportStorySyncService.sync_report_membership(report_item, stories_to_remove, "detach", user=user)
        if stories_to_remove:
            ReportStorySyncService.clear_product_renders([report_item])
        report_item.record_revision(user, note="remove_stories", number=number)
        db.session.commit()
        ReportStorySyncService.refresh_auto_update_jobs(stories_to_remove)

        return {"message": "Successfully removed stories"}, 200

    @classmethod
    def set_stories(cls, report_id: str, story_ids: list, user: User) -> tuple[dict, int]:
        new_report, status = cls.update_report_item(report_id, {"story_ids": story_ids}, user)
        if status != 200:
            return new_report, status
        return {"message": "Successfully updated Report Item", "report": new_report}, status

    @classmethod
    def update_report_item(cls, report_id: str, data: dict, user: User) -> tuple[dict, int]:
        report_item, err, status = cls.get_for_write(report_id, user)
        if err or not report_item:
            return err, status

        raw_ids = data.get("story_ids", data.get("stories"))
        requested_ids = None if raw_ids is None else cls._extract_story_ids(raw_ids)
        if raw_ids is not None and requested_ids is None:
            return {"error": "stories must be a list of story ids"}, 400

        # Lock current and requested stories, then the report, so a concurrent merge or ungroup
        # cannot rewrite the report's stories or STORY fields between reading and saving them.
        # A story added before the report lock would be locked after the report; retry instead.
        for _attempt in range(2):
            locked_stories = Story.lock_many([*(story.id for story in report_item.stories), *(requested_ids or [])])
            if db.session.execute(cls.lock_select([report_item.id])).scalar_one_or_none() is None:
                db.session.rollback()
                return {"error": "Report Item not Found"}, 404
            if all(story.id in locked_stories for story in report_item.stories):
                break
            db.session.rollback()
        else:
            db.session.rollback()
            return {"error": "Report stories changed. Reload the report and try again."}, 409
        # Rejections below release the story and report locks before returning.
        # The locked report is current; its TLP may have changed since the first check.
        if not report_item.access_allowed(user, True):
            db.session.rollback()
            return {"error": "User is not allowed to update report"}, 403
        if conflict := check_edit_revision(report_item, data):
            db.session.rollback()
            return conflict

        current = {story.id: story for story in report_item.stories}
        story_ids = list(current) if requested_ids is None else requested_ids
        new_ids = [story_id for story_id in story_ids if story_id not in current]
        selected_ids = set(story_ids)
        removed = [story for story_id, story in current.items() if story_id not in selected_ids]
        title = data.get("title") or report_item.title
        renamed = title != report_item.title
        affected = list(current.values()) if renamed else removed
        added, missing = Story.get_visible_bulk(new_ids, user, locked_ids=locked_stories.keys())
        if missing:
            db.session.rollback()
            return cls._stories_not_found_error(missing)

        number = advance_revision(report_item)
        completed = data.get("completed")
        content_changed = renamed or (completed is not None and completed != report_item.completed)
        if renamed:
            report_item.title = title
        if completed is not None:
            report_item.completed = completed

        if attributes_data := data.get("attributes"):
            if report_item.update_attributes(attributes_data):
                content_changed = True
            if not report_item._allowed_with_tlp(user):
                db.session.rollback()
                return {"error": "TLP is above your clearance"}, 403

        for story in removed:
            report_item.stories.remove(story)
        if renamed:
            for story in report_item.stories:
                StoryService.add_report_attribute(story, report_item)
                story.record_revision(user, note="report_renamed")
        report_item.stories.extend(added)
        ReportStorySyncService.sync_report_membership(report_item, removed, "detach", user=user)
        ReportStorySyncService.sync_report_membership(report_item, added, "attach", user=user)
        if content_changed or removed or added:
            ReportStorySyncService.clear_product_renders([report_item])
        report_item.record_revision(user, note="update", number=number)
        db.session.commit()
        ReportStorySyncService.refresh_auto_update_jobs([*affected, *added])
        return report_item.to_detail_dict(), 200

    def update_attributes(self, attributes_data: dict, commit=False) -> bool:
        changed = False
        for attr in self.attributes:
            attr_id_str = str(attr.id)
            if attr_id_str in attributes_data and attr.value != attributes_data[attr_id_str]:
                attr.value = attributes_data[attr_id_str]
                changed = True
        if commit:
            db.session.commit()
        return changed

    @classmethod
    def delete(cls, report_id: str, user: User | None = None) -> tuple[dict[str, Any], int]:
        from core.model.product import ProductReportItem

        report = db.session.get(cls, report_id, populate_existing=True)
        if not report:
            logger.warning(f"Attempted to delete Report Item {report_id} which does not exist")
            return {"error": "Report not found"}, 404
        if user and not report.access_allowed(user, True):
            return {"error": "User is not allowed to delete report"}, 403

        if ProductReportItem.assigned(report_id):
            logger.warning(f"Attempted to delete Report Item {report_id} which is still assigned to a Product")
            return {"error": "Report is used in a product"}, 409

        affected_stories = list(report.stories)
        report.stories = []
        ReportStorySyncService.sync_report_membership(report, affected_stories, "detach", user=user)
        db.session.delete(report)
        db.session.commit()
        ReportStorySyncService.refresh_auto_update_jobs(affected_stories)
        return {"message": "Successfully deleted report"}, 200

    @classmethod
    def delete_all(cls) -> tuple[dict[str, Any], int]:
        reports = list(db.session.execute(db.select(cls)).scalars())
        ReportStorySyncService.clear_product_renders(reports)
        affected_stories = []
        for report in reports:
            report_stories = list(report.stories)
            affected_stories.extend(report_stories)
            report.stories = []
            ReportStorySyncService.sync_report_membership(report, report_stories, "detach")
            db.session.delete(report)

        db.session.commit()
        ReportStorySyncService.refresh_auto_update_jobs(affected_stories)
        logger.debug(f"All {cls.__name__} deleted")
        return {"message": f"All {cls.__name__} deleted"}, 200


class ReportItemAttribute(BaseModel):
    __tablename__ = "report_item_attribute"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    value: Mapped[str] = db.Column(db.String())

    title: Mapped[str] = db.Column(db.String())
    description: Mapped[str] = db.Column(db.String())

    index: Mapped[int] = db.Column(db.Integer)
    required: Mapped[bool] = db.Column(db.Boolean, default=False)
    attribute_type: Mapped[AttributeType] = db.Column(db.Enum(AttributeType))
    group_title: Mapped[str] = db.Column(db.String())
    render_data = db.Column(db.JSON)

    report_item_id = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("report_item.id", ondelete="CASCADE"), nullable=True)
    report_item = relationship("ReportItem")

    def __init__(
        self,
        value=None,
        title=None,
        description=None,
        index=None,
        required=None,
        attribute_type=None,
        group_title=None,
        render_data=None,
        id=None,
    ):
        self.id = self.normalize_uuid_id(id)
        self.value = value or ""
        self.title = title or ""
        self.description = description or ""
        self.index = index or 0
        self.required = required or False
        if attribute_type and attribute_type in AttributeType:
            self.attribute_type = attribute_type
        self.render_data = render_data
        self.group_title = group_title or ""

    @classmethod
    def find_attribute_by_title(cls, report_item_id, title: str) -> ReportItemAttribute | None:
        query = db.select(cls).filter_by(report_item_id=report_item_id, title=title)
        return cls.get_first(query)

    @staticmethod
    def sort(report_item_attribute):
        return report_item_attribute.last_updated

    def to_product_dict(self):
        return {
            self.title: self.value,
        }

    def to_report_dict(self):
        return {
            "id": str(self.id),
            "title": self.title,
            "description": self.description,
            "index": self.index,
            "required": self.required,
            "type": self.attribute_type.name,
            "group_title": self.group_title,
            "render_data": self.render_data,
            "value": self.value,
        }

    def clone_attribute(self):
        value = "" if self.attribute_type in [AttributeType.STORY] else self.value

        return ReportItemAttribute(
            value=value,
            title=self.title,
            description=self.description,
            index=self.index,
            required=self.required,
            attribute_type=self.attribute_type,
            group_title=self.group_title,
            render_data=self.render_data,
        )


class ReportItemCpe(BaseModel):
    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    value: Mapped[str] = db.Column(db.String())

    report_item_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("report_item.id", ondelete="CASCADE"))
    report_item: Mapped[ReportItem] = relationship("ReportItem")

    def __init__(self, value):
        self.id = self.uuid7_str()
        self.value = value
