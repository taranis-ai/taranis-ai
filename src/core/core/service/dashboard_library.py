from typing import Any

from models.dashboard import (
    DashboardCardOptions,
    DashboardDirectory,
    DashboardLayoutInput,
    DashboardLibraryDetail,
    DashboardLibrarySummary,
    DashboardNavigation,
    DashboardSaved,
    DashboardSourceSharing,
)
from sqlalchemy import delete, func, or_, select
from werkzeug.exceptions import BadRequest, NotFound

from core.managers.db_manager import db
from core.model.dashboard_library import LibraryItem, LibraryPin
from core.model.story import Story, StoryBookmark, StoryBookmarkStory
from core.model.user import User
from core.service.news_item_tag import NewsItemTagService


BUILTIN_CARDS = {"assess": "Assess", "analyze": "Analyze", "publish": "Publish", "connectors": "Connectors", "pizzint": "PizzINT / DOUGHCON"}


class DashboardLibraryService:
    def __init__(self, viewer: User):
        self.viewer = viewer
        self.can_assess = "ASSESS_ACCESS" in viewer.get_permissions()

    def _visible_item(self, item_id: str, lock: bool = False) -> LibraryItem:
        query = select(LibraryItem).where(LibraryItem.id == item_id, or_(LibraryItem.owner_id == self.viewer.id, LibraryItem.shared))
        item = db.session.scalar(query.with_for_update() if lock else query)
        if item is None or (item.kind != "dashboard" and not self.can_assess):
            raise NotFound()
        return item

    def _index_query(self):
        pin = select(LibraryPin.item_id).where(LibraryPin.item_id == LibraryItem.id, LibraryPin.user_id == self.viewer.id).exists()
        query = select(
            LibraryItem.id,
            LibraryItem.kind,
            LibraryItem.name,
            User.username.label("owner"),
            (LibraryItem.owner_id == self.viewer.id).label("owned"),
            pin.label("pinned"),
        ).join_from(LibraryItem, User, LibraryItem.owner_id == User.id)
        if not self.can_assess:
            query = query.where(LibraryItem.kind == "dashboard")
        return query.order_by(func.lower(LibraryItem.name), User.username, LibraryItem.id), pin

    @staticmethod
    def _summaries(query):
        return [DashboardLibrarySummary.model_validate(row) for row in db.session.execute(query).mappings()]

    def navigation(self):
        query, pin = self._index_query()
        owned = (LibraryItem.owner_id == self.viewer.id) & (LibraryItem.kind == "dashboard")
        return DashboardNavigation(items=self._summaries(query.where(owned | (LibraryItem.shared & pin))))

    def directory(self, kind: str, search: str, page: int):
        query, _ = self._index_query()
        query = query.where(LibraryItem.shared)
        if kind:
            query = query.where(LibraryItem.kind == kind)
        if search:
            query = query.where(or_(LibraryItem.name.icontains(search, autoescape=True), User.username.icontains(search, autoescape=True)))
        items = self._summaries(query.limit(31).offset((page - 1) * 30))
        return DashboardDirectory(items=items[:30], more=len(items) > 30, page=page)

    @staticmethod
    def _source(owner: User | None, key: str) -> dict[str, Any] | None:
        if owner is None:
            return None
        kind, _, source_id = key.partition(":")
        if kind == "search":
            for search in owner.get_profile().assess_saved_filters:
                if search.id == source_id:
                    return {"kind": kind, "name": search.name, "filters": search.filters}
        if kind == "bookmark":
            name = db.session.scalar(select(StoryBookmark.name).filter_by(user_id=owner.id, id=source_id))
            if name is not None:
                return {"kind": kind, "name": name, "bookmark_id": source_id}
        return None

    def _resolve(self, owner: User | None, key: str):
        if not self.can_assess:
            return None
        if key.startswith("shared:"):
            item = db.session.get(LibraryItem, key.removeprefix("shared:"))
            if item is None or not item.shared or item.kind == "dashboard":
                return None
            owner = db.session.get(User, item.owner_id)
            key = f"{item.kind}:{item.source_id}"
        return self._source(owner, key)

    def _bookmark_stories(self, bookmark_id: str):
        return Story.visible_query(
            self.viewer,
            select(Story.id, Story.title)
            .join(StoryBookmarkStory, StoryBookmarkStory.story_id == Story.id)
            .where(StoryBookmarkStory.bookmark_id == bookmark_id),
        ).distinct()

    def _source_detail(self, source, page: int):
        if source["kind"] == "bookmark":
            query = self._bookmark_stories(source["bookmark_id"]).order_by(Story.title, Story.id)
            rows = db.session.execute(query.limit(51).offset((page - 1) * 50)).mappings().all()
            return DashboardLibraryDetail.model_validate(
                {
                    "kind": "bookmark",
                    "name": source["name"],
                    "stories": [dict(row) for row in rows[:50]],
                    "more": len(rows) > 50,
                    "page": page,
                }
            )
        return DashboardLibraryDetail.model_validate(source)

    def options(self):
        cards: list[dict[str, Any]] = [{"key": key, "name": name} for key, name in BUILTIN_CARDS.items()]
        cards.extend({"key": f"tag:{name}", "name": f"Trending tags · {name}"} for name in NewsItemTagService.get_tag_types())
        if self.can_assess:
            own_shared = {
                (k, v) for k, v in db.session.execute(select(LibraryItem.kind, LibraryItem.source_id).filter_by(owner_id=self.viewer.id))
            }
            for kind, sources in (
                ("search", [(s.id, s.name) for s in self.viewer.get_profile().assess_saved_filters]),
                (
                    "bookmark",
                    db.session.execute(
                        select(StoryBookmark.id, StoryBookmark.name).filter_by(user_id=self.viewer.id).order_by(StoryBookmark.name)
                    ),
                ),
            ):
                for source_id, name in sources:
                    cards.append(
                        {"key": f"{kind}:{source_id}", "name": f"{kind.title()} · {name}", "private": (kind, source_id) not in own_shared}
                    )
            query, pin = self._index_query()
            for item in self._summaries(query.where(LibraryItem.shared, pin, LibraryItem.kind != "dashboard")):
                cards.append({"key": f"shared:{item.id}", "name": f"{item.kind.title()} · {item.name} ({item.owner})"})
        return DashboardCardOptions.model_validate({"items": cards})

    def share_source(self, kind: str, source_id: str, shared: bool | None):
        # Serialize publication against owner edits/deletion of the source.
        if kind == "bookmark" and shared is not None:
            db.session.execute(select(StoryBookmark.id).filter_by(id=source_id, user_id=self.viewer.id).with_for_update()).first()
        elif shared is not None:
            db.session.refresh(self.viewer, with_for_update=True)
        source = self._source(self.viewer, f"{kind}:{source_id}")
        if not source:
            raise NotFound()
        item = LibraryItem.owned_source(self.viewer.id, kind, source_id)
        if shared is True and item is None:
            item = LibraryItem(owner_id=self.viewer.id, kind=kind, source_id=source_id, name=source["name"], shared=True)
            db.session.add(item)
        elif shared is False and item is not None:
            db.session.delete(item)
            item = None
        if shared is not None:
            db.session.commit()
        return DashboardSourceSharing(name=source["name"], shared=item is not None)

    def pin_item(self, item_id: str, pinned: bool) -> None:
        item = self._visible_item(item_id, lock=True)
        if not item.shared or item.owner_id == self.viewer.id:
            raise NotFound()
        pin = db.session.get(LibraryPin, (self.viewer.id, item_id))
        if pinned and pin is None:
            db.session.add(LibraryPin(user_id=self.viewer.id, item_id=item_id))
        elif not pinned and pin is not None:
            db.session.delete(pin)
        db.session.commit()

    def open_card(self, item_id: str, key: str, page: int):
        board = self._visible_item(item_id)
        if board.kind != "dashboard" or key not in board.cards:
            raise NotFound()
        source = self._resolve(db.session.get(User, board.owner_id), key)
        if not source:
            raise NotFound()
        return self._source_detail(source, page)

    def open_item(self, item_id: str, page: int):
        item = self._visible_item(item_id)
        owner = db.session.get(User, item.owner_id)
        if item.kind != "dashboard":
            source = self._source(owner, f"{item.kind}:{item.source_id}")
            if not source:
                raise NotFound()
            return self._source_detail(source, page)

        clusters = {}
        if any(key.startswith("tag:") for key in item.cards):
            days = self.viewer.get_profile().dashboard.trending_cluster_days
            clusters = {c["name"]: c for c in NewsItemTagService.get_largest_tag_types(days).values()}
        cards = []
        for key in item.cards:
            if key in BUILTIN_CARDS:
                card = {"kind": key, "name": BUILTIN_CARDS[key]}
            elif key.startswith("tag:"):
                tag = key.removeprefix("tag:")
                card = {"kind": "tag", "name": tag, "cluster": clusters.get(tag)}
            elif source := self._resolve(owner, key):
                card = {"kind": source["kind"], "name": source["name"]}
                if source["kind"] == "bookmark":
                    card["count"] = db.session.scalar(
                        select(func.count()).select_from(self._bookmark_stories(source["bookmark_id"]).subquery())
                    )
            elif item.owner_id == self.viewer.id:
                card = {"kind": "unavailable", "name": "Unavailable card"}
            else:
                continue
            cards.append({"key": key, **card})
        return DashboardLibraryDetail.model_validate(
            {
                "kind": "dashboard",
                "id": item.id,
                "name": item.name,
                "owned": item.owner_id == self.viewer.id,
                "shared": item.shared,
                "cards": cards,
            }
        )

    def _owned_dashboard(self, item_id: str) -> LibraryItem:
        board = self._visible_item(item_id, lock=True)
        if board.kind != "dashboard" or board.owner_id != self.viewer.id:
            raise NotFound()
        return board

    def delete_dashboard(self, item_id: str) -> None:
        db.session.delete(self._owned_dashboard(item_id))
        db.session.commit()

    def save_dashboard(self, item_id: str | None, layout: DashboardLayoutInput) -> DashboardSaved:
        board = self._owned_dashboard(item_id) if item_id else LibraryItem(kind="dashboard", owner_id=self.viewer.id)
        tag_types = set(NewsItemTagService.get_tag_types()) if any(key.startswith("tag:") for key in layout.cards) else set()
        for key in layout.cards:
            if key in BUILTIN_CARDS or key in (board.cards or []) or (key.startswith("tag:") and key[4:] in tag_types):
                continue
            if not self._resolve(self.viewer, key):
                raise BadRequest("Choose an available dashboard card.")
        board.name, board.cards, board.shared = layout.name, layout.cards, layout.shared
        if item_id and not board.shared:
            db.session.execute(delete(LibraryPin).where(LibraryPin.item_id == item_id))
        db.session.add(board)
        db.session.commit()
        return DashboardSaved(id=board.id)
