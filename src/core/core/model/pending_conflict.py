from datetime import datetime
from typing import TYPE_CHECKING, Self

from models.assess import normalize_story_attributes
from sqlalchemy import inspect, select
from sqlalchemy.orm import Mapped, declared_attr

from core.managers.db_manager import begin_sqlite_snapshot, db
from core.model.base_model import UUID_STR_LENGTH, BaseModel
from core.model.osint_source import OSINTSource
from core.model.role_based_access import ItemType
from core.model.user import User
from core.service.role_based_access import RBACQuery, RoleBasedAccessService


if TYPE_CHECKING:
    from core.model.news_item import NewsItem
    from core.model.story import Story


class ConflictAccess:
    """Permissions for the sources and clearance markings in incoming, unsaved stories."""

    def __init__(self, user: User, write: bool = False):
        self.user = user
        self.write = write
        self.levels = set(user.get_highest_tlp().get_accessible_levels())
        self.source_levels: dict[str, str | None] = {}
        self.unowned_source_access: dict[str | None, bool] = {}

    def source_level(self, reference: str) -> str | None:
        if reference not in self.source_levels:
            source = OSINTSource.get(reference) or OSINTSource.get_by_key("manual")
            allowed = source is not None and RoleBasedAccessService.user_has_access_to_resource(
                RBACQuery(self.user, ItemType.OSINT_SOURCE, source.id, require_write_access=self.write)
            )
            self.source_levels[reference] = source.tlp_level.value if source and allowed else None
        return self.source_levels[reference]

    def permits_articles(self, story: "Story") -> bool:
        return all(item.tlp_level.value in self.levels for item in story.news_items)

    def permits_unowned(self, item: "NewsItem") -> bool:
        source_id = item.osint_source_id
        if source_id not in self.unowned_source_access:
            self.unowned_source_access[source_id] = item.allowed_with_acl(self.user, require_write_access=self.write)
        return self.unowned_source_access[source_id] and item.tlp_level.value in self.levels

    def permits(self, snapshot: dict) -> bool:
        def markings(document: dict, keys: set[str]) -> set[str]:
            attributes = normalize_story_attributes(document.get("attributes") or [])
            return {a["value"] for a in attributes if isinstance(a, dict) and a.get("key") in keys and a.get("value")}

        try:
            story_levels = markings(snapshot, {"TLP", "tlp_override"})
            if snapshot.get("tlp_level"):
                story_levels.add(snapshot["tlp_level"])
            if not story_levels.issubset(self.levels):
                return False
            for item in snapshot.get("news_items") or []:
                source_level = self.source_level(item["osint_source_id"])
                if source_level is None:
                    return False
                item_levels = markings(item, {"TLP"}) or {source_level}
                if item.get("tlp_level"):
                    item_levels.add(item["tlp_level"])
                if not item_levels.issubset(self.levels):
                    return False
        except (AttributeError, KeyError, TypeError, ValueError):
            return False
        return True


class PendingConflict(BaseModel):
    __abstract__ = True

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True)
    incoming_story: Mapped[dict] = db.Column(db.JSON, nullable=False)
    replace_membership: Mapped[bool] = db.Column(db.Boolean, nullable=False)
    version: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), nullable=False)
    created: Mapped[datetime] = db.Column(db.DateTime, nullable=False, default=BaseModel.utcnow)

    @declared_attr.directive
    def __mapper_args__(cls):
        # SQLAlchemy checks the previously read draft version on both UPDATE and DELETE.
        return {"version_id_col": cls.version, "version_id_generator": lambda _: cls.uuid7_str()}

    @classmethod
    def save(cls, story_id: str, **fields) -> bool:
        """Return whether the staged snapshot survived quota enforcement."""
        conflict = db.session.get(cls, story_id)
        if conflict is None or any(getattr(conflict, field) != value for field, value in fields.items()):
            if conflict is None:
                conflict = cls()
                conflict.id = story_id
                db.session.add(conflict)
            for field, value in fields.items():
                setattr(conflict, field, value)
            conflict.created = cls.utcnow()
            db.session.flush()
        cls.enforce_quota()
        db.session.flush()
        return not inspect(conflict).deleted

    @classmethod
    def enforce_quota(cls) -> None:
        raise NotImplementedError

    @classmethod
    def reviewed(cls, story_id: str, version: str) -> Self | None:
        begin_sqlite_snapshot()
        conflict = db.session.get(cls, story_id)
        return conflict if conflict and conflict.version == version else None

    @classmethod
    def pending(cls):
        return db.session.scalars(select(cls).order_by(cls.created, cls.id).execution_options(populate_existing=True)).all()
