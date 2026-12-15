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
def library_unavailable(error):
    if isinstance(error, HTTPError) and error.response is not None and error.response.status_code in {400, 401, 403, 404, 409}:
        return current_app.handle_http_exception(default_exceptions[error.response.status_code]())

    logger.warning(f"Dashboard library request failed ({type(error).__name__})")
    notification = {"message": "Dashboard library unavailable.", "error": True}
    inline_pin = request.endpoint == "base.library.pin" and is_htmx_request()
    return render_template("notification/index.html", notification=notification, oob=not inline_pin), 502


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
    if not response.ok:
        status = 404 if response.status_code == 404 else 502
        if not is_htmx_request():
            abort(status)
        notification = {"message": "Could not update pinned items. Reload and try again.", "error": True}
        return render_template("notification/index.html", notification=notification, oob=False), status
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
        if not response.ok:
            abort(404 if response.status_code == 404 else 502)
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
        return redirect(StoryView.get_saved_filter_links([detail.model_dump()])[0]["url"])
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
    board = persistence.get_required_object(DashboardLibraryDetail, str(item_id)) if item_id else None
    if board and (not board.owned or board.kind != "dashboard"):
        abort(404)
    options = persistence.get_required_object(DashboardCardOptions)
    choices = {card.key: card.model_dump() for card in options.items}
    selected = []
    if board:
        for card in board.cards:
            selected.append(card.key)
            choices.setdefault(card.key, card.model_dump())
    name = board.name if board else ""
    shared = board.shared if board else False
    error = None
    if request.method == "POST":
        selected = request.form.getlist("card")
        name, shared = request.form.get("name", ""), "shared" in request.form
        try:
            layout = DashboardLayoutInput(name=name, shared=shared, cards=selected)
        except ValidationError:
            error = "Could not save this dashboard. Check its name and selected cards."
        else:
            response = persistence.update_object(layout, str(item_id)) if item_id else persistence.store_object(layout)
            if response.ok:
                return redirect(url_for("base.library.item", item_id=DashboardSaved.model_validate(response.json()).id), 303)
            if response.status_code != 400:
                abort(404 if response.status_code == 404 else 502)
            error = "Could not save this dashboard. Check its name and selected cards."
    return render_template(
        "dashboard/editor.html",
        board={"id": item_id, "name": name, "shared": shared},
        choices=choices,
        selected=[key for key in selected if key in choices],
        error=error,
        **navigation_context(),
    ), 400 if error else 200


@library.post("/items/<uuid:item_id>/delete")
@auth_required()
def delete_board(item_id):
    response = DataPersistenceLayer().delete_object(DashboardLibraryDetail, str(item_id))
    if not response.ok:
        abort(404 if response.status_code == 404 else 502)
    return redirect(url_for("base.dashboard"), 303)
