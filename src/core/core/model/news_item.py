import hashlib
import json
import unicodedata
from collections.abc import Sequence
from datetime import datetime, timedelta
from itertools import batched
from typing import TYPE_CHECKING, Any, cast

import fuzzbite
from models.assess import NewsItem as AssessNewsItem
from models.assess import Story as AssessStory
from models.assess import validate_bcp47
from pydantic import ValidationError
from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, joinedload, relationship, selectinload
from sqlalchemy.sql import Select

from core.log import logger
from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel
from core.model.news_item_attribute import NewsItemAttribute
from core.model.news_item_tag import NewsItemTag
from core.model.osint_source import OSINTSource
from core.model.role import TLPLevel
from core.model.role_based_access import ItemType, RoleBasedAccess
from core.model.settings import Settings
from core.model.user import User
from core.service.role_based_access import RBACQuery, RoleBasedAccessService


if TYPE_CHECKING:
    from core.model.story import Story


class NewsItem(BaseModel):
    __tablename__ = "news_item"
    __table_args__ = (
        db.Index("ix_news_item_source_collected", "osint_source_id", "collected"),
        db.Index("ix_news_item_source_story", "osint_source_id", "story_id").ddl_if(dialect="postgresql"),
    )

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    hash: Mapped[str] = db.Column(db.String(), index=True, unique=True, nullable=False)
    fuzzy_hash: Mapped[str | None] = db.Column(db.String(), nullable=True)

    title: Mapped[str] = db.Column(db.String())
    review: Mapped[str] = db.Column(db.String())
    author: Mapped[str] = db.Column(db.String())
    source: Mapped[str] = db.Column(db.String())
    link: Mapped[str] = db.Column(db.String())
    language: Mapped[str] = db.Column(db.String())
    content: Mapped[str] = db.Column(db.String())
    collected: Mapped[datetime] = db.Column(
        db.DateTime,
        default=BaseModel.utcnow,
    )
    last_change: Mapped[str] = db.Column(db.String())
    published: Mapped[datetime] = db.Column(
        db.DateTime,
        default=BaseModel.utcnow,
    )
    updated: Mapped[datetime] = db.Column(
        db.DateTime,
        default=BaseModel.utcnow,
        onupdate=BaseModel.utcnow,
    )
    attributes: Mapped[list["NewsItemAttribute"]] = relationship(
        "NewsItemAttribute", secondary="news_item_news_item_attribute", cascade="all, delete"
    )
    tags: Mapped[list["NewsItemTag"]] = relationship("NewsItemTag", back_populates="news_item", cascade="all, delete")

    osint_source_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("osint_source.id"), nullable=True, index=True)
    osint_source: Mapped["OSINTSource | None"] = relationship("OSINTSource", back_populates="news_items")

    story_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("story.id", ondelete="SET NULL"), nullable=True, index=True)
    story: Mapped["Story | None"] = relationship("Story", back_populates="news_items")

    def __init__(
        self,
        title: str = "",
        source: str = "",
        content: str = "",
        osint_source_id: str = "manual",
        review: str = "",
        author: str = "",
        link: str = "",
        language: str = "",
        hash: str | None = None,
        attributes=None,
        id=None,
        last_change="external",
        published: datetime | str | None = None,
        collected: datetime | str | None = None,
        story_id: str = "",
        tags: list | dict | None = None,
    ):
        normalized_published = self.get_date_field(published)
        normalized_collected = self.get_date_field(collected)
        normalized_id = self.normalize_uuid_id(id)

        payload = AssessNewsItem.from_input(
            {
                "title": title,
                "source": source,
                "content": content,
                "osint_source_id": osint_source_id,
                "review": review,
                "author": author,
                "link": link,
                "language": language,
                "hash": hash,
                "id": normalized_id,
                "attributes": attributes,
                "last_change": last_change,
                "published": normalized_published,
                "collected": normalized_collected,
                "story_id": story_id,
                "tags": tags,
            }
        )

        self.id = payload.id or normalized_id
        self.title = payload.title or ""
        self.review = payload.review or ""
        self.content = payload.content or ""
        self.fuzzy_hash = self.get_fuzzy_hash(self.content)
        with db.session.no_autoflush:
            if osint_source := OSINTSource.get(payload.osint_source_id):
                self.osint_source = osint_source
            else:
                logger.warning(f"OSINT Source {payload.osint_source_id} not found. Setting osint_source_id to manual.")
                self.osint_source = OSINTSource.get_manual()
        self.source = payload.source or ""
        self.link = payload.link or ""
        self.author = payload.author or ""
        self.language = payload.language or ""
        self.last_change = payload.last_change or last_change
        self.hash = payload.hash or self.get_hash(title=self.title, link=self.link, content=self.content)
        self.collected = payload.collected or normalized_collected
        self.published = payload.published or normalized_published
        self.story_id = payload.story_id or story_id
        self.attributes = NewsItemAttribute.load_multiple(
            [attribute for attribute in payload.attributes or [] if isinstance(attribute, dict)]
        )
        self.tags = list(NewsItemTag.parse_tags(payload.tags or {}).values())

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "NewsItem":
        return cls.from_payload(AssessNewsItem.from_input(data))

    @classmethod
    def _sanitize_import_payload(cls, payload: AssessNewsItem) -> dict[str, Any]:
        return payload.to_core_dict()

    @classmethod
    def from_payload(cls, payload: AssessNewsItem) -> "NewsItem":
        return cls(**cls._sanitize_import_payload(payload))

    @staticmethod
    def get_date_field(date_field: str | datetime | None) -> datetime:
        return AssessNewsItem.normalize_datetime(date_field, default_to_now=True) or BaseModel.utcnow()

    @classmethod
    def get_hash(cls, title: str = "", link: str = "", content: str = "") -> str:
        if not title and not link and not content:
            raise ValueError("At least one of the following parameters must be provided: title, link, content")
        combined_str = f"{title}{link}" or content
        digest = hashlib.sha256(combined_str.encode()).hexdigest()
        return digest if title or link else f"content:{digest}"

    @classmethod
    def identical(cls, hash) -> bool:
        return db.session.execute(db.select(db.exists().where(cls.hash == hash))).scalar_one()

    @staticmethod
    def normalized_content(content: str | None) -> str:
        return " ".join(unicodedata.normalize("NFC", content or "").split())

    @staticmethod
    def get_fuzzy_hash(content: str | None) -> str | None:
        body = NewsItem.normalized_content(content).encode("utf-8")
        return fuzzbite.hash(body) if len(body) >= 256 else None

    @classmethod
    def find_collection_match(cls, payload: AssessNewsItem) -> tuple[str, str, int] | None:
        if not (fingerprint := cls.get_fuzzy_hash(payload.content)):
            return None

        now = cls.utcnow()
        settings = Settings.get_settings()
        threshold = settings["collection_group_threshold"]
        query = select(cls.id, cls.story_id, cls.fuzzy_hash).where(
            cls.osint_source_id == payload.osint_source_id,
            cls.collected >= now - timedelta(days=settings["collection_lookback_days"]),
            cls.collected <= now,
            cls.fuzzy_hash.is_not(None),
            cls.story_id.is_not(None),
        )
        best = None
        ambiguous = False
        with db.session.execute(query.execution_options(yield_per=500)) as candidates:
            for batch in candidates.partitions():
                for item_id, story_id, candidate_hash in batch:
                    score = fuzzbite.compare(fingerprint, cast(str, candidate_hash))
                    if score < threshold:
                        continue
                    if best is None or score > best[2]:
                        best = (item_id, story_id, score)
                        ambiguous = False
                    elif score == best[2]:
                        ambiguous |= story_id != best[1]
                        if item_id < best[0]:
                            best = (item_id, story_id, score)
        return None if ambiguous else best

    @classmethod
    def find_by_hash(cls, hash):
        return cls.get_filtered(db.select(cls).where(cls.hash == hash))

    @classmethod
    def get_by_hash(cls, hash: str | None) -> "NewsItem | None":
        if not hash:
            return None
        return cls.get_first(db.select(cls).where(cls.hash == hash))

    @classmethod
    def get_by_payload_identity(cls, payload: AssessNewsItem) -> "NewsItem | None":
        # Collection hashes are source-scoped, so explicit submissions also match by fields.
        query = db.select(cls).where(cls.link == (payload.link or ""))
        if payload.title:
            query = query.where(cls.title == payload.title)
        elif not payload.link:
            query = query.where(cls.content == (payload.content or ""))
        return cls.get_by_hash(payload.hash) or cls.get_first(query.order_by(cls.id).limit(1))

    @classmethod
    def import_identity_matches_bulk(
        cls, items: Sequence[AssessNewsItem], load_clearance: bool = False
    ) -> list[tuple["NewsItem | None", "NewsItem | None", bool]]:
        """Resolve submitted IDs and content identities in bounded SQL batches, in payload order."""
        matches: list[tuple[NewsItem | None, NewsItem | None, bool]] = []
        # At most four bound values per entry, including a (title, link) pair.
        for batch in batched(items, 200):
            keys = ImportIdentityIndex[NewsItem]()
            query = select(cls).where(
                db.or_(
                    cls.id.in_({item.import_id for item in batch if item.id}),
                    cls.hash.in_({item.hash for item in batch}),
                    tuple_(cls.title, cls.link).in_({(item.title, item.link or "") for item in batch if item.title}),
                    cls.link.in_({item.link for item in batch if not item.title and item.link}),
                    db.and_(cls.link == "", cls.content.in_({item.content for item in batch if not item.title and not item.link})),
                )
            )
            if load_clearance:
                query = query.options(joinedload(cls.osint_source), selectinload(cls.attributes))
            for row in db.session.scalars(query.order_by(cls.id).execution_options(populate_existing=True)):
                keys.add(row)
            for item in batch:
                by_id = keys.ids.get(item_id) if (item_id := item.import_id) else None
                by_content, multiple = keys.content_match(item)
                if (
                    by_id is not None
                    and by_id.title == (item.title or "")
                    and by_id.link == (item.link or "")
                    and (item.title or item.link or by_id.content == (item.content or ""))
                ):
                    by_content = by_id
                matches.append((by_id, by_content, multiple))
        return matches

    @classmethod
    def get_source_distribution(cls, total: int, user: User | None = None) -> list[dict[str, Any]]:
        """Return the top sources and an Other entry, with shares of all news items."""
        if total == 0:
            return []

        item_count = db.func.count(cls.id)
        source_name = db.func.coalesce(OSINTSource.name, "Unknown source")
        limit = user.get_profile().dashboard.source_distribution_limit if user else 3
        if limit == 0:
            return []
        query = (
            select(source_name, item_count)
            .select_from(cls)
            .outerjoin(OSINTSource, cls.osint_source_id == OSINTSource.id)
            .group_by(source_name)
            .order_by(item_count.desc(), source_name)
            .limit(min(limit, total))
        )
        counts = db.session.execute(query).all()

        def share(name: str, count: int) -> dict[str, Any]:
            return {"name": name, "count": count, "percentage": round(count * 100 / total, 1)}

        distribution = [share(name, count) for name, count in counts]
        other_count = total - sum(count for _, count in counts)
        if other_count > 0:
            distribution.append(share("Other", other_count))
        return distribution

    @classmethod
    def latest_collected(cls) -> str | None:
        if news_item := cls.get_first(db.select(cls).order_by(db.desc(cls.collected)).limit(1)):
            return cls.serialize_datetime(news_item.collected)
        return None

    def has_attribute(self, key) -> bool:
        return any(attribute.key == key for attribute in self.attributes)

    def has_attribute_key(self, key) -> bool:
        return any(attribute.key == key for attribute in self.attributes)

    @classmethod
    def get_for_api(cls, item_id: str, user: User | None = None) -> tuple[dict[str, Any], int]:
        logger.debug(f"Getting {cls.__name__} {item_id}")
        if item := cls.get(item_id):
            if user and (
                not item.allowed_with_acl(user, require_write_access=False)
                or item.tlp_level.value not in user.get_highest_tlp().get_accessible_levels()
                or (item.story and not item.story.allowed_to_read(user))
            ):
                return {"error": "User does not have access to this news item"}, 403
            return item.to_detail_dict(), 200
        return {"error": f"{cls.__name__} not found"}, 404

    def to_detail_dict(self) -> dict[str, Any]:
        data = self.to_dict()
        if self.osint_source and self.osint_source.key:
            data["osint_source_key"] = self.osint_source.key
        if attributes := self.attributes:
            data["attributes"] = [attribute.to_small_dict() for attribute in attributes]
        return data

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data.pop("fuzzy_hash", None)
        data["tags"] = [tag.to_dict() for tag in self.tags]
        data["attributes"] = [attribute.to_small_dict() for attribute in self.attributes]
        data["tlp_level"] = self.tlp_level.value
        return data

    def get_sentiment(self) -> str:
        return next((attr.value for attr in self.attributes if attr.key == "sentiment_category"), "")

    def get_classification(self) -> str:
        return next((attr.value for attr in self.attributes if attr.key == "classification"), "none")

    def upsert(self):
        """Insert a NewsItem into the database or skip if hash exists."""
        insert_stmt = pg_insert(NewsItem) if db.engine.dialect.name == "postgresql" else sqlite_insert(NewsItem)

        stmt = insert_stmt.values(self.to_upsert_dict()).on_conflict_do_nothing(index_elements=["hash"]).returning(NewsItem)

        result = db.session.execute(stmt)
        return result.scalar_one()

    @classmethod
    def upsert_from_dict(cls, news_item: dict) -> "NewsItem":
        item = cls.from_dict(news_item)
        return item.upsert()

    @classmethod
    def upsert_multiple(cls, news_items: Sequence["NewsItem | None"]) -> list["NewsItem"]:
        updated_news_items = []
        for news_item in news_items:
            if news_item is not None:
                news_item.upsert()
                updated_news_items.append(news_item)
        return updated_news_items

    @classmethod
    def delete_all(cls) -> tuple[dict[str, Any], int]:
        from core.model.news_item_tag import NewsItemTag, NewsItemTagCluster

        db.session.execute(db.delete(NewsItemTagCluster))
        db.session.execute(db.delete(NewsItemTag))
        db.session.execute(db.delete(cls))
        db.session.commit()
        logger.debug(f"All {cls.__name__} deleted")
        return {"message": f"All {cls.__name__} deleted"}, 200

    def to_upsert_dict(self) -> dict[str, Any]:
        table = getattr(self, "__table__", None)
        if table is None:
            return {}
        return {c.name: getattr(self, c.name) for c in table.columns}

    def _update_status(self, change: str = "internal"):
        self.last_change = change
        if self.story:
            self.story.update_status(change=change)

    @staticmethod
    def _normalize_language(lang: Any) -> str:
        return validate_bcp47(lang) or ""

    @classmethod
    def update_news_item_lang(cls, news_item_id, lang, actor: str | None = None):
        from core.model.story import Story

        news_item = cls.get(news_item_id)
        if news_item is None:
            return {"error": "Invalid news item id"}, 400
        try:
            language = cls._normalize_language(lang)
        except (TypeError, ValueError):
            return {"error": "Invalid news item data: Invalid BCP 47 language tag"}, 400
        owner_id = news_item.story_id
        if owner_id:
            Story.lock_for_update([owner_id])
        query = select(cls).where(cls.id == news_item_id, cls.story_id == owner_id).with_for_update()
        news_item = db.session.scalar(query.execution_options(populate_existing=True))
        if news_item is None:
            db.session.rollback()
            return {"error": "Article ownership changed. Retry the language update."}, 409
        news_item.language = language
        news_item._update_status(actor or "internal")
        if story := news_item.story:
            story.record_revision(note="update_news_item_lang")
        db.session.commit()
        return {"message": "Language updated"}, 200

    @classmethod
    def update_attributes(cls, news_item_id, attributes, actor: str | None = None) -> tuple[dict, int]:
        news_item = cls.get(news_item_id)
        if news_item is None:
            return {"error": "Invalid news item id"}, 400

        if isinstance(attributes, dict):
            attributes = attributes.get("attributes", attributes)

        try:
            attributes = NewsItemAttribute.load_multiple(attributes)
        except ValueError:
            return {"error": "Invalid attributes"}, 400
        if attributes is None:
            return {"error": "Invalid attributes"}, 400

        for attribute in attributes:
            news_item.upsert_attribute(attribute)
        news_item._update_status(actor or "internal")
        if story := news_item.story:
            story.record_revision(note="update_news_item_attributes")
        db.session.commit()
        return {"message": "News item attributes updated"}, 200

    def add_attribute(self, attribute: NewsItemAttribute) -> None:
        if not self.has_attribute(attribute.key):
            self.attributes.append(attribute)

    def find_attribute_by_key(self, key: str) -> NewsItemAttribute | None:
        return next((attribute for attribute in self.attributes if attribute.key == key), None)

    def replace_attribute_values(self, attributes: list) -> None:
        incoming = NewsItemAttribute.parse_attributes(attributes)
        self.attributes[:] = [attribute for attribute in self.attributes if attribute.key in incoming]
        for attribute in incoming.values():
            self.upsert_attribute(attribute)

    def upsert_attribute(self, attribute: NewsItemAttribute) -> None:
        if existing_attribute := self.find_attribute_by_key(attribute.key):
            existing_attribute.value = attribute.value
        else:
            self.attributes.append(attribute)

    def get_tags_to_remove(self, tags: dict[str, NewsItemTag]) -> set[str]:
        incoming_tag_names = set(tags.keys())
        existing_tag_names = {tag.name for tag in self.tags}
        return existing_tag_names - incoming_tag_names

    def set_tags(
        self,
        incoming_tags: list | dict,
        user: User | None = None,
        actor: str | None = None,
        replace: bool = True,
        update_story: bool = True,
        commit: bool = True,
    ) -> tuple[dict, int]:
        try:
            return self._update_tags(
                incoming_tags,
                user=user,
                actor=actor,
                replace=replace,
                update_story=update_story,
                commit=commit,
            )
        except Exception:
            logger.exception("Update News Item Tags Failed")
            db.session.rollback()
            return {"error": "Update News Item Tags Failed"}, 500

    def _update_tags(
        self,
        incoming_tags: list | dict,
        user: User | None = None,
        actor: str | None = None,
        replace: bool = True,
        update_story: bool = True,
        commit: bool = True,
    ) -> tuple[dict, int]:
        try:
            parsed_tags = NewsItemTag.parse_tags(incoming_tags)
        except (TypeError, ValueError):
            return {"error": "Invalid tags"}, 400

        if incoming_tags and not parsed_tags:
            return {"error": "No valid tags provided"}, 400

        summary_keys = self.get_tag_summary_keys()
        for tag in parsed_tags.values():
            summary_keys.update(NewsItemTag.get_summary_keys_for_tag_types(tag.name, tag.tag_type))

        if not parsed_tags:
            if replace:
                self.remove_tags({tag.name for tag in self.tags})
            else:
                return {"error": "No valid tags provided"}, 400
        else:
            self.patch_tags(parsed_tags)
            if replace:
                self.remove_tags(self.get_tags_to_remove(parsed_tags))

        if update_story and (story := self.story):
            from core.model.story import Story

            actor = Story.resolve_actor(user=user, actor=actor)
            story.update_status(change=actor)
            story.record_revision(user or Story.user_for_actor(actor), note="set_news_item_tags")

        db.session.flush()
        self.refresh_tag_summaries(summary_keys)
        if commit:
            db.session.commit()
        return {"message": "News item tags updated"}, 200

    def get_tag_summary_keys(self) -> set[tuple[str, str]]:
        summary_keys = set()
        for tag in self.tags:
            summary_keys.update(NewsItemTag.get_summary_keys_for_tag_types(tag.name, tag.tag_type))
        return summary_keys

    def refresh_tag_summaries(self, summary_keys: set[tuple[str, str]]) -> None:
        from core.model.news_item_tag import NewsItemTagCluster

        if summary_keys:
            NewsItemTagCluster.refresh_for_keys(summary_keys)

    def patch_tags(self, tags: dict[str, NewsItemTag]):
        for tag in tags.values():
            self.upsert_tag(tag)

    def remove_tags(self, keys: set[str]):
        for key in keys:
            if tag := self.find_tag_by_name(key):
                self.tags.remove(tag)
                db.session.delete(tag)

    def upsert_tag(self, tag: NewsItemTag) -> None:
        if existing_tag := self.find_tag_by_name(tag.name):
            existing_tag.tag_type = tag.tag_type
        else:
            self.tags.append(tag)

    def find_tag_by_name(self, name: str) -> NewsItemTag | None:
        return next((tag for tag in self.tags if tag.name == name), None)

    @property
    def tlp_level(self) -> TLPLevel:
        source_tlp = (
            self.osint_source.tlp_level
            if self.osint_source
            else TLPLevel(Settings.get_settings().get("default_tlp_level", TLPLevel.CLEAR.value))
        )
        overrides = [attr.tlp_level for attr in self.attributes if attr.key == "TLP" and attr.value]
        return TLPLevel.get_most_restrictive_tlp(overrides) if overrides else source_tlp

    @staticmethod
    def collection_hash(source_id: str, title: str | None, link: str | None, content: str | None) -> str:
        identity = [source_id, link] if link else [source_id, title, content]
        return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()

    def apply_resolution(self, payload: AssessNewsItem) -> tuple[dict, int]:
        fields = payload.model_fields_set
        previous_text = (self.title, self.link, self.content)
        for name in ("title", "review", "author", "link", "content", "language", "source"):
            if name in fields:
                setattr(self, name, getattr(payload, name) or "")
        source = OSINTSource.get(payload.osint_source_id) or OSINTSource.get_manual()
        if previous_text != (self.title, self.link, self.content) or self.osint_source_id != source.id:
            if self.hash == self.get_hash(*previous_text):
                self.hash = self.get_hash(self.title, self.link, self.content)
            # For collected articles, an analyst's display edits retain the collector's original lookup key.
            elif self.osint_source_id != source.id or self.link != previous_text[1]:
                self.hash = self.collection_hash(source.id, self.title, self.link, self.content)
        self.osint_source = source
        if "content" in fields:
            self.fuzzy_hash = self.get_fuzzy_hash(self.content)
        if payload.published:
            self.published = payload.published
        if payload.collected:
            self.collected = payload.collected
        if "attributes" in fields:
            self.replace_attribute_values(payload.attributes or [])
        if "tags" in fields:
            return self._update_tags(payload.tags or [], update_story=False, commit=False)
        return {"id": self.id}, 200

    def update_item(self, data, actor: str | None = None) -> tuple[dict, int]:
        if not self.osint_source or self.osint_source.key != "manual":
            return {"error": "Only manual news items can be updated"}, 400

        try:
            payload = AssessNewsItem.from_input(self.to_detail_dict() | data | {"osint_source_id": self.osint_source_id})
        except ValidationError as exc:
            return AssessNewsItem.validation_error_response(exc, prefix="Invalid news item data"), 400

        if (duplicate_item := self.get_by_payload_identity(payload)) and duplicate_item.id != self.id:
            return {
                "error": "Identical news item found. Skipping...",
                "conflicting_news_item_id": duplicate_item.id,
                "story_id": duplicate_item.story_id,
            }, 409

        self.title = payload.title or ""
        self.review = payload.review or ""
        self.author = payload.author or ""
        self.link = payload.link or ""
        self.content = payload.content or ""
        self.fuzzy_hash = self.get_fuzzy_hash(self.content)
        self.language = payload.language or ""
        self.published = payload.published or self.published
        self.hash = payload.hash or self.hash

        if "attributes" in data:
            self.replace_attribute_values(payload.attributes or [])
        self._update_status(actor or "internal")

        self.updated = self.utcnow()

        return {"message": "News item updated", "id": self.id}, 200

    @classmethod
    def get_filter_query(cls, filter_args: dict) -> Select:
        query = db.select(cls).distinct()
        query = query.join(OSINTSource, OSINTSource.id == cls.osint_source_id)

        if search := filter_args.get("search"):
            query = query.filter(
                db.or_(
                    cls.content.ilike(f"%{search}%"),
                    cls.review.ilike(f"%{search}%"),
                    cls.title.ilike(f"%{search}%"),
                )
            )

        if "range" in filter_args and filter_args["range"].upper() != "ALL":
            filter_range = filter_args["range"].upper()
            date_limit = cls.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)

            if filter_range == "DAY":
                date_limit -= timedelta(days=1)

            if filter_range == "WEEK":
                date_limit -= timedelta(days=date_limit.weekday())

            elif filter_range == "MONTH":
                date_limit = date_limit.replace(day=1)

            query = query.filter(cls.published >= date_limit)

        if "sort" in filter_args:
            if filter_args["sort"] == "DATE_DESC":
                query = query.order_by(db.desc(cls.published))

            elif filter_args["sort"] == "DATE_ASC":
                query = query.order_by(db.asc(cls.published))

        if timefrom := filter_args.get("timefrom"):
            normalized_timefrom = AssessStory.model_validate({"created": timefrom}).created
            query = query.filter(cls.published >= normalized_timefrom)

        if timeto := filter_args.get("timeto"):
            normalized_timeto = AssessStory.model_validate({"created": timeto}).created
            query = query.filter(cls.published <= normalized_timeto)

        offset = filter_args.get("offset", 0)
        limit = filter_args.get("limit", 20)
        return query.offset(offset).limit(limit)

    def allowed_with_acl(self, user: User, require_write_access: bool) -> bool:
        if not RoleBasedAccess.is_enabled():
            return True

        query = RBACQuery(
            user=user,
            resource_id=self.osint_source_id,
            resource_type=ItemType.OSINT_SOURCE,
            require_write_access=require_write_access,
        )

        access = RoleBasedAccessService.user_has_access_to_resource(query)
        if not access:
            logger.warning(f"User {user.id} has no access to resource {self.osint_source_id}")
        return access

    @classmethod
    def get_filter_query_with_acl(cls, filter_args: dict, user: User) -> Select:
        query = cls.get_filter_query(filter_args)
        rbac = RBACQuery(user=user, resource_type=ItemType.OSINT_SOURCE)
        return RoleBasedAccessService.filter_query_with_acl(query, rbac)

    @classmethod
    def delete_imported_items(cls, items: Sequence["NewsItem"]) -> None:
        keys = {key for item in items for key in item.get_tag_summary_keys()}
        for item in items:
            item.delete_item()
        db.session.flush()
        if keys:
            from core.model.news_item_tag import NewsItemTagCluster

            NewsItemTagCluster.refresh_for_keys(keys)

    def delete_item(self):
        db.session.delete(self)


class ImportIdentityIndex[Article: (NewsItem, AssessNewsItem)]:
    """Match normalized payloads to stored or newly offered articles, in insertion order."""

    def __init__(self):
        self.ids: dict[str, Article] = {}
        self.hashes: dict[str, Article] = {}
        self.fields: dict[tuple[str, ...], Article] = {}
        self.multiple: set[tuple[str, ...]] = set()

    def add(self, item: Article) -> None:
        # New rows persist an omitted link as an empty string. Preserve SQL NULL semantics for existing rows.
        if isinstance(item, AssessNewsItem):
            item_id, link = item.import_id, item.link or ""
        else:
            item_id, link = item.id, item.link
        if item_id:
            self.ids[item_id] = item
        if item.hash:
            self.hashes.setdefault(item.hash, item)
        fields: list[tuple[str, ...]] = []
        if item.title and link is not None:
            fields.append(("title", item.title, link))
        if link:
            fields.append(("link", link))
        elif link == "" and item.content is not None:
            fields.append(("content", item.content))
        for key in fields:
            if key in self.fields:
                self.multiple.add(key)
            else:
                self.fields[key] = item

    def content_match(self, item: AssessNewsItem) -> tuple[Article | None, bool]:
        if item.title:
            key = ("title", item.title, item.link or "")
        elif item.link:
            key = ("link", item.link)
        else:
            key = ("content", item.content or "")
        by_hash = self.hashes.get(item.hash) if item.hash else None
        by_fields = self.fields.get(key)
        # Deleting the preferred hash match may uncover a different row on the next field lookup.
        multiple = key in self.multiple or (by_hash is not None and by_fields is not None and by_hash is not by_fields)
        return by_hash or by_fields, multiple


class NewsItemNewsItemAttribute(BaseModel):
    news_item_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("news_item.id", ondelete="CASCADE"), primary_key=True)
    news_item_attribute_id: Mapped[str] = db.Column(
        db.String(UUID_STR_LENGTH), db.ForeignKey("news_item_attribute.id", ondelete="CASCADE"), primary_key=True
    )
