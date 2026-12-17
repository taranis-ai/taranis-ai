"""Durable indexing state. Redis jobs and graph data are rebuildable projections."""

from datetime import datetime

from sqlalchemy import DDL, Column, ForeignKey, Integer, String, Table, event
from sqlalchemy.orm import Mapped
from sqlalchemy.types import UserDefinedType

from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel


class HragGeneration(BaseModel):
    __tablename__ = "hrag_generation"

    id: Mapped[str] = db.Column(db.String(64), primary_key=True)
    pipeline: Mapped[str] = db.Column(db.String(16), nullable=False, index=True)
    config: Mapped[dict] = db.Column(db.JSON, nullable=False)
    active: Mapped[bool] = db.Column(db.Boolean, nullable=False, default=False)
    cursor: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), nullable=False, default="")
    scan_user_id: Mapped[str | None] = db.Column(db.String(UUID_STR_LENGTH))
    scanned: Mapped[bool] = db.Column(db.Boolean, nullable=False, default=False)
    created: Mapped[datetime] = db.Column(db.DateTime, nullable=False, default=BaseModel.utcnow)


class HragIndex(BaseModel):
    """Indexing state and results for one NewsItem in one generation."""

    __tablename__ = "hrag_index"
    __table_args__ = (db.UniqueConstraint("generation_id", "news_item_id"),)

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    generation_id: Mapped[str] = db.Column(db.String(64), db.ForeignKey("hrag_generation.id", ondelete="CASCADE"), nullable=False, index=True)
    news_item_id: Mapped[str] = db.Column(
        db.String(UUID_STR_LENGTH), db.ForeignKey("news_item.id", ondelete="CASCADE"), nullable=False, index=True
    )
    fingerprint: Mapped[str] = db.Column(db.String(64), nullable=False)
    status: Mapped[str] = db.Column(db.String(16), nullable=False, default="pending", index=True)
    user_id: Mapped[str | None] = db.Column(db.String(UUID_STR_LENGTH))
    token: Mapped[str | None] = db.Column(db.String(UUID_STR_LENGTH))
    lease_until: Mapped[datetime | None] = db.Column(db.DateTime)
    attempts: Mapped[int] = db.Column(db.Integer, nullable=False, default=0)
    # SQL NULL marks an absent result; JSON null would match IS NOT NULL predicates.
    result: Mapped[dict | None] = db.Column(db.JSON(none_as_null=True))
    # Digest of fingerprint and accepted extraction result; graph keys and citations bind to it.
    revision: Mapped[str | None] = db.Column(db.String(64))
    truncated: Mapped[bool] = db.Column(db.Boolean, nullable=False, default=False)
    updated: Mapped[datetime] = db.Column(db.DateTime, nullable=False, default=BaseModel.utcnow)

    @property
    def graph_key(self) -> str:
        return f"{self.id}:{self.revision}"


class Vector(UserDefinedType):
    cache_ok = True

    def get_col_spec(self, **kw):
        return "vector"


# The optional PostgreSQL table participates in foreign-key ordering for create_all and drop_all.
chunk_embeddings = Table(
    "news_item_chunk_embedding",
    db.metadata,
    Column("index_id", String(UUID_STR_LENGTH), ForeignKey("hrag_index.id", ondelete="CASCADE"), primary_key=True),
    Column("chunk_index", Integer, primary_key=True),
    Column("start_offset", Integer, nullable=False),
    Column("end_offset", Integer, nullable=False),
    Column("embedding", Vector(), nullable=False),
)
event.listen(chunk_embeddings, "before_create", DDL("CREATE EXTENSION IF NOT EXISTS vector").execute_if(dialect="postgresql"))


class HragMessage(BaseModel):
    """References only; evidence passages are reconstructed after authorization."""

    __tablename__ = "hrag_message"
    message_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("chat_message.id", ondelete="CASCADE"), primary_key=True)
    metadata_json: Mapped[dict] = db.Column(db.JSON, nullable=False)
