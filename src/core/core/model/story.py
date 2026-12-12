import re
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, ClassVar

from models.assess import NewsItem as AssessNewsItem
from models.assess import Story as StoryPayload
from models.assess import assess_range_bounds
from models.classification import story_classification
from models.types import BOT_TYPES
from pydantic import ValidationError
from sqlalchemy import func, inspect, or_, select
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, aliased, relationship, selectinload
from sqlalchemy.sql import Select
from sqlalchemy.sql.expression import false, true

from core.log import logger
from core.managers.db_manager import (
    TRANSACTION_ERRORS,
    begin_sqlite_snapshot,
    db,
    handle_database_error,
    handle_import_integrity_error,
    is_unique_violation,
)
from core.model.base_model import UUID_STR_LENGTH, BaseModel
from core.model.news_item import ImportIdentityIndex, NewsItem
from core.model.news_item_attribute import NewsItemAttribute
from core.model.news_item_conflict import AMBIGUOUS_ARTICLE_IDENTITY, NewsItemConflict
from core.model.news_item_tag import NewsItemTag
from core.model.osint_source import OSINTSource, OSINTSourceGroup, OSINTSourceGroupOSINTSource
from core.model.revision import StoryRevision, advance_revision, advance_revisions, check_edit_revision
from core.model.role import TLPLevel
from core.model.role_based_access import ItemType
from core.model.story_conflict import StoryConflict
from core.model.user import User
from core.service.role_based_access import RBACQuery, RoleBasedAccessService
from core.service.story_operations import NewsItemOwnershipChanged, StoryOperationsService, StoryWriteAccessDenied


class Story(BaseModel):
    __tablename__ = "story"
    __table_args__ = (
        db.Index("ix_story_created", "created").ddl_if(dialect="postgresql"),
        db.Index("ix_story_updated", "updated").ddl_if(dialect="postgresql"),
    )

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    title: Mapped[str] = db.Column(db.String())
    description: Mapped[str] = db.Column(db.String())
    created: Mapped[datetime] = db.Column(db.DateTime)
    updated: Mapped[datetime] = db.Column(db.DateTime, default=BaseModel.utcnow)

    read: Mapped[bool] = db.Column(db.Boolean, default=False)
    important: Mapped[bool] = db.Column(db.Boolean, default=False)

    likes: Mapped[int] = db.Column(db.Integer, default=0)
    dislikes: Mapped[int] = db.Column(db.Integer, default=0)
    relevance: Mapped[int] = db.Column(db.Integer, default=0)
    relevance_override: Mapped[int] = db.Column(db.Integer, default=0)

    summary: Mapped[str] = db.Column(db.Text, default="")
    revision: Mapped[int] = db.Column(db.Integer, nullable=False, default=0)
    __mapper_args__: ClassVar[dict] = {"version_id_col": revision, "version_id_generator": False}
    news_items: Mapped[list["NewsItem"]] = relationship("NewsItem")
    news_item_order: Mapped[list[str]] = db.Column(db.JSON, nullable=False, default=list)
    last_change: Mapped[str] = db.Column(db.String())
    attributes: Mapped[list["NewsItemAttribute"]] = relationship(
        "NewsItemAttribute", secondary="story_news_item_attribute", cascade="all, delete"
    )
    search_vector = db.Column(db.Text().with_variant(TSVECTOR(), "postgresql"), server_default="")
    misp_auto_update: Mapped["StoryMispAutoUpdate | None"] = relationship(
        "StoryMispAutoUpdate", uselist=False, cascade="all, delete-orphan", back_populates="story"
    )

    def __init__(
        self,
        title: str,
        description: str = "",
        created: datetime | str | None = None,
        id: str | None = None,
        likes: int = 0,
        dislikes: int = 0,
        relevance: int = 0,
        relevance_override: int | None = None,
        read: bool = False,
        important: bool = False,
        summary: str = "",
        revision: int = 0,
        attributes: list[dict[str, Any]] | None = None,
        news_items: list[dict[str, Any]] | list[str] | list[NewsItem] | None = None,
        last_change: str | None = None,
        updated: datetime | str | None = None,
    ):
        self.id = self.normalize_uuid_id(id)
        self.likes = likes
        self.dislikes = dislikes
        self.relevance = 0
        self.title = title
        self.description = description
        self.read = read
        self.important = important
        self.summary = summary
        self.revision = revision
        self.news_items = self.load_news_items(news_items)
        self.last_change = last_change or "internal"
        self.relevance_override = relevance if relevance_override is None else relevance_override
        if attributes:
            self.attributes = NewsItemAttribute.load_multiple(attributes)
        with db.session.no_autoflush:
            self.refresh_tlp()
        self.created, self.updated = self.get_story_dates(created, updated)
        self.recompute_relevance(in_reports_count=0)

    @classmethod
    def _is_actor_change(cls, last_change: str | None) -> bool:
        return isinstance(last_change, str) and last_change.startswith(("user_", "collector_", "bot", "connector_", "system_"))

    @classmethod
    def last_change_for_user(cls, user: User | None) -> str | None:
        if not user:
            return None
        return f"user_{user.username}_{user.id}"

    @classmethod
    def user_for_actor(cls, actor: str | None) -> User | None:
        if not isinstance(actor, str) or not actor.startswith("user_"):
            return None

        _, _, user_id = actor.rpartition("_")
        if not (user := User.get(user_id)):
            return None

        return user if cls.last_change_for_user(user) == actor else None

    @classmethod
    def last_change_for_connector(cls, connector_id: str | None) -> str | None:
        return f"connector_{connector_id}" if connector_id else None

    @classmethod
    def last_change_for_worker(cls, worker_kind: str, worker_type: str | None, worker_id: str | None) -> str | None:
        if not worker_type or not worker_id:
            return None
        normalized_kind = worker_kind.strip().lower()
        normalized_type = worker_type.strip().lower()
        return f"{normalized_kind}_{normalized_type}_{worker_id}"

    @classmethod
    def last_change_for_collector(cls, collector_type: str | None, collector_id: str | None) -> str | None:
        return cls.last_change_for_worker("collector", collector_type, collector_id)

    @classmethod
    def resolve_actor(cls, user: User | None = None, actor: str | None = None) -> str | None:
        if actor and cls._is_actor_change(actor):
            return actor
        return cls.last_change_for_user(user)

    @classmethod
    def last_change_for_source(cls, source: OSINTSource | None) -> str | None:
        if not source:
            return None
        source_type = getattr(source.type, "value", source.type)
        return cls.last_change_for_collector(str(source_type) if source_type is not None else None, source.id)

    @staticmethod
    def _is_manual_source(source: OSINTSource | None) -> bool:
        if not source:
            return False
        source_type = getattr(source.type, "value", source.type)
        return "manual" in str(source_type).lower()

    @classmethod
    def _resolve_actor(
        cls,
        user: User | None = None,
        actor: str | None = None,
        source: OSINTSource | None = None,
        connector_id: str | None = None,
    ) -> str | None:
        if resolved_actor := cls.resolve_actor(user=user, actor=actor):
            return resolved_actor
        if connector_id is not None:
            return cls.last_change_for_connector(connector_id)
        if source is not None and not cls._is_manual_source(source):
            return cls.last_change_for_source(source)
        return None

    @classmethod
    def _determine_actor_for_update(
        cls,
        story: "Story",
        user: User | None = None,
        external: bool = False,
        actor: str | None = None,
    ) -> str | None:
        if user is not None:
            return cls.last_change_for_user(user)
        if external and not cls._is_actor_change(actor):
            return story.last_change if cls._is_actor_change(story.last_change) else "external"
        if not cls._is_actor_change(actor) and cls._is_actor_change(story.last_change):
            return story.last_change
        return actor

    @staticmethod
    def _first_news_item_source(news_items: list[dict[str, Any]] | list[str] | list[NewsItem] | None) -> OSINTSource | None:
        if not news_items:
            return None
        first_item = news_items[0]
        news_item_id = None
        if isinstance(first_item, dict):
            news_item_id = first_item.get("id")
            source_id = first_item.get("osint_source_id")
            if source_id and (source := OSINTSource.get(source_id)):
                return source
            if news_item_id and (news_item := NewsItem.get(news_item_id)) and news_item.osint_source:
                return news_item.osint_source
        elif isinstance(first_item, str):
            if news_item := NewsItem.get(first_item):
                return news_item.osint_source
        elif isinstance(first_item, NewsItem):
            return first_item.osint_source
        return None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Story":
        return cls(**StoryPayload.model_validate(data).to_core_dict())

    def get_story_dates(self, created: datetime | str | None, updated: datetime | str | None) -> tuple[datetime, datetime]:
        payload = StoryPayload.model_validate({"created": created, "updated": updated})
        if payload.created:
            created_date = payload.created
            return created_date, payload.updated or created_date

        published_dates = self._published_dates()
        if not published_dates:
            created_date = self.utcnow()
            return created_date, payload.updated or created_date

        created_date = min(published_dates, key=self._comparison_timestamp)
        updated_date = payload.updated or max(published_dates, key=self._comparison_timestamp)
        return created_date, updated_date

    def _published_dates(self) -> list[datetime]:
        return [news_item.published for news_item in self.news_items if news_item.published]

    def load_news_items(self, news_items: list[dict[str, Any]] | list[str] | list[NewsItem] | None) -> list["NewsItem"]:
        if not news_items:
            return []
        if isinstance(news_items[0], dict):
            return NewsItem.load_multiple([item for item in news_items if isinstance(item, dict)])
        if isinstance(news_items[0], str):
            loaded_news_items = [NewsItem.get(item_id) for item_id in news_items if isinstance(item_id, str)]
            return [news_item for news_item in loaded_news_items if news_item]
        if isinstance(news_items[0], NewsItem):
            return [item for item in news_items if isinstance(item, NewsItem)]
        return []

    @property
    def links(self) -> list[str]:
        return [item.link for item in self.ordered_news_items if item.link]

    @property
    def tags(self) -> list["NewsItemTag"]:
        tags_by_identity: dict[tuple[str, str], NewsItemTag] = {}
        for news_item in self.news_items:
            for tag in news_item.tags:
                if tag.name:
                    tags_by_identity[(tag.name, tag.tag_type or "misc")] = tag
        return [tags_by_identity[identity] for identity in sorted(tags_by_identity)]

    @staticmethod
    def refresh_tag_summaries_for_news_items(news_items: list["NewsItem"]) -> None:
        summary_keys = set()
        for news_item in news_items:
            summary_keys.update(news_item.get_tag_summary_keys())

        if not summary_keys:
            return

        from core.model.news_item_tag import NewsItemTagCluster

        db.session.flush()
        NewsItemTagCluster.refresh_for_keys(summary_keys)

    @classmethod
    def refresh_tag_summaries_for_stories(cls, stories: list["Story"] | set["Story"]) -> None:
        news_items_by_id = {}
        for story in stories:
            for news_item in story.news_items:
                news_items_by_id[news_item.id] = news_item

        cls.refresh_tag_summaries_for_news_items(list(news_items_by_id.values()))

    @property
    def relevance_source(self) -> int:
        return StoryOperationsService.calculate_source_relevance(self)

    @property
    def relevance_feedback(self) -> int:
        return StoryOperationsService.calculate_relevance_feedback(self)

    def recompute_relevance(self, in_reports_count: int | None = None) -> int:
        return StoryOperationsService.recompute_relevance(self, in_reports_count)

    @classmethod
    def get_for_api(cls, item_id: str, user: User | None = None) -> tuple[dict[str, Any], int]:
        logger.debug(f"Getting {cls.__name__} {item_id}")
        query = db.select(cls).filter(cls.id == item_id)
        if user:
            query = cls.visible_query(user).where(cls.id == item_id)
            query = cls.enhance_with_user_votes(query, user.id)

            if result := db.session.execute(query).first():
                story, user_vote = result
                story_data = story.to_detail_dict(user=user)
                story_data["user_vote"] = user_vote
                return story_data, 200

        if item := db.session.execute(query).scalar():
            return item.to_detail_dict(), 200
        return {"error": f"{cls.__name__} not found"}, 404

    @classmethod
    def get_analyst_review_snapshot(cls, user: User) -> list[str]:
        filter_args = {"range": "shift", "read": "false", "sort": "date_desc"}
        query = cls.visible_query(user, cls.get_filter_query(filter_args))
        query = cls._add_sorting_to_query(filter_args, query)
        story_ids = db.session.execute(query.with_only_columns(cls.id)).scalars().all()
        return list(dict.fromkeys(story_ids))

    @classmethod
    def get_additional_counts(cls, filter_query):
        filtered = filter_query.with_only_columns(cls.id, cls.read, cls.important).order_by(None).limit(None).offset(None).subquery()
        report_counts = select(ReportItemStory.story_id, func.count().label("count")).group_by(ReportItemStory.story_id).subquery()
        count_query = select(
            func.count().filter(filtered.c.read.is_(True)).label("read_count"),
            func.count().filter(filtered.c.important.is_(True)).label("important_count"),
            func.count().label("total_count"),
            db.cast(func.coalesce(func.sum(report_counts.c.count), 0), db.BigInteger).label("in_reports_count"),
        ).select_from(filtered.outerjoin(report_counts, report_counts.c.story_id == filtered.c.id))

        return db.session.execute(count_query).one()

    @classmethod
    def get_filter_query(cls, filter_args: dict) -> Select:
        matching_items = (
            db.select(NewsItem.id).join(OSINTSource, NewsItem.osint_source_id == OSINTSource.id).where(NewsItem.story_id == cls.id)
        )
        query = db.select(cls)

        if item_id := filter_args.get("story_id"):
            return query.where(matching_items.exists(), cls.id == item_id)

        if item_ids := filter_args.get("story_ids"):
            query = query.where(matching_items.exists(), cls.id.in_(item_ids))
            if exclude_attr := filter_args.get("exclude_attr"):
                query = cls._add_attribute_filter_to_query(query, exclude_attr, exclude=True)
            return query

        source_group_filters = []

        if filter_args.get("group"):
            matching_items = matching_items.outerjoin(
                OSINTSourceGroupOSINTSource, OSINTSource.id == OSINTSourceGroupOSINTSource.osint_source_id
            )
            matching_items = matching_items.outerjoin(
                OSINTSourceGroup, OSINTSourceGroupOSINTSource.osint_source_group_id == OSINTSourceGroup.id
            )

        if group := filter_args.get("group"):
            source_group_filters.append(OSINTSourceGroup.id.in_(group))

        if source := filter_args.get("source"):
            source_group_filters.append(OSINTSource.id.in_(source))
            if len(source) == 1 and not group and filter_args.get("limit") and db.engine.dialect.name == "postgresql":
                # Bound a single feed's page by linked IDs while still sorting by the story dates.
                from_source = NewsItem.osint_source_id == source[0]
                first_id = db.select(func.min(NewsItem.story_id)).where(from_source).scalar_subquery()
                last_id = db.select(func.max(NewsItem.story_id)).where(from_source).scalar_subquery()
                query = query.where(cls.id.between(first_id, last_id))

        if source_group_filters:
            matching_items = matching_items.where(or_(*source_group_filters))

        if language := filter_args.get("language"):
            languages = language if isinstance(language, list) else [language]
            languages = [str(lang).strip().lower() for lang in languages if lang is not None and str(lang).strip()]
            if languages:
                matching_items = matching_items.where(func.lower(NewsItem.language).in_(languages))
            else:
                matching_items = matching_items.where(false())

        query = query.where(matching_items.exists())

        if search := filter_args.get("search"):
            sort: bool = "relevance" in filter_args.get("sort", "").lower()
            query = cls._add_search_to_query(search, query, sort=sort)

        if exclude_attr := filter_args.get("exclude_attr"):
            query = cls._add_attribute_filter_to_query(query, exclude_attr, exclude=True)

        if include_attr := filter_args.get("include_attr"):
            query = cls._add_attribute_filter_to_query(query, include_attr, exclude=False)

        read = filter_args.get("read", "").lower()
        if read == "true":
            query = query.filter(Story.read)
        if read == "false":
            query = query.filter(Story.read == false())

        important = filter_args.get("important", "").lower()
        if important == "true":
            query = query.filter(Story.important)
        if important == "false":
            query = query.filter(Story.important == false())

        if classification := filter_args.get("classification", "").lower():
            query = cls._add_key_value_filter_to_query(query, "classification", classification)

        relevant = filter_args.get("relevant", "").lower()
        if relevant == "true":
            query = query.filter(Story.relevance > 0)
        if relevant == "false":
            query = query.filter(Story.relevance <= 0)

        in_report = filter_args.get("in_report", "").lower()
        if in_report in {"true", "false"}:
            in_reports = db.select(ReportItemStory.story_id).where(ReportItemStory.story_id == cls.id).exists()
            query = query.where(in_reports if in_report == "true" else ~in_reports)

        if tags := filter_args.get("tags"):
            for tag in tags:
                matching_tags = (
                    db.select(NewsItem.id)
                    .join(NewsItemTag, NewsItem.id == NewsItemTag.news_item_id)
                    .where(NewsItem.story_id == cls.id, or_(NewsItemTag.name == tag, NewsItemTag.tag_type == tag))
                )
                query = query.where(matching_tags.exists())

        if changed_by := filter_args.get("changed_by"):
            if changed_by == "me" and (user := filter_args.get("_user")):
                actor = cls.last_change_for_user(user)
                if actor:
                    query = query.filter(cls.last_change == actor)
            elif changed_by:
                query = query.filter(cls.last_change == changed_by)

        if filter_range := filter_args.get("range", "").lower():
            date_limit, _ = assess_range_bounds(filter_range, cls.utcnow())
            query = query.filter(cls.created >= date_limit)

        if timefrom := filter_args.get("timefrom"):
            normalized_timefrom = StoryPayload.model_validate({"created": timefrom}).created
            query = query.filter(cls.created >= normalized_timefrom)

        if timeto := filter_args.get("timeto"):
            normalized_timeto = StoryPayload.model_validate({"updated": timeto}).updated
            query = query.filter(cls.updated <= normalized_timeto)

        return query

    @classmethod
    def _add_search_to_query(cls, search: str, query: Select, sort: bool = False) -> Select:
        if db.engine.dialect.name == "postgresql":
            search_term = search.strip()
            if not search_term:
                return query

            ts_query = None
            if search_term.endswith("*"):
                prefix_body = search_term[:-1].strip()
                prefix_tokens = [cleaned for token in prefix_body.split() if (cleaned := re.sub(r"[^\w]", "", token))]
                if prefix_tokens:
                    prefix_query = " & ".join(f"{token}:*" for token in prefix_tokens)
                    ts_query = func.to_tsquery("simple", func.unaccent(prefix_query))

            if ts_query is None:
                ts_query = func.websearch_to_tsquery("simple", func.unaccent(search_term))

            logger.debug(f"FTS with: {search=} {sort=}")
            q = query.where(cls.search_vector.op("@@")(ts_query))
            if sort:
                q = q.order_by(db.desc(func.ts_rank_cd(cls.search_vector, ts_query, 32)))
            return q

        return cls._add_sqlite_search_query(search, query)

    @classmethod
    def _add_sqlite_search_query(cls, search: str, query: Select) -> Select:
        pattern = f"%{search}%"

        news_exists = cls.news_items.any(or_(NewsItem.title.ilike(pattern), NewsItem.content.ilike(pattern)))

        return query.where(
            or_(
                cls.title.ilike(pattern),
                cls.summary.ilike(pattern),
                news_exists,
            )
        )

    @classmethod
    def _add_sorting_to_query(cls, filter_args: dict[str, str], query: Select) -> Select:
        if sort := filter_args.get("sort", "date_desc").lower():
            if sort == "date_desc":
                query = query.order_by(db.desc(cls.created), db.desc(cls.title), db.desc(cls.id))

            elif sort == "date_asc":
                query = query.order_by(db.asc(cls.created), db.asc(cls.title), db.asc(cls.id))

            elif sort == "relevance":
                query = query.order_by(db.desc(cls.relevance), db.desc(cls.created), db.desc(cls.id))

            elif sort == "updated_desc":
                query = query.order_by(db.desc(cls.updated), db.desc(cls.title), db.desc(cls.id))

            elif sort == "updated_asc":
                query = query.order_by(db.asc(cls.updated), db.asc(cls.title), db.asc(cls.id))

        return query

    @classmethod
    def _add_key_value_filter_to_query(cls, query: Select, filter_key: str, filter_value: str) -> Select:
        nia1 = aliased(NewsItemAttribute)
        snia1 = aliased(StoryNewsItemAttribute)

        subquery = (
            db.select(snia1.story_id)
            .join(nia1, nia1.id == snia1.news_item_attribute_id)
            .filter((nia1.key == filter_key) & (nia1.value == filter_value))
            .distinct()
        )
        return query.filter(Story.id.in_(subquery))

    @classmethod
    def _add_attribute_filter_to_query(cls, query: Select, filter_key: str, exclude: bool = False) -> Select:
        matching_attribute = cls.attributes.any(NewsItemAttribute.key == filter_key)
        return query.where(~matching_attribute if exclude else matching_attribute)

    @classmethod
    def _add_paging_to_query(cls, filter_args: dict[str, Any], query: Select) -> Select:
        if offset := filter_args.get("offset"):
            query = query.offset(offset)
        if limit := filter_args.get("limit"):
            query = query.limit(limit)
        return query

    @classmethod
    def enhance_with_user_votes(cls, query: Select, user_id: str) -> Select:
        vote_subquery = (
            db.select(NewsItemVote.item_id, NewsItemVote.user_vote_expr.label("user_vote")).filter(NewsItemVote.user_id == user_id).subquery()
        )

        query = query.outerjoin(vote_subquery, Story.id == vote_subquery.c.item_id)
        query = query.add_columns(func.coalesce(vote_subquery.c.user_vote, "").label("user_vote"))
        return query.group_by(Story.id, vote_subquery.c.user_vote)

    @classmethod
    def enhance_with_report_count(cls, query: Select) -> Select:
        report_subquery = (
            db.select(ReportItemStory.story_id, func.count().label("report_count"))
            .group_by(ReportItemStory.story_id)
            .correlate(None)
            .subquery()
        )
        query = query.outerjoin(report_subquery, Story.id == report_subquery.c.story_id)
        query = query.add_columns(func.coalesce(report_subquery.c.report_count, 0).label("report_count"))
        return query.group_by(Story.id, report_subquery.c.report_count)

    @classmethod
    def get_by_filter(cls, filter_args: dict[str, Any], user: User | None = None) -> tuple[list[dict[str, Any]], dict[str, int] | None]:
        if user:
            filter_args = {**filter_args, "_user": user}
        base_query = cls.get_filter_query(filter_args)
        if user:
            base_query = cls.visible_query(user, base_query)

        query = cls._add_sorting_to_query(filter_args, base_query)
        query = cls._add_paging_to_query(filter_args, query)

        serialization_options = (
            selectinload(cls.attributes),
            selectinload(cls.misp_auto_update),
            selectinload(cls.news_items).selectinload(NewsItem.attributes),
            selectinload(cls.news_items).selectinload(NewsItem.tags),
            selectinload(cls.news_items).selectinload(NewsItem.osint_source),
        )
        if filter_args.get("worker", False) or not user:
            return [s.to_worker_dict() for s in cls.get_filtered(query.options(*serialization_options)) or []], None

        story_ids = list(db.session.scalars(query.with_only_columns(cls.id)))
        if filter_args.get("limit"):
            query = base_query.where(cls.id.in_(story_ids)).order_by(None)
            if story_ids:
                query = query.order_by(db.case({story_id: position for position, story_id in enumerate(story_ids)}, value=cls.id))

        query = query.options(*serialization_options)
        writable_sources = set(
            db.session.scalars(
                RoleBasedAccessService.filter_query_with_acl(
                    db.select(NewsItem.osint_source_id)
                    .outerjoin(OSINTSource, OSINTSource.id == NewsItem.osint_source_id)
                    .where(NewsItem.story_id.in_(story_ids)),
                    RBACQuery(user, ItemType.OSINT_SOURCE, require_write_access=True),
                )
            )
        )

        bookmarked_ids = StoryBookmark.bookmarked_story_ids(story_ids, user)
        if filter_args.get("no_count", False):
            stories = []
            for story in cls.get_filtered(query) or []:
                story_data = story.to_dict(user=user, writable_sources=writable_sources, bookmarked=story.id in bookmarked_ids)
                story_data["revision_count"] = story.get_revision_count()
                stories.append(story_data)
            return stories, None

        stories = []
        biggest_story = 0
        query = cls.enhance_with_user_votes(query, user.id)
        query = cls.enhance_with_report_count(query)

        for story, user_vote, report_count in db.session.execute(query):
            story_data = story.to_dict(user=user, writable_sources=writable_sources, bookmarked=story.id in bookmarked_ids)
            story_data["revision_count"] = story.get_revision_count()
            story_data["user_vote"] = user_vote
            story_data["in_reports_count"] = report_count
            biggest_story = max(biggest_story, len(story_data["news_items"]))
            stories.append(story_data)

        additional_counts = cls.get_additional_counts(base_query)._mapping

        count_dict = {
            "total_count": additional_counts["total_count"],
            "read_count": additional_counts["read_count"],
            "important_count": additional_counts["important_count"],
            "in_reports_count": additional_counts["in_reports_count"],
            "biggest_story": biggest_story,
        }

        return stories, count_dict

    @classmethod
    def get_by_filter_json(cls, filter_args: dict[str, Any], user: User | None):
        stories, count = cls.get_by_filter(filter_args=filter_args, user=user)

        if count:
            return {"items": stories, "counts": count}, 200

        return {"items": stories}, 200

    @classmethod
    def get_for_worker(cls, filter_args: dict[str, Any]) -> list[dict[str, Any]]:
        filter_args["worker"] = True
        stories, _ = cls.get_by_filter(filter_args=filter_args)
        return stories

    @classmethod
    def delete_news_items_from_story(cls, story_id: str, item_ids: set[str]) -> bool:
        query = select(NewsItem).where(NewsItem.story_id == story_id, NewsItem.id.in_(item_ids))
        items = db.session.scalars(query.order_by(NewsItem.id)).all()
        if len(items) != len(item_ids):
            # An absent ID was already deleted. A row outside this story belongs to another owner.
            missing = item_ids.difference(item.id for item in items)
            if db.session.scalar(select(db.exists().where(NewsItem.id.in_(missing)))):
                return False
        NewsItem.delete_imported_items(items)
        return True

    @classmethod
    def add_or_update(cls, data, misp: bool = False) -> tuple[dict, int]:
        if misp:
            # MISP supplies the complete membership only when news_items is present.
            data = {key: value for key, value in data.items() if key != "news_items_to_delete"}
        story_id = data.get("id")
        if story_id is not None and not isinstance(story_id, str):
            return {"error": "Story ID must be a string"}, 400
        if story_id:
            try:
                data = {**data, "id": cls.normalize_uuid_id(story_id)}
            except ValueError:
                return {"error": "Story ID must be a UUID"}, 400
        try:
            begin_sqlite_snapshot()
            article_draft = NewsItemConflict.get(data.get("id"))
            result, status = cls.import_story(data, replace_membership=misp, check_internal=misp)
            if article_draft and (status == 200 or "conflict" in result or "matching_story_ids" in result):
                db.session.delete(article_draft)
            db.session.commit()
            return result, status
        except TRANSACTION_ERRORS:
            raise
        except IntegrityError as exc:
            return handle_import_integrity_error(exc)
        except Exception:
            db.session.rollback()
            logger.exception("Importing story failed")
            return {"error": "Importing story failed"}, 500

    @classmethod
    def import_story(
        cls,
        data: dict,
        *,
        replace_membership: bool = False,
        edit_articles: bool = False,
        check_internal: bool = False,
        create_only: bool = False,
        user: User | None = None,
        replaced_positions: frozenset[int] = frozenset(),
    ) -> tuple[dict, int]:
        """Stage an import in the caller's transaction.

        Keyword-only flags prevent callers from swapping membership replacement and article editing.
        Replacement positions identify live matches removed by the reviewed decision.
        """
        story_id = data.get("id")
        if story_id is not None and not isinstance(story_id, str):
            return {"error": "Story ID must be a string"}, 400
        raw_items = data.get("news_items", [])
        if not isinstance(raw_items, list):
            return {"error": "news_items must be an array"}, 400
        replace_membership = replace_membership and "news_items" in data
        items = []
        for raw in raw_items:
            item, error = cls.check_news_item_data(raw)
            if item is None:
                return error or {"error": "Invalid news item data"}, 400
            items.append(item)

        begin_sqlite_snapshot()
        story = cls.get(story_id) if story_id else None
        if user is None and story_id:
            pending = NewsItemConflict.get(story_id)
            if pending is not None and pending.hold_for_analyst(story):
                return {"error": "An analyst must resolve the pending article review."}, 409
            # Repeated deliveries must also preserve a review already handed off to the story editor.
            if story and (StoryConflict.get(story_id) or pending and pending.destination_revision != story.review_version()):
                return cls.update_with_conflicts(story, data, replace_membership)
        if create_only and story is not None:
            return {"error": "The destination story was created. Reload before resolving it."}, 409
        if story is None and not items:
            return {"error": "A new story requires at least one article"}, 400
        if story:
            unreviewed_edit = user is None and "revision" not in data and (story.last_change or "").startswith("user_")
            if data.get("conflict") or unreviewed_edit or check_internal and cls.check_internal_changes(story.last_change):
                return cls.update_with_conflicts(story, data, replace_membership)
            if conflict := check_edit_revision(story, data):
                return conflict
        articles = []
        matches = []
        fresh_by_position = {}
        submitted_order: list[str] = []
        incoming_identities = ImportIdentityIndex[AssessNewsItem]()
        identities = NewsItem.import_identity_matches_bulk(items)
        multiple_matches = False
        for index, (item, (by_id, by_content, multiple)) in enumerate(zip(items, identities, strict=True)):
            multiple_matches |= multiple
            if by_id and by_content and by_id.id != by_content.id:
                if user is not None:
                    return {"error": AMBIGUOUS_ARTICLE_IDENTITY}, 409
                return {
                    "error": "Article ID and content match different local articles. Correct the incoming article before retrying.",
                    "matching_story_ids": [by_id.story_id, by_content.story_id],
                }, 409
            local = by_id or by_content
            if local is None:
                # Match earlier accepted articles as if each had been inserted in payload order.
                earlier, _ = incoming_identities.content_match(item)
                if earlier is not None:
                    continue
                item.id = item.import_id or NewsItem.uuid7_str()
                incoming_identities.add(item)
                fresh_by_position[index] = {**raw_items[index], "id": item.id}
                submitted_order.append(item.id)
            else:
                submitted_order.append(local.id)
            if (
                user
                and local
                and local.story_id is None
                and (
                    not local.allowed_with_acl(user, require_write_access=True)
                    or local.tlp_level.value not in user.get_highest_tlp().get_accessible_levels()
                )
            ):
                return {"error": "User is not allowed to import these articles"}, 403
            if by_id and by_content is None and by_id.story_id == story_id and not edit_articles:
                if replace_membership and story:
                    return cls.update_with_conflicts(story, data, replace_membership)
                return {"error": "The incoming article ID already exists with a different identity."}, 409
            articles.append((item, local))
            if local and local.story_id:
                matches.append(
                    {"news_item_id": local.id, "existing_story_id": local.story_id, "incoming_news_item_id": item.id, "incoming_index": index}
                )

        if story_id and matches and (multiple_matches or any(match["existing_story_id"] != story_id for match in matches)):
            retained = NewsItemConflict.save(
                story_id,
                incoming_story=data,
                matches=matches,
                replace_membership=replace_membership,
                requires_analyst_decision=user is not None or edit_articles,
                destination_revision=story.review_version() if story else None,
            )
            if not retained:
                return {"error": "Article conflict could not be retained. Check the conflict retention setting."}, 409
            return {"error": {"conflicts_number": len(matches)}}, 409
        if len({item["id"] for item in fresh_by_position.values()}) != len(fresh_by_position):
            return {"error": "An incoming article ID identifies more than one article."}, 409
        if multiple_matches:
            return {"error": AMBIGUOUS_ARTICLE_IDENTITY}, 409

        if user and fresh_by_position.keys() - replaced_positions and "ASSESS_CREATE" not in user.get_permissions():
            return {"error": "Assess Create is required to add new articles."}, 403

        with db.session.begin_nested() as changes:
            if story:
                result, status = cls._apply_import(story, data, articles, submitted_order, replace_membership, edit_articles, user)
            else:
                if matches:
                    return {"error": "An existing article already belongs to another story."}, 409
                adopted = [(local, item if edit_articles else None) for item, local in articles if local is not None]
                result, status = cls.add(
                    {**data, "news_items": list(fresh_by_position.values())},
                    user=user,
                    commit=False,
                    adopted=adopted,
                    news_item_order=submitted_order,
                )
            if status != 200:
                changes.rollback()
        if create_only and status != 200 and story_id and cls.get(story_id) is not None:
            return {"error": "The destination story was created. Reload before resolving it."}, 409
        return result, status

    @classmethod
    def _apply_import(
        cls,
        story: "Story",
        data: dict,
        articles: list[tuple[AssessNewsItem, NewsItem | None]],
        submitted_order: list[str],
        replace_membership: bool,
        edit_articles: bool,
        user: User | None,
    ) -> tuple[dict, int]:
        existing_order = [item.id for item in story.ordered_news_items]
        removed = set(existing_order) if replace_membership else set(data.get("news_items_to_delete") or [])
        unowned = [local for _, local in articles if local is not None and local.story_id is None]
        if unowned:
            try:
                StoryOperationsService.assign_news_items(story, unowned, {item.id: None for item in unowned})
                cls.refresh_tag_summaries_for_news_items(unowned)
            except NewsItemOwnershipChanged:
                return {"error": "Article ownership changed. Retry the import."}, 409
        fresh = []
        for item, local in articles:
            if local is None:
                fresh.append(item)
                continue
            removed.discard(local.id)
            if edit_articles and local.story_id == story.id:
                result, status = local.apply_resolution(item)
                if status != 200:
                    return result, status
        if removed and not cls.delete_news_items_from_story(story.id, removed):
            return {"error": "Article ownership changed. Retry the import."}, 409
        if removed:
            db.session.expire(story, ["news_items"])
        if fresh:
            with db.session.no_autoflush:
                added = [NewsItem.from_payload(item) for item in fresh]
                story.news_items.extend(added)
            cls._attribute_articles_to_sources(added)
            db.session.flush()
            cls.refresh_tag_summaries_for_news_items(added)
        retained = [item_id for item_id in existing_order if item_id not in removed]
        story.news_item_order = list(dict.fromkeys([*retained, *submitted_order]))
        result, status = cls.apply_update(story, data, user=user, external=True)
        return ({**result, "story": story.to_detail_dict()} if status == 200 else result), status

    @classmethod
    def _attribute_articles_to_sources(cls, articles: Sequence[NewsItem]) -> None:
        for news_item in articles:
            source = news_item.osint_source or OSINTSource.get(news_item.osint_source_id)
            if source and cls._is_manual_source(source):
                news_item.last_change = "internal"
                continue
            if source and (actor := cls.last_change_for_source(source)):
                news_item.last_change = actor

    @classmethod
    def add(
        cls,
        data,
        user: User | None = None,
        actor: str | None = None,
        commit: bool = True,
        adopted: Sequence[tuple[NewsItem, AssessNewsItem | None]] = (),
        news_item_order: list[str] | None = None,
    ) -> tuple[dict[str, Any], int]:
        try:
            if attributes := data.get("attributes"):
                data["attributes"] = NewsItemAttribute.unify_attributes_to_old_format(attributes)
            unowned = [item for item, _ in adopted]
            source = cls._first_news_item_source(data.get("news_items")) or (unowned[0].osint_source if unowned else None)
            resolved_actor = cls._resolve_actor(user=user, actor=actor, source=source)
            if resolved_actor is None and cls._is_actor_change(data.get("last_change")):
                resolved_actor = data.get("last_change")
            if resolved_actor is not None:
                data = {**data, "last_change": resolved_actor}
            story = cls.from_dict(data)
            cls._attribute_articles_to_sources(story.news_items)
            db.session.add(story)
            db.session.flush()
            if adopted:
                StoryOperationsService.assign_news_items(story, unowned, {item.id: None for item in unowned})
                for item, edits in adopted:
                    if edits is not None:
                        result, status = item.apply_resolution(edits)
                        if status != 200:
                            if commit:
                                db.session.rollback()
                            return result, status
                story.created, story.updated = story.get_story_dates(data.get("created"), data.get("updated"))
            news_item_ids = list(dict.fromkeys(news_item_order)) if news_item_order is not None else [item.id for item in story.news_items]
            if news_item_order is not None:
                story.news_item_order = news_item_ids
            cls.refresh_tag_summaries_for_news_items(story.news_items)
            story.update_status(change=resolved_actor, refresh_timestamps=False)
            story.record_revision(user, note="created")
            if commit:
                db.session.commit()

            logger.info(f"Story added successfully: {story.id}")
            return {
                "message": "Story added successfully",
                "story_id": story.id,
                "news_item_ids": news_item_ids,
            }, 200
        except NewsItemOwnershipChanged:
            if commit:
                db.session.rollback()
            return {"error": "Article ownership changed. Retry the import."}, 409
        except TRANSACTION_ERRORS:
            raise
        except IntegrityError as exc:
            if is_unique_violation(exc):
                if commit:
                    db.session.rollback()
                return {"error": "A story or article with an incoming identity already exists. Reload before retrying."}, 409
            logger.exception()
            if commit:
                db.session.rollback()
            return {"error": "Story already exists"}, 400

        except Exception:
            logger.exception(f"Failed to add story: {data}")
            if commit:
                db.session.rollback()
            return {"error": "Failed to add story"}, 400

    @classmethod
    def add_from_news_item(cls, news_item: AssessNewsItem, user: User | None = None, commit: bool = True) -> "tuple[dict, int]":
        if news_item_obj := NewsItem.get_by_payload_identity(news_item):
            logger.warning("Identical news item found. Skipping...")
            return {
                "error": "Identical news item found. Skipping...",
                "skipped_news_item_story_id": news_item_obj.story_id,
                "skipped_news_item_id": news_item_obj.id,
            }, 409

        data = {
            "title": news_item.title or "",
            "created": news_item.published,
            "news_items": [news_item.to_core_dict()],
        }

        return cls.add(data, user=user, commit=commit)

    @classmethod
    def add_or_update_for_misp(cls, data: list) -> "tuple[dict[str, Any], int]":
        if not data:
            return {"error": "No data provided"}, 400
        results = []
        story_ids = []
        status = 200
        for story in data:
            if not isinstance(story, dict) or not isinstance(story.get("id"), str) or not story["id"]:
                result, story_status = {"error": "Expected a story with a nonempty string id"}, 400
            else:
                try:
                    result, story_status = cls.add_or_update(story, misp=True)
                except TRANSACTION_ERRORS as exc:
                    result, story_status = handle_database_error(exc)
            if story_status != 200:
                status = max(status, story_status)
                results.append(result)
            else:
                story_ids.append(result["story_id"] if "story_id" in result else result["id"])
        if results:
            return {"error": "Some stories could not be added", "details": {"errors": results, "story_ids": story_ids}}, status
        return {"message": "Stories added or updated successfully", "details": {"story_ids": story_ids}}, 200

    @classmethod
    def check_news_item_data(cls, news_item: dict[str, Any]) -> tuple[AssessNewsItem | None, dict[str, str] | None]:
        try:
            return AssessNewsItem.from_input(news_item), None
        except ValidationError as exc:
            return None, AssessNewsItem.validation_error_response(exc, prefix="Invalid news item data")

    @classmethod
    def add_single_news_item(cls, news_item: dict, user: User | None = None, commit: bool = True) -> tuple[dict, int]:
        normalized_news_item, err = cls.check_news_item_data(news_item)
        if err:
            logger.error(err)
            return err, 400
        if normalized_news_item is None:
            return {"error": "Invalid news item data"}, 400
        try:
            return cls.add_from_news_item(normalized_news_item, user=user, commit=commit)
        except TRANSACTION_ERRORS:
            raise
        except Exception:
            logger.exception("Failed to add news items")
            return {"error": "Failed to add news items"}, 400

    @classmethod
    def add_news_items(cls, news_items_list: list[dict], user: User | None = None, collection: bool = False):
        if collection:
            from core.service.collection import CollectionService

            return CollectionService.ingest(news_items_list)

        story_ids = []
        news_item_ids = []
        skipped_count = 0
        try:
            for news_item in news_items_list:
                normalized_news_item, err = cls.check_news_item_data(news_item)
                if err:
                    logger.warning(err)
                    skipped_count += 1
                    continue
                if normalized_news_item is None:
                    skipped_count += 1
                    continue
                message, status = cls.add_from_news_item(normalized_news_item, user=user)
                if status > 299:
                    skipped_count += 1
                    continue
                story_ids.append(message["story_id"])
                news_item_ids += message["news_item_ids"]
            db.session.commit()
        except Exception:
            logger.exception("Failed to add news items")
            db.session.rollback()
            return {"error": "Failed to add news items"}, 400

        result = {"story_ids": story_ids, "news_item_ids": news_item_ids, "message": f"{len(news_item_ids)} News items added successfully"}
        if skipped_count == len(news_items_list):
            result["message"] = "All news items were skipped"
            logger.warning(result)
            return result, 200
        if skipped_count:
            result["warning"] = f"{skipped_count} items were skipped"
            logger.warning(result)
        logger.info(f"News items added successfully: {result}")
        return result, 200

    @classmethod
    def visible_query(cls, user: User, query: Select | None = None) -> Select:
        query = db.select(cls) if query is None else query
        query = RoleBasedAccessService.filter_story_query_with_acl(query, user)
        return RoleBasedAccessService.filter_query_with_tlp(query, user)

    def allowed_to_read(self, user: User) -> bool:
        return db.session.execute(self.visible_query(user).where(Story.id == self.id)).scalar() is not None

    @classmethod
    def get_visible_bulk(cls, story_ids: list[str], user: User | None) -> tuple[list["Story"], list[str]]:
        """Resolve story ids, applying ACL and TLP filters when a user is given.

        Returns the resolved stories (deduplicated, in request order) and the ids that
        were not found or are not visible to the user. Both cases are reported the
        same way so callers cannot be used to probe for hidden stories.
        """
        unique_ids = list(dict.fromkeys(story_ids))
        if not unique_ids:
            return [], []
        query = db.select(cls).where(cls.id.in_(unique_ids))
        if user is not None:
            query = cls.visible_query(user, query)
        stories_by_id = {story.id: story for story in db.session.execute(query).scalars().all()}
        stories = [stories_by_id[story_id] for story_id in unique_ids if story_id in stories_by_id]
        missing = [story_id for story_id in unique_ids if story_id not in stories_by_id]
        return stories, missing

    def allowed_to_update(self, user: User, writable_sources: set[str | None] | None = None) -> bool:
        accessible_tlps = user.get_highest_tlp().get_accessible_levels()
        return (
            "ASSESS_UPDATE" in user.get_permissions()
            and not any(attribute.key == "rt_id" for attribute in self.attributes)
            and self.tlp_level.value in accessible_tlps
            and all(
                item.osint_source_id in writable_sources
                if writable_sources is not None
                else item.allowed_with_acl(user, require_write_access=True)
                for item in self.news_items
            )
        )

    @classmethod
    def update(
        cls,
        story_id: str,
        data: dict[str, Any],
        user=None,
        external: bool = False,
        actor: str | None = None,
    ) -> tuple[dict, int]:
        story: Story | None = cls.get(story_id)
        logger.debug(f"Updating story {story_id} with data: {data}")
        if not story:
            return {"error": "Story not found"}, 404

        response, status = cls.apply_update(story, data, user=user, external=external, actor=actor)
        if status != 200:
            return response, status
        db.session.commit()
        return {**response, "story": story.to_detail_dict()}, 200

    @classmethod
    def apply_update(
        cls,
        story: "Story",
        data: dict[str, Any],
        user: User | None = None,
        external: bool = False,
        actor: str | None = None,
    ) -> tuple[dict, int]:
        """Apply an update in the caller's transaction, without committing or publishing side effects."""
        if user is not None and not story.allowed_to_update(user):
            return {"error": "User is not allowed to update story"}, 403

        if conflict := check_edit_revision(story, data):
            return conflict

        if "misp_auto_update" in data and (not user or "CONNECTOR_USER_ACCESS" not in user.get_permissions()):
            return {"error": "forbidden"}, 403

        if "misp_auto_update" in data and data["misp_auto_update"] is not None:
            try:
                StoryMispAutoUpdate.configure(story, data["misp_auto_update"])
            except ValueError:
                logger.exception("Failed to configure MISP auto-update")
                return {"error": "Select a MISP connector for auto-update"}, 400

        number = advance_revision(story)
        if "vote" in data and user:
            story.vote(data["vote"], user.id)

        if "important" in data:
            story.important = data["important"]

        if "read" in data:
            story.read = data["read"]

        if "title" in data:
            story.title = data["title"]

        if "description" in data:
            story.description = data["description"]

        if "summary" in data:
            story.summary = data["summary"]

        if "attributes" in data:
            story.set_attributes(data["attributes"] or [])

        if "relevance_override" in data:
            story.relevance_override = data["relevance_override"] or 0
        elif "relevance" in data:
            story.relevance_override = data["relevance"] or 0

        actor = cls._determine_actor_for_update(story=story, user=user, external=external, actor=actor)

        if actor is not None:
            story.last_change = actor

        if external and "news_items" in data:
            story.update_status_attributes()
        else:
            story.refresh_tlp()
        story.update_timestamps()
        story.recompute_relevance()
        story.record_revision(user, note="update", number=number)
        return {"message": "Story updated successfully", "id": story.id}, 200

    @classmethod
    def update_with_conflicts(cls, story: "Story", upstream_data: dict[str, Any], replace_membership: bool) -> tuple[dict[str, Any], int]:
        has_proposals_value: str | None = None
        if attributes_map := upstream_data.get("attributes", {}):
            attributes_map = NewsItemAttribute.parse_attributes(attributes_map)
            if proposals_attr := attributes_map.get("has_proposals"):
                has_proposals_value = proposals_attr.value

        current_full = story.to_worker_dict()

        if not StoryConflict.save(
            story.id, incoming_story=upstream_data, has_proposals=has_proposals_value, replace_membership=replace_membership
        ):
            return {"error": "Story conflict could not be retained. Check the conflict retention setting."}, 409

        return {
            "warning": "Story Conflict detected",
            "conflict": {"local": current_full, "new": upstream_data},
        }, 409

    def set_attributes(self, attributes: list[dict]):
        """
        Synchronize story attributes to match the provided list.
        Calls patch_attributes() for add/update,
        remove_attributes() for deletions.
        """
        parsed_attributes = NewsItemAttribute.parse_attributes(attributes)
        input_keys = set(parsed_attributes.keys())
        existing_keys = {attr.key for attr in self.attributes}

        self.patch_attributes(list(parsed_attributes.values()))

        keys_to_remove = existing_keys - input_keys
        self.remove_attributes(list(keys_to_remove))

    def patch_attributes(self, attributes: list[NewsItemAttribute] | dict[str, dict]):
        if not attributes:
            return
        if isinstance(attributes, dict) or not isinstance(attributes[0], NewsItemAttribute):
            attributes = list(NewsItemAttribute.parse_attributes(attributes).values())
        for attribute in attributes:
            if isinstance(attribute, NewsItemAttribute):
                if attribute.key == "TLP":
                    continue
                self.upsert_attribute(attribute)
            else:
                logger.warning(f"Expected NewsItemAttribute, got {type(attribute)}")
        self.refresh_tlp()

    def remove_attributes(self, keys: list[str]):
        """
        Remove attributes from the story whose keys are in the provided list.
        """
        for key in keys:
            if (attr := self.find_attribute_by_key(key)) and key != "TLP":
                self.attributes.remove(attr)
                db.session.delete(attr)
        self.refresh_tlp()

    def clear_bot_execution_attributes(self) -> None:
        self.remove_attributes([bot_type.name for bot_type in BOT_TYPES])

    def upsert_attribute(self, attribute: NewsItemAttribute) -> None:
        if existing_attribute := self.find_attribute_by_key(attribute.key):
            existing_attribute.value = attribute.value
        else:
            self.attributes.append(attribute)

    def find_attribute_by_key(self, key: str) -> NewsItemAttribute | None:
        return next((attribute for attribute in self.attributes if attribute.key == key), None)

    def vote(self, vote_data, user_id):
        vote = NewsItemVote.get_by_filter(item_id=self.id, user_id=user_id)
        if vote is None:
            vote = self.create_new_vote(user_id)

        if vote.like and vote_data == "like":
            vote = self.remove_like_vote(vote)
        elif vote.dislike and vote_data == "dislike":
            vote = self.remove_dislike_vote(vote)
        elif vote.like and vote_data == "dislike":
            vote = self.change_like_to_dislike(vote)
        elif vote.dislike and vote_data == "like":
            vote = self.change_dislike_to_like(vote)
        elif vote_data == "like":
            self.likes = self.likes + 1
            vote.like = True
        elif vote_data == "dislike":
            self.dislikes = self.dislikes + 1
            vote.dislike = True
        self.recompute_relevance()
        return vote

    def remove_like_vote(self, vote):
        self.likes = self.likes - 1
        vote.like = False
        return vote

    def remove_dislike_vote(self, vote):
        self.dislikes = self.dislikes - 1
        vote.dislike = False
        return vote

    def change_like_to_dislike(self, vote):
        self.likes = self.likes - 1
        self.dislikes = self.dislikes + 1
        vote.like = False
        vote.dislike = True
        return vote

    def change_dislike_to_like(self, vote):
        self.likes = self.likes + 1
        self.dislikes = self.dislikes - 1
        vote.like = True
        vote.dislike = False
        return vote

    def create_new_vote(self, user_id):
        vote = NewsItemVote(item_id=self.id, user_id=user_id)
        db.session.add(vote)
        return vote

    @classmethod
    def delete_by_id(cls, story_id, user):
        story = cls.get(story_id)
        if not story:
            logger.debug(f"Story with id: {story_id} not found")
            return {"error": "Story not found"}, 404

        if cls.is_assigned_to_report([story_id]):
            logger.debug(f"Story with: {story_id} assigned to a report")
            return {"error": "Story is assigned to a report"}, 500

        for news_item in story.news_items[:]:
            if news_item.allowed_with_acl(user, True):
                story.news_items.remove(news_item)
                news_item.delete_item()
            else:
                logger.debug(f"User {user.id} not allowed to remove news item {news_item.id}")
                return {"error": "User is not allowed to remove news item"}, 403

        story.update_status()

        db.session.commit()

        return {"message": "Successfully deleted story"}, 200

    def delete(self, user):
        return self.delete_by_id(self.id, user)

    @classmethod
    def is_assigned_to_report(cls, story_ids: list) -> bool:
        return any(ReportItemStory.is_assigned(story_id) for story_id in story_ids)

    @classmethod
    def group_multiple_stories(
        cls,
        story_mappings: list[list[str]],
        user: User | None = None,
        actor: str | None = None,
    ):
        try:
            candidates = {sid for group in story_mappings if isinstance(group, list) for sid in group if isinstance(sid, str)}
            stories = {story.id: story for story in cls.get_bulk(list(candidates))}
            for story_ids in story_mappings:
                response, status = cls.group_stories(story_ids, user=user, actor=actor, commit=False, batch_stories=stories)
                if status != 200:
                    db.session.rollback()
                    return response, status
            db.session.commit()
        except TRANSACTION_ERRORS:
            raise
        except Exception:
            db.session.rollback()
            logger.exception("Grouping multiple stories failed")
            return {"error": "grouping failed"}, 500
        return {"message": "success"}, 200

    @classmethod
    def move_items_to_story(
        cls,
        story_id: str,
        expected_owners: dict[str, str | None],
        expected_revisions: dict[str, int],
        user: User | None = None,
        actor: str | None = None,
    ):
        actor = cls.resolve_actor(user=user, actor=actor)
        try:
            ids = {story_id, *(owner for owner in expected_owners.values() if owner is not None)}
            stories = {story.id: story for story in cls.get_bulk(list(ids))}
            if ids != expected_revisions.keys() or {sid: s.revision for sid, s in stories.items()} != expected_revisions:
                return {"error": "Stories changed. Reload before moving articles."}, 409
            story = stories[story_id]
            items = {item.id: item for item in StoryOperationsService.selected_news_items(expected_owners)}
            selected_items = (items[item_id] for item_id in expected_owners)
            sources = StoryOperationsService.transfer_news_items_to_story(story, selected_items, stories, user)
            processed_stories = StoryOperationsService.finalize_story_merge(
                story,
                sources,
                actor=actor,
                user=user,
                revision_note="move_items_to_story",
            )
            for processed_story in processed_stories:
                processed_story.record_revision(user, note="move_items_to_story", number=processed_story.revision)
            cls.refresh_tag_summaries_for_stories(processed_stories)
            db.session.commit()
            return {"message": "success"}, 200
        except StoryWriteAccessDenied:
            db.session.rollback()
            return {"error": "User is not allowed to update story"}, 403
        except NewsItemOwnershipChanged:
            db.session.rollback()
            return {"error": "News item ownership changed. Retry the move."}, 409
        except TRANSACTION_ERRORS:
            raise
        except Exception:
            db.session.rollback()
            logger.exception("Grouping Stories Failed")
            return {"error": "grouping failed"}, 500

    @classmethod
    def group_stories(
        cls,
        story_ids: Sequence[str],
        user: User | None = None,
        actor: str | None = None,
        commit: bool = True,
        batch_stories: Mapping[str, "Story"] | None = None,
        expected_revisions: dict[str, int] | None = None,
    ):
        actor = cls.resolve_actor(user=user, actor=actor)
        try:
            if not isinstance(story_ids, list):
                return {"error": "story_ids must be a list"}, 400

            if len(story_ids) < 2 or any(not isinstance(a_id, str) or len(a_id) == 0 for a_id in story_ids):
                return {"error": "at least two valid Story ids needed"}, 404

            stories = (
                {story.id: story for story in cls.get_bulk(list(story_ids))}
                if batch_stories is None
                else {sid: batch_stories[sid] for sid in story_ids if sid in batch_stories and not inspect(batch_stories[sid]).deleted}
            )
            if expected_revisions is not None and any(
                sid not in stories or stories[sid].revision != revision for sid, revision in expected_revisions.items()
            ):
                if commit:
                    db.session.rollback()
                return {"error": "Selected stories changed. Reopen the grouping dialog."}, 409
            first_story = stories.get(story_ids[0])
            if not first_story or (user is not None and not set(story_ids).issubset(stories)):
                if commit:
                    db.session.rollback()
                return {"error": "Story not found"}, 404
            source_stories = [stories[sid] for sid in dict.fromkeys(story_ids[1:]) if sid in stories and sid != first_story.id]
            items = (item for source in source_stories for item in source.ordered_news_items)
            sources = StoryOperationsService.transfer_news_items_to_story(first_story, items, stories, user)

            processed_stories = StoryOperationsService.finalize_story_merge(
                first_story,
                sources,
                actor=actor,
                user=user,
                revision_note="group_stories",
            )
            for story in processed_stories:
                story.record_revision(user, note="group_stories", number=story.revision)
            cls.refresh_tag_summaries_for_stories(processed_stories)
            if commit:
                db.session.commit()
            return {"message": "Clustering Stories successful", "id": first_story.id}, 200
        except StoryWriteAccessDenied:
            if commit:
                db.session.rollback()
            return {"error": "User is not allowed to update story"}, 403
        except NewsItemOwnershipChanged:
            if commit:
                db.session.rollback()
            return {"error": "News item ownership changed. Retry grouping."}, 409
        except TRANSACTION_ERRORS:
            raise
        except Exception:
            if commit:
                db.session.rollback()
            logger.exception("Grouping Stories Failed")
            return {"error": "Grouping Stories Failed"}, 500

    @classmethod
    def ungroup_multiple_stories(cls, story_ids: list[str], user: User | None = None, revisions: dict[str, int] | None = None):
        for story_id in sorted(set(story_ids)):
            story = cls.get(story_id)
            if revisions is not None and (not story or story.revision != revisions[story_id]):
                db.session.rollback()
                return {"error": "Stories changed. Reload before ungrouping."}, 409
            response, status = cls.ungroup_story(story_id, user, commit=False)
            if status != 200:
                db.session.rollback()
                return response, status
        db.session.commit()
        return {"message": "Ungrouping Stories successful"}, 200

    @classmethod
    def ungroup_story(cls, story_id: str, user: User | None = None, actor: str | None = None, commit: bool = True):
        actor = cls.resolve_actor(user=user, actor=actor)
        try:
            story = cls.get(story_id)
            if ReportItemStory.is_assigned(story_id):
                if commit:
                    db.session.rollback()
                return {"error": "Story is assigned to a report"}, 400
            if not story:
                if commit:
                    db.session.rollback()
                return {"error": "Story not found"}, 404
            new_story_ids: list[str] = []
            number = advance_revision(story)
            query = select(NewsItem).where(NewsItem.story_id == story_id).order_by(NewsItem.id)
            for news_item in db.session.scalars(query.execution_options(populate_existing=True)).all():
                if (user is None or news_item.allowed_with_acl(user, True)) and (
                    new_story_id := cls.create_from_item(news_item, commit=False, actor=actor)
                ):
                    new_story_ids.append(new_story_id)
            StoryBookmark.replace_story_after_ungroup(story, new_story_ids)
            story.update_status(change=actor)
            story.record_revision(user, note="ungroup_story", number=number)
            if commit:
                db.session.commit()
            return {"message": "Ungrouping Stories successful"}, 200
        except TRANSACTION_ERRORS:
            raise
        except Exception:
            if commit:
                db.session.rollback()
            logger.exception("Ungrouping Stories Failed")
            return {"error": "Ungrouping Stories failed"}, 500

    @classmethod
    def ungroup_news_items_from_story(
        cls,
        newsitem_ids: list,
        user: User | None = None,
        actor: str | None = None,
        confirm: bool = False,
        expected_owners: dict[str, str] | None = None,
        expected_revisions: dict[str, int] | None = None,
    ):
        # Local imports: core.model.report_item imports this module at module level.
        from core.model.report_item import ReportItem
        from core.service.report_story_sync import ReportStorySyncService

        actor = cls.resolve_actor(user=user, actor=actor)
        try:
            owner_query = select(NewsItem.id, NewsItem.story_id).where(NewsItem.id.in_(newsitem_ids), NewsItem.story_id.is_not(None))
            owners = {item_id: owner for item_id, owner in db.session.execute(owner_query)}
            parents = {story.id: story for story in cls.get_bulk(list(set(owners.values())))}
            if parents.keys() != set(owners.values()) or (expected_owners is not None and owners != expected_owners):
                raise NewsItemOwnershipChanged
            if expected_revisions is not None and {sid: s.revision for sid, s in parents.items()} != expected_revisions:
                return {"error": "Stories changed. Reload before ungrouping."}, 409
            removable_items = {
                item.id: (item, parents[owners[item.id]])
                for item in StoryOperationsService.selected_news_items(owners)
                if user and item.allowed_with_acl(user, True)
            }

            # Check every story before any change, so a rejected request never leaves other stories partially ungrouped.
            affected_stories = {story for _, story in removable_items.values()}
            emptied_stories = {story for story in affected_stories if all(item.id in removable_items for item in story.news_items)}
            reports_to_revise = ReportItem.get_for_stories([story.id for story in affected_stories])
            emptied_reports = [report for report in reports_to_revise if not emptied_stories.isdisjoint(report.stories)]
            # access_allowed checks ACL and TLP only, so detaching from reports also needs the report-edit role.
            if emptied_reports and (
                not user
                or "ANALYZE_UPDATE" not in user.get_permissions()
                or any(not report.access_allowed(user, True) for report in emptied_reports)
            ):
                return {"error": "User is not allowed to update report"}, 403
            if emptied_reports and not confirm:
                return {
                    "error": "Ungrouping removes the story from reports",
                    "reports": [{"id": report.id, "title": report.title} for report in emptied_reports],
                }, 409

            advance_revisions(affected_stories)
            # An emptied story is deleted, and ON DELETE CASCADE would drop its report links silently,
            # so detach it from its reports explicitly first, clearing its ID from report STORY attributes.
            for report in emptied_reports:
                stories_to_detach = [story for story in emptied_stories if story in report.stories]
                report.stories = [story for story in report.stories if story not in stories_to_detach]
                ReportStorySyncService.sync_report_membership(report, stories_to_detach, "detach", record_revision=False)

            processed_stories = set()
            new_stories_ids = []
            removed_titles_by_story: dict[Story, set[str]] = {}
            for news_item, story in removable_items.values():
                removed_titles_by_story.setdefault(story, set()).add(news_item.title)
                story.news_items.remove(news_item)
                processed_stories.add(story)
                new_stories_ids.append(cls.create_from_item(news_item, commit=False, actor=actor))
            for story in processed_stories:
                if story.news_items and story.title in removed_titles_by_story.get(story, set()):
                    story.title = story.ordered_news_items[0].title
                story.update_status(change=actor)
            for story in processed_stories:
                story.record_revision(user, note="ungroup_news_items", number=story.revision)
            ReportStorySyncService.record_report_revisions(reports_to_revise, user, "ungroup_news_items")
            db.session.commit()
            return {"message": f"Successfully ungrouped {len(newsitem_ids)} items from their story", "new_stories_ids": new_stories_ids}, 200
        except NewsItemOwnershipChanged:
            db.session.rollback()
            return {"error": "News item ownership changed. Retry ungrouping."}, 409
        except TRANSACTION_ERRORS:
            raise
        except Exception:
            db.session.rollback()
            logger.exception("Ungrouping News Item stories Failed")
            return {"error": "ungroup failed"}, 500

    @classmethod
    def update_stories(cls, stories: set["Story"], actor: str | None = None):
        for story in stories:
            story.update_status(change=actor)

    @classmethod
    def check_internal_changes(cls, last_change: str | None) -> bool:
        if last_change is None:
            return False
        if last_change in {"internal", "external"}:
            return last_change == "internal"
        return not last_change.startswith(("collector_", "connector_"))

    @classmethod
    def create_from_item(cls, news_item: NewsItem, commit: bool = True, actor: str | None = None) -> str | None:
        change = actor or news_item.last_change or "internal"
        source_story = cls.get(news_item.story_id)
        inherited_override = source_story.find_attribute_by_key("tlp_override") if source_story else None
        if source_story and news_item in source_story.news_items:
            source_story.news_items.remove(news_item)

        new_story = Story(
            title=news_item.title,
            created=news_item.published,
            description=news_item.review or news_item.content,
            news_items=[news_item],
            attributes=[{"key": "tlp_override", "value": inherited_override.tlp_level.value}]
            if inherited_override and inherited_override.value
            else None,
            last_change=change,
        )
        db.session.add(new_story)
        db.session.flush()

        new_story.update_status(change=change, refresh_timestamps=False)
        new_story.record_revision(note="created")
        if commit:
            db.session.commit()
        return new_story.id or None

    def get_classification(self) -> str:
        return story_classification(item.get_classification() for item in self.news_items)

    def get_story_sentiment(self) -> str:
        counts = Counter(item.get_sentiment() for item in self.news_items)

        pos = counts.get("positive", 0)
        neg = counts.get("negative", 0)
        neu = counts.get("neutral", 0)

        if pos == 0 and neg == 0 and neu == 0:
            return "none"

        max_count = max(pos, neg, neu)
        leaders = [label for label, count in (("positive", pos), ("negative", neg), ("neutral", neu)) if count == max_count]

        return leaders[0] if len(leaders) == 1 else "mixed"

    def remove_empty_story(self) -> bool:
        if len(self.news_items) == 0:
            StoryOperationsService.delete_votes_for_story_ids([self.id])
            NewsItemTag.remove_by_story(self)
            db.session.delete(self)
            logger.debug(f"Deleting empty Story - 'ID': {self.id}")
            return True
        return False

    def update_status(self, change: str | None = None, refresh_timestamps: bool = True):
        if self.remove_empty_story():
            return
        if self.news_item_order:
            self.news_item_order = [item.id for item in self.ordered_news_items]
        if refresh_timestamps:
            self.update_timestamps()
        self.update_status_attributes()
        self.recompute_relevance()
        if change is not None:
            self.last_change = change
        elif not self._is_actor_change(self.last_change):
            if self.news_items:
                source = self.news_items[0].osint_source if self.news_items[0] else None
                if self._is_manual_source(source):
                    self.last_change = self.last_change or "internal"
                else:
                    self.last_change = self.last_change_for_source(source) or self.last_change or "external"
            else:
                self.last_change = self.last_change or "internal"

    def update_status_attributes(self):
        self.refresh_tlp()
        attributes = [
            NewsItemAttribute(key="classification", value=self.get_classification()),
            NewsItemAttribute(key="sentiment", value=self.get_story_sentiment()),
        ]
        for attribute in attributes:
            if attribute.value != "none" or self.find_attribute_by_key(attribute.key):
                self.upsert_attribute(attribute)

    @staticmethod
    def _comparison_timestamp(value: datetime) -> datetime:
        return BaseModel.as_utc_aware(value)

    def update_timestamps(self):
        self.updated = self.utcnow()
        if published_dates := [news_item.published for news_item in self.news_items if news_item.published]:
            self.created = min(published_dates, key=self._comparison_timestamp)

    def refresh_tlp(self) -> None:
        levels = [item.tlp_level for item in self.news_items]
        if (override := self.find_attribute_by_key("tlp_override")) and override.value:
            levels.append(override.tlp_level)
        self.upsert_attribute(NewsItemAttribute("TLP", TLPLevel.get_most_restrictive_tlp(levels).value))

    @property
    def tlp_level(self) -> TLPLevel:
        attribute = self.find_attribute_by_key("TLP")
        return attribute.tlp_level if attribute else TLPLevel.CLEAR

    @property
    def ordered_news_items(self) -> list[NewsItem]:
        items = {item.id: item for item in self.news_items}
        ordered = [items.pop(item_id) for item_id in self.news_item_order or [] if item_id in items]
        return ordered + [items[item_id] for item_id in sorted(items)]

    def to_dict(
        self, user: User | None = None, writable_sources: set[str | None] | None = None, bookmarked: bool | None = None
    ) -> dict[str, Any]:
        data = super().to_dict()
        if user is not None:
            data["can_edit"] = self.allowed_to_update(user, writable_sources=writable_sources)
            data["bookmarked"] = bookmarked if bookmarked is not None else self.id in StoryBookmark.bookmarked_story_ids([self.id], user)
        data.pop("news_item_order", None)
        data["tlp_level"] = self.tlp_level.value
        data["attributes"] = [attribute.to_small_dict() for attribute in self.attributes]
        data["news_items"] = [news_item.to_detail_dict() for news_item in self.ordered_news_items]
        data["tags"] = [tag.to_dict() for tag in self.tags]
        data["links"] = self.links
        if self.misp_auto_update:
            data["misp_auto_update"] = self.misp_auto_update.to_dict()
        del data["search_vector"]
        return data

    def to_detail_dict(self, user: User | None = None) -> dict[str, Any]:
        data = self.to_dict(user=user)
        data["detail_view"] = True
        data["in_reports_count"] = ReportItemStory.count(self.id)
        data["revision_count"] = self.get_revision_count()
        return data

    def to_report_dict(self) -> dict[str, Any]:
        """Fields displayed on a linked Story card in Analyze."""
        return {"id": self.id, "title": self.title, "summary": self.summary, "important": self.important, "links": self.links}

    def to_export_dict(self) -> dict[str, Any]:
        data = self.to_dict()
        data["attributes"] = [attribute.to_small_dict() for attribute in self.attributes]
        return data

    def to_worker_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data.pop("news_item_order", None)
        data["tlp_level"] = self.tlp_level.value
        data["news_items"] = [news_item.to_dict() for news_item in self.news_items]
        data["tags"] = {tag.name: tag.to_dict() for tag in self.tags}
        if self.misp_auto_update:
            data["misp_auto_update"] = self.misp_auto_update.to_dict()
        data["attributes"] = {attribute.key: attribute.to_small_dict() for attribute in self.attributes}
        del data["search_vector"]

        return data

    def record_revision(self, user: User | None = None, note: str | None = None, number: int | None = None) -> StoryRevision | None:
        state = inspect(self)
        if not self.id or not state or state.deleted or state.detached or self in db.session.deleted:
            return None

        revision = StoryRevision()
        revision.story_id = self.id
        revision.revision = number if number is not None else advance_revision(self)
        revision.created_by_id = getattr(user, "id", None)
        revision.note = note
        revision.data = self.to_detail_dict()
        db.session.add(revision)
        return revision

    def review_version(self) -> str:
        return StoryRevision.review_versions([self])[self.id]

    def get_revision_count(self) -> int:
        """Get the number of revisions for this story"""
        return self.revision or 0


class NewsItemVote(BaseModel):
    __tablename__ = "news_item_vote"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    like: Mapped[bool] = db.Column(db.Boolean, default=False)
    dislike: Mapped[bool] = db.Column(db.Boolean, default=False)
    item_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH))
    user_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("user.id", ondelete="CASCADE"), nullable=True)

    @hybrid_property
    def user_vote(self):
        if self.like:
            return "like"
        elif self.dislike:
            return "dislike"
        return ""

    @user_vote.expression
    def user_vote_expr(cls):
        return db.case(
            (cls.like == true(), "like"),
            (cls.dislike == true(), "dislike"),
            else_="",
        )

    def __init__(self, item_id, user_id, like=False, dislike=False):
        self.id = self.uuid7_str()
        self.item_id = item_id
        self.user_id = user_id
        self.like = like
        self.dislike = dislike

    @classmethod
    def get_by_filter(cls, item_id: str, user_id: str):
        return cls.get_first(db.select(cls).filter_by(item_id=item_id, user_id=user_id))

    @classmethod
    def get_user_vote(cls, item_id: str, user_id: str):
        if vote := cls.get_by_filter(item_id, user_id):
            return {"like": vote.like, "dislike": vote.dislike}
        return {"like": False, "dislike": False}


class StoryMispAutoUpdate(BaseModel):
    __tablename__ = "story_misp_auto_update"

    story_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("story.id", ondelete="CASCADE"), primary_key=True)
    connector_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("connector.id", ondelete="CASCADE"), nullable=False)
    enabled: Mapped[bool] = db.Column(db.Boolean, default=False, nullable=False)

    story: Mapped[Story] = relationship("Story", back_populates="misp_auto_update")

    @classmethod
    def get_story_ids(cls, connector_id: str | None = None) -> list[str]:
        query = db.select(cls.story_id)
        if connector_id is not None:
            query = query.where(cls.connector_id == connector_id)
        return list(db.session.execute(query).scalars().all())

    @classmethod
    def configure(cls, story: Story, data: dict[str, Any]) -> None:
        from core.model.connector import Connector

        connector = Connector.get(data.get("connector_id")) if data.get("connector_id") else None
        if not connector or str(connector.type.value).lower() != "misp_connector":
            raise ValueError("Select a MISP connector for auto-update")
        sync = story.misp_auto_update or cls()
        sync.story_id = story.id
        sync.connector_id = connector.id
        sync.enabled = bool(data.get("enabled"))
        story.misp_auto_update = sync

    def to_dict(self) -> dict[str, Any]:
        return {"connector_id": self.connector_id, "enabled": self.enabled}


class StoryNewsItemAttribute(BaseModel):
    __tablename__ = "story_news_item_attribute"

    story_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("story.id", ondelete="CASCADE"), primary_key=True)
    news_item_attribute_id: Mapped[str] = db.Column(
        db.String(UUID_STR_LENGTH), db.ForeignKey("news_item_attribute.id", ondelete="CASCADE"), primary_key=True
    )


class ReportItemStory(BaseModel):
    __tablename__ = "report_item_story"

    report_item_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("report_item.id", ondelete="CASCADE"), primary_key=True)
    story_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("story.id", ondelete="CASCADE"), primary_key=True)

    @classmethod
    def is_assigned(cls, story_id: str) -> bool:
        return db.session.query(db.exists().where(cls.story_id == story_id)).scalar()

    @classmethod
    def count(cls, story_id: str) -> int:
        return cls.get_filtered_count(db.select(cls).where(cls.story_id == story_id))


class StoryBookmark(BaseModel):
    __tablename__ = "story_bookmark"
    __table_args__ = (db.UniqueConstraint("user_id", "name", name="ux_story_bookmark_user_name"),)

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    name: Mapped[str] = db.Column(db.String(120), nullable=False)
    position: Mapped[int] = db.Column(db.Integer, default=0, nullable=False)
    created: Mapped[datetime] = db.Column(db.DateTime, default=BaseModel.utcnow, nullable=False)
    updated: Mapped[datetime] = db.Column(db.DateTime, default=BaseModel.utcnow, nullable=False)

    user_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True)
    user: Mapped["User"] = relationship("User")
    stories: Mapped[list["Story"]] = relationship(
        "Story",
        secondary="story_bookmark_story",
        cascade="save-update, merge",
        passive_deletes=True,
        single_parent=False,
        lazy="selectin",
        order_by=lambda: (Story.created.desc(), Story.title.desc()),
    )

    def __init__(self, name: str, user_id: str, bookmark_id: str | None = None, stories: list[str] | None = None, position: int = 0):
        self.id = self.normalize_uuid_id(bookmark_id)
        self.name = self._clean_name(name)
        self.position = position
        self.user_id = user_id
        self.created = self.utcnow()
        self.updated = self.created
        self.stories = Story.get_bulk(stories) if stories else []

    @staticmethod
    def _clean_name(raw_name: Any) -> str:
        if name := str(raw_name or "").strip():
            return name[:120]
        raise ValueError("Bookmark collection name is required")

    @staticmethod
    def _dedupe_ids(ids: list[str]) -> list[str]:
        return list(dict.fromkeys(item_id for item_id in ids if isinstance(item_id, str) and item_id))

    @classmethod
    def replace_story_after_ungroup(cls, source_story: Story, new_story_ids: list[str]) -> None:
        bookmarks = db.session.execute(db.select(cls).where(cls.stories.any(Story.id == source_story.id))).scalars().all()
        if not bookmarks:
            return

        new_stories = Story.get_bulk(new_story_ids)
        source_remains = bool(source_story.news_items)
        for bookmark in bookmarks:
            retained_stories = [story for story in bookmark.stories if story.id != source_story.id or source_remains]
            retained_story_ids = {story.id for story in retained_stories}
            bookmark.stories = [*retained_stories, *(story for story in new_stories if story.id not in retained_story_ids)]
            bookmark.touch()

    @classmethod
    def _next_position(cls, user_id: str) -> int:
        max_position = db.session.execute(db.select(func.max(cls.position)).where(cls.user_id == user_id)).scalar()
        return int(max_position if max_position is not None else -1) + 1

    @classmethod
    def get_for_user(cls, bookmark_id: str | None, user: User | None) -> "StoryBookmark | None":
        if user is None or not bookmark_id:
            return None
        return cls.get_first(db.select(cls).where(cls.id == bookmark_id, cls.user_id == user.id))

    @classmethod
    def bookmarked_story_ids(cls, story_ids: list[str], user: User) -> set[str]:
        if not story_ids:
            return set()
        return set(
            db.session.scalars(
                db.select(StoryBookmarkStory.story_id)
                .join(cls, cls.id == StoryBookmarkStory.bookmark_id)
                .where(cls.user_id == user.id, StoryBookmarkStory.story_id.in_(story_ids))
            )
        )

    @staticmethod
    def set_default(user: User, bookmark_id: str | None) -> None:
        user.profile = {**(user.profile or {}), "default_bookmark_id": bookmark_id}

    @classmethod
    def get_filter_query(cls, filter_args: dict[str, Any], user: User | None = None) -> Select:
        query = db.select(cls)
        if user:
            query = query.where(cls.user_id == user.id)
        if search := filter_args.get("search"):
            query = query.where(cls.name.ilike(f"%{search}%"))
        return query

    @classmethod
    def _add_sorting_to_query(cls, filter_args: dict[str, Any], query: Select) -> Select:
        sort = str(filter_args.get("sort") or filter_args.get("order") or "position_asc").lower()
        if sort == "name_asc":
            return query.order_by(db.asc(cls.name), db.asc(cls.position))
        if sort == "name_desc":
            return query.order_by(db.desc(cls.name), db.asc(cls.position))
        if sort == "position_desc":
            return query.order_by(db.desc(cls.position), db.asc(cls.name))
        return query.order_by(db.asc(cls.position), db.asc(cls.name))

    @classmethod
    def get_all_for_api(cls, filter_args: dict[str, Any] | None, user: User | None) -> tuple[dict[str, Any], int]:
        if user is None:
            return {"error": "User not found"}, 403
        filter_args = filter_args or {}
        base_query = cls.get_filter_query(filter_args, user)
        query = cls._add_sorting_to_query(filter_args, base_query)
        if filter_args.get("fetch_all") != "true":
            query = cls._add_paging_to_query(filter_args, query)
        bookmarks = cls.get_filtered(query) or []
        return {"items": [bookmark.to_dict() for bookmark in bookmarks], "total_count": cls.get_filtered_count(base_query)}, 200

    @classmethod
    def add(cls, data: dict[str, Any], user: User | None) -> tuple[dict[str, Any], int]:
        if user is None:
            return {"error": "User not found"}, 403
        try:
            bookmark = cls(name=cls._clean_name(data.get("name")), user_id=user.id, position=cls._next_position(user.id))
            db.session.add(bookmark)
            db.session.commit()
            return {"message": "Bookmark collection created", "id": bookmark.id, "bookmark": bookmark.to_detail_dict()}, 201
        except ValueError:
            db.session.rollback()
            return {"error": "Invalid bookmark collection data"}, 400
        except IntegrityError:
            db.session.rollback()
            return {"error": "A bookmark collection with this name already exists"}, 409
        except SQLAlchemyError:
            logger.exception("Failed to create story bookmark")
            db.session.rollback()
            return {"error": "Failed to create bookmark collection"}, 500

    @classmethod
    def update_for_api(cls, bookmark_id: str, data: dict[str, Any], user: User | None) -> tuple[dict[str, Any], int]:
        bookmark = cls.get_for_user(bookmark_id, user)
        if bookmark is None or user is None:
            return {"error": "Bookmark collection not found"}, 404
        try:
            if data.get("name") is not None:
                bookmark.name = cls._clean_name(data["name"])
            if data.get("is_default"):
                cls.set_default(user, bookmark.id)
            bookmark.touch()
            db.session.commit()
            return {"message": "Bookmark collection updated", "id": bookmark.id, "bookmark": bookmark.to_detail_dict()}, 200
        except ValueError:
            db.session.rollback()
            return {"error": "Invalid bookmark collection data"}, 400
        except IntegrityError:
            db.session.rollback()
            return {"error": "A bookmark collection with this name already exists"}, 409
        except SQLAlchemyError:
            logger.exception("Failed to update story bookmark %s", bookmark_id)
            db.session.rollback()
            return {"error": "Failed to update bookmark collection"}, 500

    @classmethod
    def reorder_for_api(cls, bookmark_ids: list[str], user: User | None) -> tuple[dict[str, Any], int]:
        if user is None:
            return {"error": "User not found"}, 403
        normalized_ids = cls._dedupe_ids(bookmark_ids)
        if not normalized_ids or len(normalized_ids) != len(bookmark_ids):
            return {"error": "Bookmark ids must be unique"}, 400

        bookmarks = cls.get_filtered(db.select(cls).where(cls.user_id == user.id)) or []
        bookmarks_by_id = {bookmark.id: bookmark for bookmark in bookmarks if bookmark.id}
        if missing_ids := set(normalized_ids) - set(bookmarks_by_id):
            return {"error": f"Bookmark collection not found: {min(missing_ids)}"}, 404

        ordered_bookmarks = [bookmarks_by_id[bookmark_id] for bookmark_id in normalized_ids]
        remaining_bookmarks = sorted(
            (bookmark for bookmark in bookmarks if bookmark.id not in normalized_ids),
            key=lambda bookmark: (bookmark.position, bookmark.name),
        )
        for position, bookmark in enumerate([*ordered_bookmarks, *remaining_bookmarks]):
            bookmark.position = position
        db.session.commit()
        return {"message": "Bookmark order updated"}, 200

    @classmethod
    def delete_for_api(cls, bookmark_id: str, user: User | None) -> tuple[dict[str, Any], int]:
        bookmark = cls.get_for_user(bookmark_id, user)
        if bookmark is None or user is None:
            return {"error": "Bookmark collection not found"}, 404
        if user.profile.get("default_bookmark_id") == bookmark.id:
            cls.set_default(user, None)
        db.session.delete(bookmark)
        db.session.commit()
        return {"message": "Bookmark collection deleted"}, 200

    @classmethod
    def get_for_api(cls, item_id: str, user: User | None = None) -> tuple[dict[str, Any], int]:
        if user is None:
            return {"error": "Bookmark collection not found"}, 404
        if bookmark := cls.get_for_user(item_id, user):
            story_ids = [story.id for story in bookmark.stories if story and story.id]
            stories_by_id = cls._get_accessible_stories_by_id(story_ids, user)
            visible_stories = [stories_by_id[story_id] for story_id in story_ids if story_id in stories_by_id]

            return bookmark.to_detail_dict(stories=visible_stories, user=user), 200
        return {"error": "Bookmark collection not found"}, 404

    @classmethod
    def _get_accessible_stories_by_id(cls, story_ids: list[str], user: User) -> dict[str, Story]:
        if not story_ids:
            return {}
        query = Story.visible_query(user, Story.get_filter_query({"story_ids": story_ids}))
        return {story.id: story for story in db.session.execute(query).scalars().all()}

    @classmethod
    def _get_accessible_stories(cls, story_ids: list[str], user: User) -> list[Story] | None:
        stories_by_id = cls._get_accessible_stories_by_id(story_ids, user)
        if set(story_ids) - set(stories_by_id):
            return None
        return [stories_by_id[story_id] for story_id in story_ids]

    @classmethod
    def add_stories(cls, bookmark_id: str, story_ids: list[str], user: User | None) -> tuple[dict[str, Any], int]:
        if user is None:
            return {"error": "User not found"}, 403
        bookmark = cls.get_for_user(bookmark_id, user)
        if bookmark is None:
            return {"error": "Bookmark collection not found"}, 404
        normalized_story_ids = cls._dedupe_ids(story_ids)
        if not normalized_story_ids:
            return {"error": "No story ids provided"}, 400
        stories = cls._get_accessible_stories(normalized_story_ids, user)
        if stories is None:
            return {"error": "One of the provided stories was not found"}, 404

        existing_story_ids = {story.id for story in bookmark.stories}
        added = 0
        for story in stories:
            if story.id in existing_story_ids:
                continue
            bookmark.stories.append(story)
            existing_story_ids.add(story.id)
            added += 1
        bookmark.touch()
        db.session.commit()
        return {"message": f"{added} stories bookmarked", "added": added, "story_count": len(bookmark.stories)}, 200

    @classmethod
    def quick_save(cls, story_ids: list[str], user: User) -> tuple[dict[str, Any], int]:
        stories = cls._get_accessible_stories(cls._dedupe_ids(story_ids), user)
        if not stories:
            return {"error": "One of the provided stories was not found"}, 404
        try:
            # Serialize automatic default creation across this user's concurrent quick saves.
            db.session.execute(
                db.select(User).where(User.id == user.id).with_for_update().execution_options(populate_existing=True)
            ).scalar_one()
            bookmark = cls.get_for_user(user.profile.get("default_bookmark_id"), user)
            if bookmark is None:
                bookmark = cls.get_first(db.select(cls).where(cls.user_id == user.id, cls.name == "Bookmarks"))
                if bookmark is None:
                    bookmark = cls(name="Bookmarks", user_id=user.id, position=cls._next_position(user.id))
                    db.session.add(bookmark)
                cls.set_default(user, bookmark.id)
            existing_ids = {item.id for item in bookmark.stories}
            added_ids = [item.id for item in stories if item.id not in existing_ids]
            bookmark.stories.extend(item for item in stories if item.id not in existing_ids)
            bookmark.touch()
            db.session.commit()
            return {"message": "Story bookmarked", "bookmark": bookmark.to_dict(), "added_story_ids": added_ids}, 200
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Failed to quick-save stories")
            return {"error": "Unable to save bookmark. Please try again."}, 500

    @classmethod
    def update_memberships(cls, data: dict[str, Any], user: User) -> tuple[dict[str, Any], int]:
        story_ids = cls._dedupe_ids(data["story_ids"])
        stories = cls._get_accessible_stories(story_ids, user)
        if not stories:
            return {"error": "One of the provided stories was not found"}, 404
        add_ids = set(data["bookmark_ids"])
        remove_ids = set(data["remove_bookmark_ids"])
        default_id = data.get("default_bookmark_id")
        if add_ids & remove_ids:
            return {"error": "A collection cannot be added and removed together"}, 400
        requested_ids = add_ids | remove_ids | ({default_id} if default_id else set())
        bookmarks = list(db.session.scalars(db.select(cls).where(cls.user_id == user.id, cls.id.in_(requested_ids))))
        if requested_ids - {item.id for item in bookmarks}:
            return {"error": "Bookmark collection not found"}, 404
        try:
            if name := data["new_collection_name"].strip():
                bookmark = cls(name=name, user_id=user.id, position=cls._next_position(user.id))
                db.session.add(bookmark)
                bookmarks.append(bookmark)
                add_ids.add(bookmark.id)
            for bookmark in bookmarks:
                if bookmark.id in add_ids:
                    existing_ids = {item.id for item in bookmark.stories}
                    bookmark.stories.extend(item for item in stories if item.id not in existing_ids)
                    bookmark.touch()
                elif bookmark.id in remove_ids:
                    bookmark.stories = [item for item in bookmark.stories if item.id not in story_ids]
                    bookmark.touch()
            if default_id:
                cls.set_default(user, default_id)
            db.session.commit()
            return {"message": "Bookmark collections updated"}, 200
        except IntegrityError:
            db.session.rollback()
            return {"error": "A bookmark collection with this name already exists"}, 409
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Failed to update bookmark memberships")
            return {"error": "Unable to update bookmarks. Please try again."}, 500

    @classmethod
    def remove_stories(cls, bookmark_id: str, story_ids: list[str], user: User | None) -> tuple[dict[str, Any], int]:
        if user is None:
            return {"error": "User not found"}, 403
        bookmark = cls.get_for_user(bookmark_id, user)
        if bookmark is None:
            return {"error": "Bookmark collection not found"}, 404
        normalized_story_ids = set(cls._dedupe_ids(story_ids))
        if not normalized_story_ids:
            return {"error": "No story ids provided"}, 400

        remaining_stories = []
        removed = 0
        for story in bookmark.stories:
            if story.id in normalized_story_ids:
                removed += 1
                continue
            remaining_stories.append(story)
        bookmark.stories = remaining_stories
        bookmark.touch()
        db.session.commit()
        return {
            "message": f"{removed} stories removed from bookmark collection",
            "removed": removed,
            "story_count": len(bookmark.stories),
        }, 200

    def touch(self) -> None:
        self.updated = self.utcnow()

    def to_dict(self, stories: list[Story] | None = None) -> dict[str, Any]:
        data = super().to_dict()
        stories = self.stories if stories is None else stories
        data["story_count"] = len(stories)
        data["story_ids"] = [story.id for story in stories if story and story.id]
        data["is_default"] = (self.user.profile or {}).get("default_bookmark_id") == self.id
        return data

    def to_detail_dict(self, stories: list[Story] | None = None, user: User | None = None) -> dict[str, Any]:
        stories = stories if stories is not None else self.stories
        data = self.to_dict(stories=stories)
        bookmarked_ids = self.bookmarked_story_ids([story.id for story in stories if story and story.id], user) if user else set()
        data["stories"] = [story.to_dict(user=user, bookmarked=story.id in bookmarked_ids) for story in stories if story]
        return data


class StoryBookmarkStory(BaseModel):
    __tablename__ = "story_bookmark_story"

    bookmark_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("story_bookmark.id", ondelete="CASCADE"), primary_key=True)
    story_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("story.id", ondelete="CASCADE"), primary_key=True)
    __table_args__ = (db.UniqueConstraint("bookmark_id", "story_id", name="ux_story_bookmark_story"),)
