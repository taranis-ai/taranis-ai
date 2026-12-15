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
from werkzeug.exceptions import BadRequest, Conflict, NotFound

from core.managers.db_manager import db
from core.model.dashboard_library import DashboardRevision, LibraryItem, LibraryPin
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

    def _sources(self, owner_id: str, keys: list[str]) -> dict[str, dict[str, Any]]:
        if not self.can_assess:
            return {}

        # Direct cards belong to the dashboard owner. Only a live share can point to another owner.
        refs = {key: (owner_id, key) for key in keys if key.startswith(("search:", "bookmark:"))}
        shared_ids = [key.removeprefix("shared:") for key in keys if key.startswith("shared:")]
        if shared_ids:
            shares = select(LibraryItem).where(LibraryItem.id.in_(shared_ids), LibraryItem.shared, LibraryItem.kind != "dashboard")
            for item in db.session.scalars(shares):
                refs[f"shared:{item.id}"] = (item.owner_id, f"{item.kind}:{item.source_id}")

        sources = {}
        search_owners = {user_id for user_id, key in refs.values() if key.startswith("search:")}
        if search_owners:
            for owner in User.get_bulk(list(search_owners)):
                for search in owner.get_profile().assess_saved_filters:
                    sources[owner.id, f"search:{search.id}"] = {"kind": "search", "name": search.name, "filters": search.filters}

        bookmark_ids = [key.removeprefix("bookmark:") for _, key in refs.values() if key.startswith("bookmark:")]
        if bookmark_ids:
            bookmarks = select(StoryBookmark.user_id, StoryBookmark.id, StoryBookmark.name).where(StoryBookmark.id.in_(bookmark_ids))
            for user_id, bookmark_id, name in db.session.execute(bookmarks):
                sources[user_id, f"bookmark:{bookmark_id}"] = {"kind": "bookmark", "name": name, "bookmark_id": bookmark_id}
        return {key: sources[ref] for key, ref in refs.items() if ref in sources}

    def _bookmark_counts(self, sources):
        ids = [source["bookmark_id"] for source in sources.values() if source["kind"] == "bookmark"]
        if not ids:
            return {}
        query = (
            select(StoryBookmarkStory.bookmark_id, func.count())
            .join(Story, Story.id == StoryBookmarkStory.story_id)
            .where(StoryBookmarkStory.bookmark_id.in_(ids))
            .group_by(StoryBookmarkStory.bookmark_id)
        )
        return dict(db.session.execute(Story.visible_query(self.viewer, query)).all())

    def _source_detail(self, owner_id: str, key: str, page: int):
        source = self._sources(owner_id, [key]).get(key)
        if not source:
            raise NotFound()
        if source["kind"] == "bookmark":
            query = Story.visible_query(
                self.viewer,
                select(Story.id, Story.title)
                .join(StoryBookmarkStory, StoryBookmarkStory.story_id == Story.id)
                .where(StoryBookmarkStory.bookmark_id == source["bookmark_id"])
                .order_by(Story.title, Story.id),
            )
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
        if shared is not None:
            # Match bookmark deletion and quick-save lock order.
            db.session.refresh(self.viewer, ["profile"], with_for_update=True)
            if kind == "bookmark":
                db.session.scalar(select(StoryBookmark.id).filter_by(id=source_id, user_id=self.viewer.id).with_for_update())
        key = f"{kind}:{source_id}"
        source = self._sources(self.viewer.id, [key]).get(key)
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
        return self._source_detail(board.owner_id, key, page)

    def open_item(self, item_id: str, page: int, history: bool = False):
        item = self._visible_item(item_id)
        if item.kind != "dashboard":
            return self._source_detail(item.owner_id, f"{item.kind}:{item.source_id}", page)

        sources = self._sources(item.owner_id, item.cards)
        counts = self._bookmark_counts(sources)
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
            elif source := sources.get(key):
                card = {"kind": source["kind"], "name": source["name"]}
                if source["kind"] == "bookmark":
                    card["count"] = counts.get(source["bookmark_id"], 0)
            elif item.owner_id == self.viewer.id:
                card = {"kind": "unavailable", "name": "Unavailable card"}
            else:
                continue
            cards.append({"key": key, **card})
        detail = {
            "kind": "dashboard",
            "id": item.id,
            "name": item.name,
            "owned": item.owner_id == self.viewer.id,
            "shared": item.shared,
            "cards": cards,
            "revision": item.revision,
        }
        if history and item.owner_id == self.viewer.id:
            versions = select(DashboardRevision.layout).filter_by(dashboard_id=item.id).order_by(DashboardRevision.revision)
            detail["history"] = db.session.scalars(versions).all()
        return DashboardLibraryDetail.model_validate(detail)

    def _owned_dashboard(self, item_id: str, revision: int | None) -> LibraryItem:
        board = self._visible_item(item_id)
        if board.kind != "dashboard" or board.owner_id != self.viewer.id:
            raise NotFound()
        if revision is None or revision < 1:
            raise BadRequest("A positive dashboard revision is required.")
        if board.revision != revision:
            raise Conflict()
        return board

    def delete_dashboard(self, item_id: str, revision: int | None) -> None:
        db.session.delete(self._owned_dashboard(item_id, revision))
        db.session.commit()

    def save_dashboard(self, item_id: str | None, layout: DashboardLayoutInput) -> DashboardSaved:
        board = self._owned_dashboard(item_id, layout.revision) if item_id else LibraryItem(kind="dashboard", owner_id=self.viewer.id)
        new_cards = [key for key in layout.cards if key not in board.cards and key not in BUILTIN_CARDS]
        if any(key.startswith("search:") for key in new_cards):
            # Keep the source present until the new reference commits, including on board creation.
            db.session.refresh(self.viewer, ["profile"], with_for_update=True)
        available = set(self._sources(self.viewer.id, new_cards))
        if any(key.startswith("tag:") for key in new_cards):
            available.update(f"tag:{name}" for name in NewsItemTagService.get_tag_types())
        if not available.issuperset(new_cards):
            raise BadRequest("Choose an available dashboard card.")
        unsharing = board.shared and not layout.shared
        board.set_layout(layout.name, layout.cards, layout.shared)
        db.session.add(board)
        db.session.flush()
        if unsharing:
            db.session.execute(delete(LibraryPin).where(LibraryPin.item_id == item_id))
        saved = DashboardSaved(id=board.id, revision=board.revision)
        db.session.commit()
        return saved
