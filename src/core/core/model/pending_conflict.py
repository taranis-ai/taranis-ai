from datetime import datetime
from typing import ClassVar
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, declared_attr, load_only
from sqlalchemy.orm.exc import StaleDataError

from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel
from core.model.osint_source import OSINTSource
from core.model.settings import Settings


class PendingConflict(BaseModel):
    """One versioned incoming document per destination. Delete it in the decision transaction."""

    __abstract__ = True
    retention_setting: ClassVar[str]
    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True)
    incoming_story: Mapped[dict] = db.Column(db.JSON, nullable=False)
    replace_membership: Mapped[bool] = db.Column(db.Boolean, nullable=False)
    version: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), nullable=False)
    created: Mapped[datetime] = db.Column(db.DateTime, nullable=False, default=BaseModel.utcnow)

    @declared_attr.directive
    def __mapper_args__(cls):
        return {"version_id_col": cls.version, "version_id_generator": lambda _: cls.uuid7_str()}

    @staticmethod
    def source_refs(incoming: dict) -> set[str]:
        refs = set()
        for item in incoming.get("news_items", []):
            key = item.get("osint_source_id") or ""
            try:
                refs.add(str(UUID(key)))
            except ValueError:
                refs.add(key)
        return refs

    @classmethod
    def delete_for_sources(cls, refs: set[str]) -> None:
        for draft in db.session.scalars(select(cls).execution_options(yield_per=50)):
            if refs.intersection(cls.source_refs(draft.incoming_story)):
                db.session.delete(draft)

    @classmethod
    def save(cls, story_id: str, **fields) -> bool:
        limit = int(Settings.get_settings().get(cls.retention_setting, "200"))
        if limit <= 0:
            db.session.rollback()
            return False
        draft = cls.get(story_id)
        if draft is not None and all(getattr(draft, key) == value for key, value in fields.items()):
            return True
        # JSON references have no foreign key. Keep a concurrent source deletion
        # from finishing its draft cleanup before this insert commits.
        if refs := cls.source_refs(fields["incoming_story"]):
            sources = select(OSINTSource.id, OSINTSource.key).where(OSINTSource.id.in_(refs) | OSINTSource.key.in_(refs))
            for source_id, key in db.session.execute(sources.with_for_update(read=True, key_share=True)):
                refs.discard(source_id)
                refs.discard(key)
            if refs:
                raise StaleDataError("Source removed during import")
        if draft is None:
            draft = cls()
            draft.id = story_id
            db.session.add(draft)
        for key, value in fields.items():
            setattr(draft, key, value)
        draft.created = cls.utcnow()
        try:
            db.session.flush()
            excess = select(cls).options(load_only(cls.id, cls.version)).order_by(cls.created.desc(), cls.id.desc()).offset(limit)
            for row in db.session.scalars(excess):
                db.session.delete(row)
            db.session.commit()
            return True
        except IntegrityError as exc:
            db.session.rollback()
            raise StaleDataError("Conflict changed during import") from exc

    @classmethod
    def pending(cls, story_id: str | None = None):
        query = select(cls).order_by(cls.created, cls.id)
        if story_id:
            query = query.where(cls.id == story_id)
        return db.session.scalars(query).all()
