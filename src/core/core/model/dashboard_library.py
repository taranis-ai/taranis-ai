from typing import Any

from sqlalchemy import ForeignKey, UniqueConstraint, select
from sqlalchemy.orm import Mapped, mapped_column

from core.managers.db_manager import db
from core.model.base_model import BaseModel


class LibraryItem(BaseModel):
    """A dashboard definition or a published reference to an existing Assess item."""

    __tablename__ = "dashboard_library_item"
    __table_args__ = (UniqueConstraint("owner_id", "kind", "source_id"),)

    id: Mapped[str] = mapped_column(primary_key=True, default=BaseModel.uuid7_str)
    owner_id: Mapped[str] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str]
    source_id: Mapped[str | None]
    name: Mapped[str]
    shared: Mapped[bool] = mapped_column(default=False, index=True)
    cards: Mapped[list[str]] = mapped_column(db.JSON, default=list)

    def __init__(self, owner_id: str, kind: str, name: str = "", source_id: str | None = None, shared: bool = False):
        self.owner_id = owner_id
        self.kind = kind
        self.name = name
        self.source_id = source_id
        self.shared = shared
        self.cards = []

    @classmethod
    def owned_source(cls, owner_id: str, kind: str, source_id: str):
        return db.session.scalar(select(cls).filter_by(owner_id=owner_id, kind=kind, source_id=source_id))

    @classmethod
    def sync_searches(cls, owner_id: str, searches: list[dict[str, Any]]) -> None:
        names = {search["id"]: search["name"] for search in searches}
        for item in db.session.scalars(select(cls).filter_by(owner_id=owner_id, kind="search")):
            if item.source_id in names:
                item.name = names[item.source_id]
            else:
                db.session.delete(item)


class LibraryPin(BaseModel):
    __tablename__ = "dashboard_library_pin"

    user_id: Mapped[str] = mapped_column(ForeignKey("user.id", ondelete="CASCADE"), primary_key=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("dashboard_library_item.id", ondelete="CASCADE"), primary_key=True)

    def __init__(self, user_id: str, item_id: str):
        self.user_id = user_id
        self.item_id = item_id
