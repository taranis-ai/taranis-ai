from urllib.parse import quote

from flask import Blueprint, abort, current_app, redirect, render_template, request, url_for
from models.dashboard import (
    Dashboard,
    DashboardCardOptions,
    DashboardDirectory,
    DashboardLayoutInput,
    DashboardLibraryDetail,
    DashboardNavigation,
    DashboardSaved,
    DashboardSourceSharing,
)
from pydantic import ValidationError
from requests import HTTPError, RequestException
from werkzeug.exceptions import default_exceptions

from frontend.auth import auth_required
from frontend.data_persistence import DataPersistenceLayer
from frontend.log import logger
from frontend.utils.router_helpers import is_htmx_request


library = Blueprint("library", __name__, url_prefix="/dashboard/library")


@library.errorhandler(ValidationError)
@library.errorhandler(RequestException)
def library_error(error):
    status = error.response.status_code if isinstance(error, HTTPError) and error.response is not None else 502
    inline_pin = request.endpoint == "base.library.pin" and is_htmx_request()
    if status not in {400, 401, 403, 404, 409}:
        logger.warning(f"Dashboard library request failed ({type(error).__name__})")
        status, message = 502, "Dashboard library unavailable."
    elif request.method != "POST":
        return current_app.handle_http_exception(default_exceptions[status]())
    elif status == 409:
        message = "The item changed. Reload and try again."
    elif inline_pin:
        message = "Could not update pinned items. Reload and try again."
    else:
        return default_exceptions[status]()
    return render_template("notification/index.html", notification={"message": message, "error": True}, oob=not inline_pin), status


def _navigation():
    try:
        return DataPersistenceLayer().get_required_object(DashboardNavigation)
    except (RequestException, ValidationError) as exc:
        if isinstance(exc, RequestException) and exc.response is not None and exc.response.status_code in {401, 403}:
            abort(exc.response.status_code)
        logger.warning("Could not load dashboard navigation")
        return None


def navigation_context():
    navigation = _navigation()
    return {
        "_show_sidebar": True,
        "templates": {"sidebar_template": "dashboard/sidebar.html"},
        "library_items": navigation.items if navigation else [],
        "library_unavailable": navigation is None,
    }


@library.get("/browse")
@auth_required()
def browse():
    params = {key: request.args[key] for key in ("q", "kind", "page") if request.args.get(key)}
    directory = DataPersistenceLayer().get_required_object(DashboardDirectory, params=params)
    return render_template("dashboard/directory.html", directory=directory, **navigation_context())


def assess_pins(kind):
    navigation = _navigation()
    return [item for item in navigation.items if item.kind == kind] if navigation else None


@library.post("/items/<uuid:item_id>/pin")
@auth_required()
def pin(item_id):
    persistence = DataPersistenceLayer()
    pin_id = f"{item_id}/pin"
    if request.form.get("remove"):
        response = persistence.delete_object(DashboardLibraryDetail, pin_id)
    else:
        response = persistence.update_object(DashboardLibraryDetail, pin_id)
    response.raise_for_status()
    back = request.form.get("back")
    if back in {"search", "bookmark"} and is_htmx_request():
        pins = assess_pins(back)
        if pins is None:
            notification = {"message": "Pins updated. Reload to refresh the list.", "error": True}
            return render_template("notification/index.html", notification=notification, oob=False), 502
        return render_template("dashboard/assess_pins.html", kind=back, pins=pins)
    if back == "bookmark":
        return redirect(url_for("assess.bookmarks"), 303)
    if back == "search":
        return redirect(url_for("base.library.browse", kind="search"), 303)
    return redirect(
        url_for("base.library.browse", kind=request.args.get("kind"), q=request.args.get("q"), page=request.args.get("page")), 303
    )


@library.route("/sources/<any(search,bookmark):kind>/<source_id>", methods=["GET", "POST"])
@auth_required("ASSESS_ACCESS")
def sharing(kind, source_id):
    source_key = f"{kind}/{quote(source_id, safe='')}"
    persistence = DataPersistenceLayer()
    if request.method == "POST":
        if "shared" in request.form:
            response = persistence.update_object(DashboardSourceSharing, source_key)
        else:
            response = persistence.delete_object(DashboardSourceSharing, source_key)
        response.raise_for_status()
        return redirect(url_for("base.library.sharing", kind=kind, source_id=source_id), 303)
    return render_template(
        "dashboard/sharing.html",
        source=persistence.get_required_object(DashboardSourceSharing, source_key),
        kind=kind,
        **navigation_context(),
    )


@library.get("/items/<uuid:item_id>")
@library.get("/items/<uuid:item_id>/card", endpoint="card")
@auth_required()
def item(item_id):
    from frontend.views.analyst_review_views import AnalystReviewView
    from frontend.views.story_views import StoryView

    persistence = DataPersistenceLayer()
    source_key = str(item_id)
    params: dict[str, int | str] = {"page": request.args.get("page", 1, type=int)}
    if request.endpoint == "base.library.card":
        source_key += "/card"
        params["key"] = request.args.get("key", "")
    detail = persistence.get_required_object(DashboardLibraryDetail, source_key, params)
    if detail.kind == "search":
        criteria = StoryView._filter_payload_to_request_params(detail.filters)
        if not criteria:
            abort(404)
        return redirect(StoryView._build_assess_filters_url(criteria))
    context = navigation_context()
    if detail.kind == "bookmark":
        return render_template("dashboard/collection.html", collection=detail, **context)
    data = None
    if any(card.kind in {"assess", "analyze", "publish", "connectors"} for card in detail.cards):
        try:
            data = persistence.get_first(Dashboard)
        except ValueError:
            logger.warning("Could not load dashboard statistics")
    return render_template(
        "dashboard/board.html", board=detail, data=data, can_start_analyst_review=AnalystReviewView.has_permissions(), **context
    )


@library.route("/new", methods=["GET", "POST"])
@library.route("/items/<uuid:item_id>/edit", methods=["GET", "POST"])
@auth_required()
def editor(item_id=None):
    persistence = DataPersistenceLayer()
    status = 200
    name = request.form.get("name", "")
    shared = "shared" in request.form
    selected = request.form.getlist("card")
    revision = request.form.get("revision", type=int) if item_id else None
    if request.method == "POST":
        try:
            layout = DashboardLayoutInput(name=name, shared=shared, cards=selected, revision=revision)
        except ValidationError:
            status = 400
        else:
            response = persistence.update_object(layout, str(item_id)) if item_id else persistence.store_object(layout)
            if response.status_code not in {400, 409}:
                response.raise_for_status()
                return redirect(url_for("base.library.item", item_id=DashboardSaved.model_validate(response.json()).id), 303)
            status = response.status_code

    board = persistence.get_required_object(DashboardLibraryDetail, str(item_id), params={"history": 1}) if item_id else None
    if board and (not board.owned or board.kind != "dashboard"):
        abort(404)
    options = persistence.get_required_object(DashboardCardOptions)
    choices = {card.key: card.model_dump() for card in options.items}
    if board:
        if request.method != "POST":
            name, shared, revision = board.name, board.shared, board.revision
            selected = [card.key for card in board.cards]
        for card in board.cards:
            choices.setdefault(card.key, card.model_dump())
    return render_template(
        "dashboard/editor.html",
        board={"id": item_id, "name": name, "shared": shared, "revision": revision},
        history=board.history if board else [],
        choices=choices,
        selected=[key for key in selected if key in choices],
        status=status,
        **navigation_context(),
    ), status


@library.post("/items/<uuid:item_id>/delete")
@auth_required()
def delete_board(item_id):
    params = {"revision": request.form.get("revision", type=int)}
    DataPersistenceLayer().delete_object(DashboardLibraryDetail, str(item_id), params).raise_for_status()
    return redirect(url_for("base.dashboard"), 303)
