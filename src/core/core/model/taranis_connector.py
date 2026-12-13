from datetime import datetime, timedelta

from models.admin import CronSpec
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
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
    source_group_id: Mapped[str | None] = db.Column(db.String(36), db.ForeignKey("osint_source_group.id", ondelete="SET NULL"))
    provider_url: Mapped[str] = db.Column(db.String, nullable=False, default="")
    credential: Mapped[str | None] = db.Column(db.Text)
    lookback_days: Mapped[int | None] = db.Column(db.Integer)
    interval_minutes: Mapped[int] = db.Column(db.Integer, nullable=False, default=5)
    position: Mapped[dict | None] = db.Column(db.JSON(none_as_null=True))
    generation: Mapped[str] = db.Column(db.String(36), nullable=False, default=BaseModel.uuid7_str)
    last_run: Mapped[datetime | None] = db.Column(db.DateTime)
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
    token_digest: Mapped[str] = db.Column(db.String(64), nullable=False, unique=True)

    def __init__(self, name: str, token_digest: str):
        self.name = name
        self.token_digest = token_digest


class FeedRecord(BaseModel):
    """One immutable publication. Sequence numbers are allocated under the connector row lock."""

    __tablename__ = "taranis_publication"
    __table_args__ = (db.UniqueConstraint("kind", "object_id"),)

    seq: Mapped[int] = db.Column(db.BigInteger, primary_key=True, autoincrement=False)
    # Withheld snapshots keep their original sequence for history cutoffs and article identity.
    delivery_seq: Mapped[int | None] = db.Column(db.BigInteger, unique=True)
    kind: Mapped[str] = db.Column(db.String, nullable=False)
    object_id: Mapped[str] = db.Column(db.String(36), nullable=False)
    collected: Mapped[datetime | None] = db.Column(db.DateTime)
    payload: Mapped[dict | None] = db.Column(db.JSON(none_as_null=True))

    def __init__(self, seq: int, kind: str, object_id: str, collected: datetime | None = None, payload: dict | None = None):
        self.delivery_seq = seq
        self.seq, self.kind, self.object_id = seq, kind, object_id
        self.collected, self.payload = collected, payload


class PublishedArticle(BaseModel):
    """Article identity survives provider edits, deletion and regrouping."""

    __tablename__ = "taranis_published_article"
    id: Mapped[str] = db.Column(db.String(36), primary_key=True)

    publication_seq: Mapped[int] = db.Column(db.BigInteger, db.ForeignKey("taranis_publication.seq"), nullable=False, index=True)


class PendingEnrichment(BaseModel):
    __tablename__ = "taranis_pending_enrichment"
    MAX_AGE = timedelta(hours=24)
    id: Mapped[str] = db.Column(db.String(36), db.ForeignKey("news_item.id", ondelete="CASCADE"), primary_key=True)
    generation: Mapped[str] = db.Column(db.String(36), nullable=False)
    marked_at: Mapped[datetime] = db.Column(db.DateTime, nullable=False, index=True)

    @classmethod
    def mark(cls, item_ids: list[str]) -> None:
        insert = pg_insert(cls) if db.engine.dialect.name == "postgresql" else sqlite_insert(cls)
        for item_id in sorted(set(item_ids)):
            values = {"generation": cls.uuid7_str(), "marked_at": cls.utcnow()}
            db.session.execute(insert.values(id=item_id, **values).on_conflict_do_update(index_elements=[cls.id], set_=values))

    @classmethod
    def release(cls, generations: list[str]) -> None:
        db.session.execute(db.delete(cls).where(cls.generation.in_(generations)))

    def __init__(self, id: str, generation: str):
        self.id = id
        self.generation = generation
        self.marked_at = self.utcnow()


class MirroredObject(BaseModel):
    __tablename__ = "taranis_mirrored_object"
    kind: Mapped[str] = db.Column(db.String, primary_key=True)
    remote_id: Mapped[str] = db.Column(db.String(36), primary_key=True)
    local_id: Mapped[str] = db.Column(db.String(36), nullable=False, index=True)

    def __init__(self, kind: str, remote_id: str, local_id: str):
        self.kind, self.remote_id, self.local_id = kind, remote_id, local_id
