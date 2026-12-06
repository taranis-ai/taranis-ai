from datetime import datetime

from sqlalchemy.orm import Mapped

from core.managers.db_manager import db
from core.model.base_model import BaseModel


class TaranisConnector(BaseModel):
    __tablename__ = "taranis_connector"

    id: Mapped[str] = db.Column(db.String, primary_key=True, default="instance")
    identity: Mapped[str] = db.Column(db.String(36), nullable=False, default=BaseModel.uuid7_str)
    mode: Mapped[str] = db.Column(db.String, nullable=False, default="off")
    head: Mapped[int] = db.Column(db.BigInteger, nullable=False, default=0)
    provider_url: Mapped[str] = db.Column(db.String, nullable=False, default="")
    credential: Mapped[str | None] = db.Column(db.Text)
    lookback_days: Mapped[int | None] = db.Column(db.Integer)
    interval_minutes: Mapped[int] = db.Column(db.Integer, nullable=False, default=5)
    position: Mapped[dict | None] = db.Column(db.JSON(none_as_null=True))
    generation: Mapped[str] = db.Column(db.String(36), nullable=False, default=BaseModel.uuid7_str)
    last_success: Mapped[datetime | None] = db.Column(db.DateTime)
    error: Mapped[str | None] = db.Column(db.Text)

    def __init__(self):
        self.id = "instance"
        self.mode = "off"

    @classmethod
    def current(cls, lock=False):
        if lock and db.engine.dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. Acquire its write lock before comparing a cursor.
            db.session.execute(db.update(cls).where(cls.id == "instance").values(head=cls.head))
        return db.session.get(cls, "instance", with_for_update=lock or None, populate_existing=lock)


class SubscriberKey(BaseModel):
    __tablename__ = "taranis_subscriber_key"
    id: Mapped[str] = db.Column(db.String(36), primary_key=True, default=BaseModel.uuid7_str)
    name: Mapped[str] = db.Column(db.String, nullable=False)
    digest: Mapped[str] = db.Column(db.String(64), nullable=False, unique=True)

    def __init__(self, name: str, digest: str):
        self.name = name
        self.digest = digest


class FeedRecord(BaseModel):
    """replaced bounds the lifetime of a snapshot for resumable initial downloads."""

    __tablename__ = "taranis_feed_record"
    __table_args__ = (
        db.Index("ix_taranis_record_object", "kind", "object_id", "replaced"),
        db.Index(
            "ix_taranis_pending_removal",
            "object_id",
            postgresql_where=db.text("pending_successors IS NOT NULL AND replaced IS NULL"),
            sqlite_where=db.text("pending_successors IS NOT NULL AND replaced IS NULL"),
        ),
    )
    seq: Mapped[int] = db.Column(db.BigInteger, primary_key=True, autoincrement=False)
    kind: Mapped[str] = db.Column(db.String, nullable=False)
    object_id: Mapped[str] = db.Column(db.String(36), nullable=False)
    replaced: Mapped[int | None] = db.Column(db.BigInteger)
    collected: Mapped[datetime | None] = db.Column(db.DateTime)
    pending_successors: Mapped[list[str] | None] = db.Column(db.JSON(none_as_null=True))
    removed: Mapped[bool] = db.Column(db.Boolean, nullable=False, default=False)
    payload: Mapped[dict] = db.Column(db.JSON, nullable=False)

    def __init__(self, seq, kind, object_id, collected, payload, removed):
        self.seq, self.kind, self.object_id = seq, kind, object_id
        self.collected, self.payload, self.removed = collected, payload, removed


class PendingEnrichment(BaseModel):
    __tablename__ = "taranis_pending_enrichment"
    id: Mapped[str] = db.Column(db.String(36), db.ForeignKey("story.id", ondelete="CASCADE"), primary_key=True)
    generation: Mapped[str] = db.Column(db.String(36), nullable=False)

    def __init__(self, id: str, generation: str):
        self.id = id
        self.generation = generation


class MirroredObject(BaseModel):
    __tablename__ = "taranis_mirrored_object"
    kind: Mapped[str] = db.Column(db.String, primary_key=True)
    remote_id: Mapped[str] = db.Column(db.String(36), primary_key=True)
    local_id: Mapped[str] = db.Column(db.String(36), nullable=False, index=True)
    withdrawn: Mapped[bool] = db.Column(db.Boolean, nullable=False, default=False)

    def __init__(self, kind: str, remote_id: str, local_id: str):
        self.kind, self.remote_id, self.local_id = kind, remote_id, local_id

    @classmethod
    def owns(cls, kind, local_id):
        return db.session.scalar(db.select(db.exists().where(cls.kind == kind, cls.local_id == local_id)))

    @classmethod
    def local_ids(cls, kind):
        return db.select(cls.local_id).where(cls.kind == kind)


class MirroredEnrichment(BaseModel):
    __tablename__ = "taranis_mirrored_enrichment"
    id: Mapped[str] = db.Column(db.String(2048), primary_key=True)
    data: Mapped[dict] = db.Column(db.JSON, nullable=False)

    def __init__(self, id: str, data: dict):
        self.id, self.data = id, data
