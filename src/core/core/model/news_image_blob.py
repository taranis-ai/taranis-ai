"""Shared collector image bytes. Story access is checked on the attachment."""

from models.image_match import inspect_capture, source_key
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, deferred

from core.managers.db_manager import db


class NewsImageBlob(db.Model):
    __tablename__ = "news_image_blob"

    digest: Mapped[str] = db.Column(db.String(64), primary_key=True)
    mime_type: Mapped[str] = db.Column(db.String, nullable=False)
    colors: Mapped[bytes] = db.Column(db.LargeBinary, nullable=False)
    visual_key: Mapped[int] = db.Column(db.BigInteger, index=True, nullable=False)
    data: Mapped[bytes] = deferred(db.Column(db.LargeBinary, nullable=False))

    def __init__(self, digest: str, data: bytes):
        self.digest = digest
        self.data = data
        self.mime_type, self.colors = inspect_capture(data)
        self.visual_key = source_key(self.colors)

    def lock_or_insert(self) -> "NewsImageBlob":
        query = db.select(NewsImageBlob).where(NewsImageBlob.digest == self.digest).with_for_update(read=True, key_share=True)
        if stored := db.session.scalar(query):
            return stored
        insert = pg_insert if db.engine.dialect.name == "postgresql" else sqlite_insert
        stmt = insert(NewsImageBlob).values(
            digest=self.digest, colors=self.colors, visual_key=self.visual_key, mime_type=self.mime_type, data=self.data
        )
        # A concurrent insert can win after the miss. Pin its row until the attachment commits.
        stmt = stmt.on_conflict_do_update(index_elements=["digest"], set_={"digest": self.digest})
        return db.session.scalars(stmt.returning(NewsImageBlob)).one()
