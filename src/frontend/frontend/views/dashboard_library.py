from urllib.parse import quote

from flask import Blueprint, abort, redirect, render_template, request, url_for
from requests import RequestException

from frontend.auth import auth_required
from frontend.core_api import CoreApi
from frontend.log import logger
from frontend.utils.router_helpers import is_htmx_request


library = Blueprint("library", __name__, url_prefix="/dashboard/library")
ROOT = "/dashboard/library"


@library.errorhandler(RequestException)
def library_unavailable(_error):
    logger.exception("Could not reach the dashboard library")
    return render_template("notification/index.html", notification={"message": "Dashboard library unavailable.", "error": True}), 502


def _get(path, params=None):
    response = CoreApi().api_get_response(ROOT + path, params=params)
    if not response.ok:
        abort(response.status_code if response.status_code in {400, 401, 403, 404, 409} else 502)
    return response.json()


def navigation_context():
    # Sharing decisions must be checked against Core on every navigation.
    result = CoreApi().api_get(ROOT + "/navigation")
    return {
        "_show_sidebar": True,
        "templates": {"sidebar_template": "dashboard/sidebar.html"},
        "library_items": (result or {}).get("items", []),
        "library_unavailable": result is None,
    }


@library.get("/browse")
@auth_required()
def browse():
    result = _get("/directory", request.args)
    return render_template("dashboard/directory.html", directory=result, **navigation_context())


def assess_pins(kind):
    data = CoreApi().api_get(ROOT + "/navigation")
    return [item for item in (data or {}).get("items", []) if item["kind"] == kind]


@library.post("/items/<uuid:item_id>/pin")
@auth_required()
def pin(item_id):
    endpoint = f"{ROOT}/items/{item_id}/pin"
    api = CoreApi()
    response = api.api_delete(endpoint) if request.form.get("remove") else api.api_put(endpoint)
    if not response.ok:
        abort(404 if response.status_code == 404 else 502)
    back = request.form.get("back")
    if back in {"search", "bookmark"} and is_htmx_request():
        return render_template("dashboard/assess_pins.html", kind=back, pins=assess_pins(back))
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
    endpoint = f"/sources/{kind}/{quote(source_id, safe='')}"
    if request.method == "POST":
        api = CoreApi()
        response = api.api_put(ROOT + endpoint) if "shared" in request.form else api.api_delete(ROOT + endpoint)
        if not response.ok:
            abort(404 if response.status_code == 404 else 502)
        return redirect(url_for("base.library.sharing", kind=kind, source_id=source_id), 303)
    return render_template("dashboard/sharing.html", source=_get(endpoint), kind=kind, **navigation_context())


@library.get("/items/<uuid:item_id>")
@library.get("/items/<uuid:item_id>/card", endpoint="card")
@auth_required()
def item(item_id):
    from models.dashboard import Dashboard

    from frontend.data_persistence import DataPersistenceLayer
    from frontend.views.analyst_review_views import AnalystReviewView
    from frontend.views.story_views import StoryView

    path = f"/items/{item_id}"
    if request.endpoint == "base.library.card":
        path += "/card"
    detail = _get(path, request.args)
    if detail["kind"] == "search":
        return redirect(StoryView.get_saved_filter_links([detail])[0]["url"])
    context = navigation_context()
    if detail["kind"] == "bookmark":
        return render_template("dashboard/collection.html", collection=detail, **context)
    data = None
    if any(c["kind"] in {"assess", "analyze", "publish", "connectors"} for c in detail["cards"]):
        stats = DataPersistenceLayer().get_objects(Dashboard)
        if stats:
            data = stats[0]
    return render_template(
        "dashboard/board.html", board=detail, data=data, can_start_analyst_review=AnalystReviewView.has_permissions(), **context
    )


@library.route("/new", methods=["GET", "POST"])
@library.route("/items/<uuid:item_id>/edit", methods=["GET", "POST"])
@auth_required()
def editor(item_id=None):
    path = f"/items/{item_id}" if item_id else "/items"
    board = _get(path) if item_id else {"name": "", "cards": [], "shared": False, "owned": True}
    if not board.get("owned") or (item_id and board.get("kind") != "dashboard"):
        abort(404)
    choices = {card["key"]: card for card in _get("/options")["items"]}
    for card in board["cards"]:
        choices.setdefault(card["key"], card)
    selected = [card["key"] for card in board["cards"]]
    error = None
    if request.method == "POST":
        selected = request.form.getlist("card")
        board.update(name=request.form.get("name", ""), shared="shared" in request.form)
        payload = {"name": board["name"], "cards": selected, "shared": board["shared"]}
        api = CoreApi()
        response = api.api_put(ROOT + path, payload) if item_id else api.api_post(ROOT + path, payload)
        if response.ok:
            return redirect(url_for("base.library.item", item_id=response.json()["id"]), 303)
        if response.status_code != 400:
            abort(404 if response.status_code == 404 else 502)
        error = "Could not save this dashboard. Check its name and selected cards."
    return render_template(
        "dashboard/editor.html",
        board=board,
        choices=choices,
        selected=[key for key in selected if key in choices],
        error=error,
        **navigation_context(),
    ), 400 if error else 200


@library.post("/items/<uuid:item_id>/delete")
@auth_required()
def delete_board(item_id):
    response = CoreApi().api_delete(f"{ROOT}/items/{item_id}")
    if not response.ok:
        abort(404 if response.status_code == 404 else 502)
    return redirect(url_for("base.dashboard"), 303)
