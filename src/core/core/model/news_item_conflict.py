from dataclasses import dataclass

from models.assess import NewsItem as AssessNewsItem
from sqlalchemy.orm import Mapped

from core.managers.db_manager import db
from core.model.news_item import NewsItem
from core.model.osint_source import OSINTSource
from core.model.pending_conflict import PendingConflict


class NewsItemConflict(PendingConflict):
    # No foreign key. The review must survive deletion of the destination.
    __tablename__ = "news_item_conflict"
    retention_setting = "default_news_item_conflict_retention"
    reviewed: Mapped[bool] = db.Column(db.Boolean, nullable=False, default=False)


@dataclass
class ImportArticles:
    """Map incoming positions to local rows. Producer IDs can differ for the same article."""

    items: list[AssessNewsItem]
    matches: dict[int, NewsItem]

    @classmethod
    def lookup(cls, raw_items: list) -> "ImportArticles":
        items = [AssessNewsItem.from_input(raw) for raw in raw_items]
        matches = {}
        seen = set()
        for index, item in enumerate(items):
            if item.id:
                item.id = NewsItem.normalize_uuid_id(item.id)
            identity = NewsItem.payload_identity(item) | (NewsItem.id == item.id)
            source = OSINTSource.get(item.osint_source_id)
            if source and source.key != "manual":
                identity |= NewsItem.hash == NewsItem.collection_hash(source.id, item.link, item.title, item.content)
                if item.link:
                    identity |= (NewsItem.osint_source_id == source.id) & (NewsItem.link == item.link)
            candidates = db.session.scalars(db.select(NewsItem).where(identity).limit(2)).all()
            if len(candidates) > 1:
                raise ValueError("Ambiguous article identity")
            local = candidates[0] if candidates else None
            if local:
                if not local.story_id or local.id in seen:
                    raise ValueError("Ambiguous article owner")
                matches[index] = local
                seen.add(local.id)
        return cls(items, matches)

    @property
    def fresh(self) -> list[AssessNewsItem]:
        return [item for index, item in enumerate(self.items) if index not in self.matches]
