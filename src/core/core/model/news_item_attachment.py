import hashlib
from datetime import datetime

from models.news_image import IMAGE_MIME_TYPES
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, deferred

from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel


class NewsItemAttachment(BaseModel):
    __tablename__ = "news_item_attachment"
    __table_args__ = (db.UniqueConstraint("news_item_id", "digest"),)

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    news_item_id: Mapped[str] = db.Column(db.ForeignKey("news_item.id", ondelete="CASCADE"), nullable=False)
    filename: Mapped[str | None] = db.Column(db.Text)
    source_url: Mapped[str | None] = db.Column(db.Text)
    created: Mapped[datetime] = db.Column(db.DateTime, default=BaseModel.utcnow, nullable=False)
    digest: Mapped[str] = db.Column(db.String(64), nullable=False)
    mime_type: Mapped[str] = db.Column(db.String, nullable=False)
    data: Mapped[bytes] = deferred(db.Column(db.LargeBinary, nullable=False))
    description: Mapped[str | None] = db.Column(db.Text)

    def __init__(
        self, data: bytes, mime_type: str, filename: str | None = None, source_url: str | None = None, description: str | None = None
    ):
        self.data = data
        self.digest = hashlib.sha256(data).hexdigest()
        self.mime_type = mime_type
        self.filename = filename
        self.source_url = source_url
        self.description = description

    @hybrid_property
    def is_image(self) -> bool:
        return self.mime_type in IMAGE_MIME_TYPES

    @is_image.inplace.expression
    @classmethod
    def _is_image(cls):
        return cls.mime_type.in_(IMAGE_MIME_TYPES)

    def to_metadata(self):
        metadata = {"id": self.id, "mime_type": self.mime_type, "description": self.description}
        if self.filename:
            metadata["filename"] = self.filename
        return metadata
