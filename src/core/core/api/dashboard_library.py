from flask import Blueprint, jsonify, request
from flask_jwt_extended import current_user
from models.dashboard import DashboardLayoutInput, DashboardLibraryResource
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from core.managers.auth_manager import auth_required
from core.managers.db_manager import db
from core.service.cache_invalidation import invalidate_frontend_cache_on_success
from core.service.dashboard_library import DashboardLibraryService


library = Blueprint("dashboard_library", __name__, url_prefix="/library")


@library.after_request
def private_response(response):
    response.cache_control.private = True
    response.cache_control.no_cache = True
    if request.method in {"POST", "PUT", "DELETE"}:
        invalidate_frontend_cache_on_success(response.status_code, models=(DashboardLibraryResource._model_name,))
    return response


@library.errorhandler(IntegrityError)
def concurrent_change(_error):
    db.session.rollback()
    return {"error": "The item changed. Reload it and try again."}, 409


def _service():
    return DashboardLibraryService(current_user._get_current_object())


def _page():
    return max(1, min(request.args.get("page", 1, type=int), 2**31 - 1))


@library.get("/navigation")
@auth_required()
def navigation():
    return _service().navigation().model_dump(mode="json")


@library.get("/directory")
@auth_required()
def directory():
    result = _service().directory(request.args.get("kind", ""), request.args.get("q", "").strip(), _page())
    return result.model_dump(mode="json")


@library.get("/options")
@auth_required()
def options():
    return _service().options().model_dump(mode="json", exclude_unset=True)


@library.route("/sources/<any(search,bookmark):kind>/<source_id>", methods=["GET", "PUT", "DELETE"])
@auth_required("ASSESS_ACCESS")
def share_source(kind, source_id):
    shared = {"GET": None, "HEAD": None, "PUT": True, "DELETE": False}[request.method]
    return _service().share_source(kind, source_id, shared).model_dump(mode="json")


@library.route("/items/<item_id>/pin", methods=["PUT", "DELETE"])
@auth_required()
def pin_item(item_id):
    _service().pin_item(item_id, pinned=request.method == "PUT")
    return {}, 200


def _detail_response(detail):
    response = jsonify(detail.model_dump(mode="json", exclude_unset=True, exclude_none=False))
    response.add_etag()
    return response.make_conditional(request)


@library.get("/items/<item_id>/card")
@auth_required("ASSESS_ACCESS")
def open_card(item_id):
    return _detail_response(_service().open_card(item_id, request.args.get("key", ""), _page()))


@library.get("/items/<item_id>")
@auth_required()
def open_item(item_id):
    return _detail_response(_service().open_item(item_id, _page()))


@library.post("/items")
@library.put("/items/<item_id>")
@auth_required()
def write_dashboard(item_id=None):
    try:
        layout = DashboardLayoutInput.model_validate(request.get_json())
    except ValidationError as exc:
        return DashboardLayoutInput.validation_error_response(exc, prefix="Invalid dashboard"), 400
    return _service().save_dashboard(item_id, layout).model_dump(), 200 if item_id else 201


@library.delete("/items/<item_id>")
@auth_required()
def delete_dashboard(item_id):
    _service().delete_dashboard(item_id)
    return {}, 200
