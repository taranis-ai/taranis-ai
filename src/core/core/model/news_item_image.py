import base64
import hashlib
from datetime import datetime

from models.image_match import close_colors, possible_article_colors, same_picture
from models.news_image import MAX_IMAGE_ALIASES, CapturedImage
from sqlalchemy import DDL, event
from sqlalchemy.orm import Mapped, relationship

from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel
from core.model.news_image_blob import NewsImageBlob


MAX_SOURCE_MATCH_CANDIDATES = 8


class NewsItemImage(BaseModel):
    __tablename__ = "news_item_image"
    __table_args__ = (db.UniqueConstraint("news_item_id", "digest"),)

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    news_item_id: Mapped[str] = db.Column(db.ForeignKey("news_item.id", ondelete="CASCADE"), nullable=False)
    source_url: Mapped[str] = db.Column(db.Text, nullable=False)
    aliases: Mapped[list[str]] = db.Column(db.JSON, nullable=False)
    captured: Mapped[datetime] = db.Column(db.DateTime, default=BaseModel.utcnow, nullable=False)
    # The downloaded file can have a different digest from a visually matched source blob.
    digest: Mapped[str] = db.Column(db.String(64), nullable=False)
    blob_digest: Mapped[str] = db.Column(db.ForeignKey("news_image_blob.digest"), index=True, nullable=False)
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
            candidate.blob.data, self.blob.data, self.blob.colors, same_article=True
        )

    @classmethod
    def _source_match(cls, source_id: str, candidate: NewsImageBlob) -> NewsImageBlob | None:
        from core.model.news_item import NewsItem

        # Allow one flipped gradient bit. Only open files attached to this source.
        key = candidate.visual_key
        keys = [key, *(key ^ (1 << bit) for bit in range(49))]
        attached = (
            db.select(cls.id)
            .join(NewsItem, NewsItem.id == cls.news_item_id)
            .where(cls.blob_digest == NewsImageBlob.digest, NewsItem.osint_source_id == source_id)
        )
        query = (
            db.select(NewsImageBlob)
            .where(NewsImageBlob.visual_key.in_(keys), attached.exists())
            .order_by(NewsImageBlob.digest)
            .limit(MAX_SOURCE_MATCH_CANDIDATES)
        )
        for blob in db.session.scalars(query):
            if close_colors(candidate.colors, blob.colors) and same_picture(candidate.data, blob.data, candidate.colors, same_article=False):
                return blob
        return None

    @classmethod
    def share_blobs(cls, images: list["NewsItemImage"], source_id: str) -> None:
        for image in images:
            if db.session.get(NewsImageBlob, image.digest) is None and (match := cls._source_match(source_id, image.blob)):
                image.blob = match
        # Acquire locks in the same order across sources, including batches that share several blobs.
        for image in sorted(images, key=lambda image: image.blob.digest):
            image.blob = image.blob.lock_or_insert()

    def remember_urls(self, duplicate: "NewsItemImage") -> None:
        urls = [*self.aliases, duplicate.source_url, *duplicate.aliases]
        self.aliases = list(dict.fromkeys(url for url in urls if url != self.source_url))[-MAX_IMAGE_ALIASES:]

    def to_image_metadata(self):
        return {"id": self.id, "mime_type": self.blob.mime_type, "description": self.description}


# Cascades from item/source deletion can bypass the ORM. Serialize last-reference checks with collector inserts.
_delete_orphan = """
    DELETE FROM news_image_blob WHERE digest = OLD.blob_digest
    AND NOT EXISTS (SELECT 1 FROM news_item_image WHERE blob_digest = OLD.blob_digest);
"""
event.listen(
    db.metadata.tables["news_item_image"],
    "after_create",
    DDL(f"""CREATE TRIGGER release_image_blob AFTER DELETE ON news_item_image
        BEGIN {_delete_orphan} END""").execute_if(dialect="sqlite"),
)
event.listen(
    db.metadata.tables["news_item_image"],
    "after_create",
    DDL(f"""CREATE OR REPLACE FUNCTION release_image_blob() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM digest FROM news_image_blob WHERE digest = OLD.blob_digest FOR UPDATE;
            {_delete_orphan}
            RETURN NULL;
        END; $$""").execute_if(dialect="postgresql"),
)
event.listen(
    db.metadata.tables["news_item_image"],
    "after_create",
    DDL("""CREATE TRIGGER release_image_blob AFTER DELETE ON news_item_image
        FOR EACH ROW EXECUTE FUNCTION release_image_blob()""").execute_if(dialect="postgresql"),
)
