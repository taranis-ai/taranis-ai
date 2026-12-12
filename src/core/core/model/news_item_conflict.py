from sqlalchemy.orm import Mapped

from core.managers.db_manager import db
from core.model.pending_conflict import PendingConflict


class NewsItemConflict(PendingConflict):
    # No foreign key. The review must survive deletion of the destination.
    __tablename__ = "news_item_conflict"
    retention_setting = "default_news_item_conflict_retention"
    reviewed: Mapped[bool] = db.Column(db.Boolean, nullable=False, default=False)
