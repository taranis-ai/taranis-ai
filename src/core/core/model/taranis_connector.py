import secrets
from datetime import datetime

from models.admin import CronSpec
from sqlalchemy.orm import Mapped

from core.managers.db_manager import db
from core.model.base_model import BaseModel


PULL_TASK = "taranis_connector_pull"
PULL_FUNC = "worker.connectors.taranis_connector.pull"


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

    @classmethod
    def current(cls, lock=False):
        if lock and db.engine.dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. Acquire its write lock before comparing a cursor.
            db.session.execute(db.update(cls).where(cls.id == "instance").values(head=cls.head))
        return db.session.get(cls, "instance", with_for_update=lock or None, populate_existing=lock)

    def get_cron_spec(self) -> CronSpec:
        return CronSpec(
            job_id=PULL_TASK,
            queue_name="connectors",
            func_path=PULL_FUNC,
            interval=self.interval_minutes * 60,
            meta={"name": "Pull Taranis AI Connector"},
        )


class TaranisSubscriber(BaseModel):
    __tablename__ = "taranis_subscriber"
    id: Mapped[str] = db.Column(db.String(36), primary_key=True, default=BaseModel.uuid7_str)
    name: Mapped[str] = db.Column(db.String, nullable=False)
    token: Mapped[str] = db.Column(db.String(64), nullable=False, unique=True)

    def __init__(self, name: str):
        self.name = name
        self.token = secrets.token_urlsafe(32)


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
