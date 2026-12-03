import base64
import hashlib
from datetime import datetime
from pathlib import Path

from models.image_match import possible_article_colors, same_picture
from models.news_image import CapturedImage
from sqlalchemy import DDL, event
from sqlalchemy.orm import Mapped, relationship

from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel
from core.model.news_image_blob import NewsImageBlob


class NewsItemImage(BaseModel):
    __tablename__ = "news_item_image"
    __table_args__ = (db.UniqueConstraint("news_item_id", "digest"),)

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    news_item_id: Mapped[str] = db.Column(db.ForeignKey("news_item.id", ondelete="CASCADE"), nullable=False)
    source_url: Mapped[str] = db.Column(db.Text, nullable=False)
    aliases: Mapped[list[str]] = db.Column(db.JSON, nullable=False)
    captured: Mapped[datetime] = db.Column(db.DateTime, default=BaseModel.utcnow, nullable=False)
    digest: Mapped[str] = db.Column(db.ForeignKey("news_image_blob.digest"), index=True, nullable=False)
    blob: Mapped[NewsImageBlob] = relationship(lazy="joined", innerjoin=True)
    description: Mapped[str | None] = db.Column(db.Text)

    @classmethod
    def from_capture(cls, capture: CapturedImage):
        data = base64.b64decode(capture.data, validate=True)
        digest = hashlib.sha256(data).hexdigest()
        image = cls()
        image.source_url = str(capture.source_url)
        image.aliases = list(dict.fromkeys(str(url) for url in capture.aliases if url != capture.source_url))
        image.description = capture.alt_text
        image.digest = digest
        image.blob = NewsImageBlob(digest, data)
        return image

    def matches(self, candidate: "NewsItemImage") -> bool:
        if self.digest == candidate.digest:
            return True
        return possible_article_colors(self.blob.colors, candidate.blob.colors) and same_picture(
            candidate.blob.data, self.blob.data, self.blob.colors
        )

    @staticmethod
    def share_blobs(images: list["NewsItemImage"]) -> None:
        # Acquire locks in the same order across sources, including batches that share several blobs.
        for image in sorted(images, key=lambda image: image.digest):
            image.blob = image.blob.lock_or_insert()

    def to_image_metadata(self):
        return {"id": self.id, "mime_type": self.blob.mime_type, "description": self.description}


# Cascades from item/source deletion can bypass the ORM.
event.listen(
    db.metadata.tables["news_item_image"],
    "after_create",
    DDL("""CREATE TRIGGER release_image_blob AFTER DELETE ON news_item_image
        BEGIN
            DELETE FROM news_image_blob WHERE digest = OLD.digest
            AND NOT EXISTS (SELECT 1 FROM news_item_image WHERE digest = OLD.digest);
        END""").execute_if(dialect="sqlite"),
)
event.listen(
    db.metadata.tables["news_item_image"],
    "after_create",
    DDL((Path(__file__).parents[1] / "sql/news_image_blob_cleanup.sql").read_text(encoding="utf-8")).execute_if(dialect="postgresql"),
)
