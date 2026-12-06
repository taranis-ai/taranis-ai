from typing import Any

from flask import Blueprint, abort, request
from flask_jwt_extended import current_user
from models.base import TaranisBaseModel
from models.dashboard import DashboardLayoutInput
from pydantic import ValidationError
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError

from core.managers.auth_manager import auth_required
from core.managers.db_manager import db
from core.model.dashboard_library import LibraryItem, LibraryPin
from core.model.story import Story, StoryBookmark, StoryBookmarkStory
from core.model.user import User
from core.service.news_item_tag import NewsItemTagService


library = Blueprint("dashboard_library", __name__, url_prefix="/library")
BUILTIN_CARDS = {"assess": "Assess", "analyze": "Analyze", "publish": "Publish", "connectors": "Connectors", "pizzint": "PizzINT / DOUGHCON"}


@library.after_request
def private_response(response):
    response.cache_control.no_store = True
    return response


@library.errorhandler(IntegrityError)
def concurrent_change(_error):
    db.session.rollback()
    return {"error": "The item changed. Reload it and try again."}, 409


def _can_assess():
    return "ASSESS_ACCESS" in current_user.get_permissions()


def _visible_item(item_id: str, lock: bool = False) -> LibraryItem:
    query = select(LibraryItem).where(LibraryItem.id == item_id, or_(LibraryItem.owner_id == current_user.id, LibraryItem.shared))
    item = db.session.scalar(query.with_for_update() if lock else query)
    if item is None or (item.kind != "dashboard" and not _can_assess()):
        abort(404)
    return item


def _index_query():
    pin = select(LibraryPin.item_id).where(LibraryPin.item_id == LibraryItem.id, LibraryPin.user_id == current_user.id).exists()
    query = select(
        LibraryItem.id,
        LibraryItem.kind,
        LibraryItem.name,
        User.username.label("owner"),
        (LibraryItem.owner_id == current_user.id).label("owned"),
        pin.label("pinned"),
    ).join_from(LibraryItem, User, LibraryItem.owner_id == User.id)
    if not _can_assess():
        query = query.where(LibraryItem.kind == "dashboard")
    return query.order_by(func.lower(LibraryItem.name), User.username, LibraryItem.id), pin


def _summaries(query):
    return [dict(row) for row in db.session.execute(query).mappings()]


@library.get("/navigation")
@auth_required()
def navigation():
    query, pin = _index_query()
    owned = (LibraryItem.owner_id == current_user.id) & (LibraryItem.kind == "dashboard")
    return {"items": _summaries(query.where(owned | (LibraryItem.shared & pin)))}


@library.get("/directory")
@auth_required()
def directory():
    query, _ = _index_query()
    query = query.where(LibraryItem.shared)
    if kind := request.args.get("kind"):
        query = query.where(LibraryItem.kind == kind)
    if search := request.args.get("q", "").strip():
        query = query.where(or_(LibraryItem.name.icontains(search, autoescape=True), User.username.icontains(search, autoescape=True)))
    page = _page()
    items = _summaries(query.limit(31).offset((page - 1) * 30))
    return {"items": items[:30], "more": len(items) > 30, "page": page}


def _page():
    return max(1, min(request.args.get("page", 1, type=int), 2**31 - 1))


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


def _resolve(owner: User | None, key: str):
    if not _can_assess():
        return None
    if key.startswith("shared:"):
        item = db.session.get(LibraryItem, key.removeprefix("shared:"))
        if item is None or not item.shared or item.kind == "dashboard":
            return None
        owner = db.session.get(User, item.owner_id)
        key = f"{item.kind}:{item.source_id}"
    return _source(owner, key)


def _bookmark_stories(bookmark_id: str):
    return Story.visible_query(
        current_user,
        select(Story.id, Story.title)
        .join(StoryBookmarkStory, StoryBookmarkStory.story_id == Story.id)
        .where(StoryBookmarkStory.bookmark_id == bookmark_id),
    ).distinct()


def _source_detail(source):
    if source["kind"] == "bookmark":
        query = _bookmark_stories(source["bookmark_id"]).order_by(Story.title, Story.id)
        page = _page()
        rows = db.session.execute(query.limit(51).offset((page - 1) * 50)).mappings().all()
        return {"kind": "bookmark", "name": source["name"], "stories": [dict(row) for row in rows[:50]], "more": len(rows) > 50, "page": page}
    return source


@library.get("/options")
@auth_required()
def options():
    cards: list[dict[str, Any]] = [{"key": key, "name": name} for key, name in BUILTIN_CARDS.items()]
    cards.extend({"key": f"tag:{name}", "name": f"Trending tags · {name}"} for name in NewsItemTagService.get_tag_types())
    if _can_assess():
        own_shared = {
            (k, v) for k, v in db.session.execute(select(LibraryItem.kind, LibraryItem.source_id).filter_by(owner_id=current_user.id))
        }
        for kind, sources in (
            ("search", [(s.id, s.name) for s in current_user.get_profile().assess_saved_filters]),
            (
                "bookmark",
                db.session.execute(
                    select(StoryBookmark.id, StoryBookmark.name).filter_by(user_id=current_user.id).order_by(StoryBookmark.name)
                ),
            ),
        ):
            for source_id, name in sources:
                cards.append(
                    {"key": f"{kind}:{source_id}", "name": f"{kind.title()} · {name}", "private": (kind, source_id) not in own_shared}
                )
        query, pin = _index_query()
        for item in _summaries(query.where(LibraryItem.shared, pin, LibraryItem.kind != "dashboard")):
            cards.append({"key": f"shared:{item['id']}", "name": f"{item['kind'].title()} · {item['name']} ({item['owner']})"})
    return {"items": cards}


@library.route("/sources/<any(search,bookmark):kind>/<source_id>", methods=["GET", "PUT", "DELETE"])
@auth_required("ASSESS_ACCESS")
def share_source(kind, source_id):
    # Serialize publication against owner edits/deletion of the source.
    if kind == "bookmark" and request.method != "GET":
        db.session.execute(select(StoryBookmark.id).filter_by(id=source_id, user_id=current_user.id).with_for_update()).first()
    elif request.method != "GET":
        db.session.refresh(current_user._get_current_object(), with_for_update=True)
    source = _source(current_user, f"{kind}:{source_id}")
    if not source:
        abort(404)
    item = LibraryItem.owned_source(current_user.id, kind, source_id)
    if request.method == "PUT" and item is None:
        item = LibraryItem(owner_id=current_user.id, kind=kind, source_id=source_id, name=source["name"], shared=True)
        db.session.add(item)
    elif request.method == "DELETE" and item is not None:
        db.session.delete(item)
        item = None
    if request.method != "GET":
        db.session.commit()
    return {"name": source["name"], "shared": item is not None}


@library.route("/items/<item_id>/pin", methods=["PUT", "DELETE"])
@auth_required()
def pin_item(item_id):
    item = _visible_item(item_id, lock=True)
    if not item.shared or item.owner_id == current_user.id:
        abort(404)
    pin = db.session.get(LibraryPin, (current_user.id, item_id))
    if request.method == "PUT" and pin is None:
        db.session.add(LibraryPin(user_id=current_user.id, item_id=item_id))
    elif request.method == "DELETE" and pin is not None:
        db.session.delete(pin)
    db.session.commit()
    return {}, 200


@library.get("/items/<item_id>/card")
@auth_required("ASSESS_ACCESS")
def open_card(item_id):
    board = _visible_item(item_id)
    key = request.args.get("key", "")
    if board.kind != "dashboard" or key not in board.cards:
        abort(404)
    source = _resolve(db.session.get(User, board.owner_id), key)
    if not source:
        abort(404)
    return _source_detail(source)


@library.get("/items/<item_id>")
@auth_required()
def open_item(item_id):
    item = _visible_item(item_id)
    owner = db.session.get(User, item.owner_id)
    if item.kind != "dashboard":
        source = _source(owner, f"{item.kind}:{item.source_id}")
        if not source:
            abort(404)
        return _source_detail(source)

    clusters = {}
    if any(key.startswith("tag:") for key in item.cards):
        days = current_user.get_profile().dashboard.trending_cluster_days
        clusters = {c["name"]: c for c in NewsItemTagService.get_largest_tag_types(days).values()}
    cards = []
    for key in item.cards:
        if key in BUILTIN_CARDS:
            card = {"kind": key, "name": BUILTIN_CARDS[key]}
        elif key.startswith("tag:"):
            tag = key.removeprefix("tag:")
            card = {"kind": "tag", "name": tag, "cluster": clusters.get(tag)}
        elif source := _resolve(owner, key):
            card = {"kind": source["kind"], "name": source["name"]}
            if source["kind"] == "bookmark":
                card["count"] = db.session.scalar(select(func.count()).select_from(_bookmark_stories(source["bookmark_id"]).subquery()))
        elif item.owner_id == current_user.id:
            card = {"kind": "unavailable", "name": "Unavailable card"}
        else:
            continue
        cards.append({"key": key, **card})
    return {
        "kind": "dashboard",
        "id": item.id,
        "name": item.name,
        "owned": item.owner_id == current_user.id,
        "shared": item.shared,
        "cards": cards,
    }


@library.post("/items")
@library.route("/items/<item_id>", methods=["PUT", "DELETE"])
@auth_required()
def write_dashboard(item_id=None):
    board = _visible_item(item_id, lock=True) if item_id else LibraryItem(kind="dashboard", owner_id=current_user.id)
    if board.kind != "dashboard" or board.owner_id != current_user.id:
        abort(404)
    if request.method == "DELETE":
        db.session.delete(board)
        db.session.commit()
        return {}, 200
    try:
        layout = DashboardLayoutInput.model_validate(request.get_json())
    except ValidationError as exc:
        return TaranisBaseModel.validation_error_response(exc, prefix="Invalid dashboard"), 400
    tag_types = set(NewsItemTagService.get_tag_types()) if any(key.startswith("tag:") for key in layout.cards) else set()
    for key in layout.cards:
        if key in BUILTIN_CARDS or key in (board.cards or []) or (key.startswith("tag:") and key[4:] in tag_types):
            continue
        if not _resolve(current_user, key):
            abort(400, "Choose an available dashboard card.")
    board.name, board.cards, board.shared = layout.name, layout.cards, layout.shared
    if item_id and not board.shared:
        db.session.execute(delete(LibraryPin).where(LibraryPin.item_id == item_id))
    db.session.add(board)
    db.session.commit()
    return {"id": board.id}, 200 if item_id else 201
