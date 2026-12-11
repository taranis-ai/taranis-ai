import base64
import hashlib
from datetime import datetime

from models.image_capture import capture_mime_type
from models.news_image import CapturedImage
from sqlalchemy.orm import Mapped, deferred

from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel


class NewsItemImage(BaseModel):
    __tablename__ = "news_item_image"
    __table_args__ = (db.UniqueConstraint("news_item_id", "digest"),)

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    news_item_id: Mapped[str] = db.Column(db.ForeignKey("news_item.id", ondelete="CASCADE"), nullable=False)
    source_url: Mapped[str] = db.Column(db.Text, nullable=False)
    aliases: Mapped[list[str]] = db.Column(db.JSON, nullable=False)
    captured: Mapped[datetime] = db.Column(db.DateTime, default=BaseModel.utcnow, nullable=False)
    digest: Mapped[str] = db.Column(db.String(64), nullable=False)
    mime_type: Mapped[str] = db.Column(db.String, nullable=False)
    data: Mapped[bytes] = deferred(db.Column(db.LargeBinary, nullable=False))
    description: Mapped[str | None] = db.Column(db.Text)

    @classmethod
    def from_capture(cls, capture: CapturedImage):
        data = base64.b64decode(capture.data, validate=True)
        image = cls()
        image.source_url = str(capture.source_url)
        image.aliases = []
        image.description = capture.alt_text
        image.digest = hashlib.sha256(data).hexdigest()
        image.mime_type = capture_mime_type(data, decode=True)
        image.data = data
        return image

    def to_image_metadata(self):
        return {"id": self.id, "mime_type": self.mime_type, "description": self.description}
