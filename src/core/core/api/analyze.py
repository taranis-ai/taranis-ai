from collections.abc import Callable

from flask import Blueprint, Flask, abort, g, jsonify, make_response, request
from flask.typing import ResponseReturnValue
from flask.views import MethodView
from flask_jwt_extended import current_user

from core.api.utils import request_id_list
from core.config import Config
from core.log import logger
from core.managers import asset_manager, queue_manager
from core.managers.auth_manager import AUTH_ERROR, auth_required
from core.managers.db_manager import TRANSACTION_ERRORS, db
from core.managers.realtime_publisher import realtime_publisher
from core.model import report_item, report_item_type
from core.model.revision import ReportRevision
from core.service.cache_invalidation import SCOPE_PUBLISH_VIEWS, SCOPE_REPORT_VIEWS, invalidate_frontend_cache_on_success
from core.service.cti import CTIService
from core.service.product import ProductService
from core.service.report_publish_workflow import ReportPublishWorkflowService


class ReportTypes(MethodView):
    def get(self):
        return report_item_type.ReportItemType.get_all_for_user_api(user=current_user)


class ReportEditor(MethodView):
    def get(self, report_item_id: str):
        return report_item.ReportItem.get_editor_for_api(report_item_id, current_user)


class ReportStories(MethodView):
    def get(self, report_item_id: str):
        return report_item.ReportItem.get_story_ids(report_item_id, current_user)

    def put(self, report_item_id: str):
        request_data = request.json
        if not isinstance(request_data, list):
            logger.warning("No data in request")
            return {"error": "No data in request"}, 400
        response, status = report_item.ReportItem.set_stories(report_item_id, request_data, current_user)
        invalidate_frontend_cache_on_success(
            status,
            scopes=(SCOPE_REPORT_VIEWS,),
            object_ids={"report": report_item_id},
        )
        return make_response(jsonify(response), status)

    def post(self, report_item_id: str):
        request_data = request.json
        if not isinstance(request_data, list):
            logger.warning("No data in request")
            return {"error": "No data in request"}, 400
        response, status = report_item.ReportItem.add_stories(report_item_id, request_data, current_user)
        invalidate_frontend_cache_on_success(
            status,
            scopes=(SCOPE_REPORT_VIEWS,),
            object_ids={"report": report_item_id},
        )
        return make_response(jsonify(response), status)


class ReportItem(MethodView):
    def get(self, report_item_id: str | None = None):
        if report_item_id:
            return g.analyze_report
        filter_keys = ["search", "completed", "range", "order", "group", "page", "limit", "story_id", "report_item_type_id"]
        filter_args: dict[str, str | int] = {k: v for k, v in request.args.items() if k in filter_keys}

        return g.analyze_visible_reports(filter_args)

    def post(self):
        try:
            if not request.json:
                logger.debug("No data in request")
                return {"error": "No data in request"}, 400
            new_report_item, status = report_item.ReportItem.add(request.json, current_user)
            if status != 200 or not isinstance(new_report_item, report_item.ReportItem):
                return make_response(jsonify(new_report_item), status)
        except TRANSACTION_ERRORS:
            raise
        except Exception as ex:
            logger.exception("Error adding report item: %s", ex)
            return {"error": "Error adding report item"}, 400
        if status == 401:
            return abort(401, "Unauthorized")
        if status == 200 and new_report_item:
            asset_manager.report_item_changed(new_report_item)
            realtime_publisher.report_item_changed(new_report_item.id, current_user.organization_id, "created")
            invalidate_frontend_cache_on_success(status, scopes=(SCOPE_REPORT_VIEWS,))

        return make_response(
            jsonify({"message": "New report item created", "id": new_report_item.id, "report": new_report_item.to_detail_dict()}),
            status,
        )

    def put(self, report_item_id: str | None = None):
        if not report_item_id:
            return {"error": "No report_item_id provided"}, 400
        request_data = request.json
        if not request_data:
            logger.debug("No data in request")
            return {"error": "No data in request"}, 400
        updated_report, status = report_item.ReportItem.update_report_item(report_item_id, request_data, current_user)
        if status != 200:
            return make_response(jsonify(updated_report), status)
        realtime_publisher.report_item_changed(report_item_id, current_user.organization_id)
        _, publish_error = ProductService.autopublish_product(report_item_id, current_user, from_report_save=True)
        invalidate_frontend_cache_on_success(
            status,
            scopes=(SCOPE_REPORT_VIEWS, SCOPE_PUBLISH_VIEWS),
            object_ids={"report": report_item_id},
        )

        response = {"message": "Report item updated", "id": updated_report.get("id"), "report": updated_report}
        if publish_error and publish_error[1] == 403:
            response["warning"] = (
                "Report saved. Automatic publishing was skipped for a linked product because you can't read all of its reports or stories."
            )
        elif publish_error:
            response["warning"] = "Report saved. Automatic publishing could not be scheduled for all linked products."
        return response, status

    def delete(self, report_item_id: str | None = None):
        if not report_item_id:
            return {"error": "No report_item_id provided"}, 400
        result, code = report_item.ReportItem.delete(report_item_id, current_user)
        if code == 200:
            realtime_publisher.report_item_changed(report_item_id, current_user.organization_id, "deleted")
            invalidate_frontend_cache_on_success(
                code,
                scopes=(SCOPE_REPORT_VIEWS,),
                object_ids={"report": report_item_id},
            )
        return make_response(jsonify(result), code)


class ReportItemCTI(MethodView):
    def get(self, report_item_id: str):
        return CTIService.get_report_cti(report_item_id, current_user)


class ReportItemPublishProduct(MethodView):
    def post(self):
        response, status = ReportPublishWorkflowService.create_and_publish(request.json, current_user)
        return make_response(jsonify(response), status)


class ReportBotActions(MethodView):
    def post(self):
        bot_id, report_ids = g.analyze_bot_action
        response, code = queue_manager.queue_manager.execute_bot_task(
            bot_id=bot_id,
            filter={"report_ids": report_ids},
            user_id=current_user.id,
        )
        invalidate_frontend_cache_on_success(code, scopes=(SCOPE_REPORT_VIEWS,))
        return response, code


class CloneReportItem(MethodView):
    def post(self, report_item_id: str):
        try:
            result, status = report_item.ReportItem.clone(report_item_id, current_user)
        except Exception as ex:
            logger.exception("Error cloning report item: %s", ex)
            return {"error": "Error cloning report item"}, 400
        if status == 200:
            realtime_publisher.report_item_changed(result["id"], current_user.organization_id, "created")
            invalidate_frontend_cache_on_success(status, scopes=(SCOPE_REPORT_VIEWS,))

        return make_response(jsonify(result), status)


class ReportItemRevisions(MethodView):
    def get(self, report_item_id: str):
        """Get all revisions for a report item"""
        revisions = (
            db.session.execute(
                db.select(ReportRevision).filter(ReportRevision.report_item_id == report_item_id).order_by(ReportRevision.revision.desc())
            )
            .scalars()
            .all()
        )

        return {
            "total_count": len(revisions),
            "items": [
                {
                    "id": rev.id,
                    "revision": rev.revision,
                    "created_at": rev.created_at.isoformat() if rev.created_at else None,
                    "created_by": rev.created_by.username if rev.created_by else None,
                    "created_by_id": rev.created_by_id,
                    "note": rev.note,
                }
                for rev in revisions
            ],
        }, 200


class ReportItemRevisionData(MethodView):
    def get(self, report_item_id: str, revision_number: int):
        """Get data for a specific revision"""
        if revision := db.session.execute(
            db.select(ReportRevision)
            .filter(ReportRevision.report_item_id == report_item_id)
            .filter(ReportRevision.revision == revision_number)
        ).scalar_one_or_none():
            return {
                "id": revision.id,
                "revision": revision.revision,
                "created_at": revision.created_at.isoformat() if revision.created_at else None,
                "created_by": revision.created_by.username if revision.created_by else None,
                "created_by_id": revision.created_by_id,
                "note": revision.note,
                "data": revision.data_for_api(),
            }, 200

        return {"error": "Revision not found"}, 404


def _scope_reports():
    def visible_reports(filter_args):
        return report_item.ReportItem.get_all_for_api(filter_args=filter_args, with_count=True, user=current_user)

    g.analyze_visible_reports = visible_reports


def _load_readable_report():
    report_id = (request.view_args or {})["report_item_id"]
    data, status = report_item.ReportItem.get_for_api(report_id, current_user)
    if status != 200:
        return data, status
    g.analyze_report = data


def _check_bot_reports():
    payload = request.get_json(silent=True) or {}
    bot_id = payload.get("bot_id")
    if not bot_id:
        return {"error": "No bot_id provided"}, 400
    report_ids = request_id_list(payload, "report_id", "report_ids")
    if not report_ids:
        return {"error": "No report_id provided"}, 400
    for report_id in report_ids:
        report = report_item.ReportItem.get(report_id)
        if not report or not report.access_allowed(current_user, require_write_access=True):
            return {"error": "User does not have write access to all requested reports"}, 403
    g.analyze_bot_action = bot_id, report_ids


_PUBLISH_PERMISSIONS = ["ANALYZE_CREATE", "PUBLISH_CREATE", "PUBLISH_PRODUCT"]


def _check_publish():
    # auth_required(list) uses ANY. This workflow requires ALL three.
    if not set(_PUBLISH_PERMISSIONS).issubset(current_user.get_permissions()):
        return {"error": "forbidden"}, 403


def _require(permissions: str | list[str], check: Callable[[], ResponseReturnValue | None] | None = None):
    @auth_required(permissions)
    def authorize():
        # A missing user means unrestricted access to some internal model methods.
        if not current_user:
            return AUTH_ERROR
        if check is not None:
            return check()

    return authorize


_read = _require("ANALYZE_ACCESS")
_create = _require("ANALYZE_CREATE")
_update = _require("ANALYZE_UPDATE")
# ReportItem.delete reloads the report and checks write ACL and TLP immediately before mutation.
_delete = _require("ANALYZE_DELETE")
_read_report = _require("ANALYZE_ACCESS", _load_readable_report)
# Collection PUT and DELETE are routed by MethodView and return 400 after authorization.
_collection = {
    "GET": _require("ANALYZE_ACCESS", _scope_reports),
    "POST": _create,
    "PUT": _update,
    "DELETE": _delete,
}
_detail = {"GET": _read_report, "PUT": _update, "DELETE": _delete}
ANALYZE_POLICIES = {
    "analyze.report_items": _collection,
    "analyze.reports": _collection,
    "analyze.report_item": _detail,
    "analyze.report": _detail,
    "analyze.report_types": {"GET": _read},
    "analyze.report_editor": {"GET": _read},
    "analyze.report_item_cti": {"GET": _read},
    "analyze.report_item_revisions": {"GET": _read_report},
    "analyze.report_item_revision_data": {"GET": _read_report},
    "analyze.report_stories": {"GET": _read, "PUT": _update, "POST": _update},
    "analyze.clone_report_item": {"POST": _create},
    "analyze.report_bot_actions": {"POST": _require("ANALYZE_UPDATE", _check_bot_reports)},
    "analyze.report_items_publish_product": {"POST": _require(_PUBLISH_PERMISSIONS, _check_publish)},
}


def _authorize_analyze():
    if request.method == "OPTIONS" and getattr(request.url_rule, "provide_automatic_options", False):
        return None
    method = "GET" if request.method == "HEAD" else request.method
    policy = ANALYZE_POLICIES.get(request.endpoint or "", {}).get(method)
    if policy is None:
        logger.error("Missing Analyze policy for %s %s", request.method, request.endpoint)
        return {"error": "forbidden"}, 403
    return policy()


def initialize(app: Flask):
    analyze_bp = Blueprint("analyze", __name__, url_prefix=f"{Config.APPLICATION_ROOT}api/analyze")
    analyze_bp.before_request(_authorize_analyze)

    analyze_bp.add_url_rule("/report-types", view_func=ReportTypes.as_view("report_types"))
    analyze_bp.add_url_rule("/report-editors/<string:report_item_id>", view_func=ReportEditor.as_view("report_editor"))
    analyze_bp.add_url_rule("/report-items", view_func=ReportItem.as_view("report_items"))
    analyze_bp.add_url_rule(
        "/report-items/publish-product",
        view_func=ReportItemPublishProduct.as_view("report_items_publish_product"),
    )
    analyze_bp.add_url_rule("/report-items/botactions", view_func=ReportBotActions.as_view("report_bot_actions"))
    analyze_bp.add_url_rule("/reports", view_func=ReportItem.as_view("reports"))
    analyze_bp.add_url_rule(
        "/report-items/<string:report_item_id>",
        view_func=ReportItem.as_view("report_item"),
        methods=["GET", "PUT", "DELETE"],
    )
    analyze_bp.add_url_rule("/report-items/<string:report_item_id>/cti", view_func=ReportItemCTI.as_view("report_item_cti"))
    analyze_bp.add_url_rule(
        "/report/<string:report_item_id>",
        view_func=ReportItem.as_view("report"),
        methods=["GET", "PUT", "DELETE"],
    )
    analyze_bp.add_url_rule("/report-items/<string:report_item_id>/clone", view_func=CloneReportItem.as_view("clone_report_item"))
    analyze_bp.add_url_rule("/report-items/<string:report_item_id>/stories", view_func=ReportStories.as_view("report_stories"))
    analyze_bp.add_url_rule("/report-items/<string:report_item_id>/revisions", view_func=ReportItemRevisions.as_view("report_item_revisions"))
    analyze_bp.add_url_rule(
        "/report-items/<string:report_item_id>/revisions/<int:revision_number>",
        view_func=ReportItemRevisionData.as_view("report_item_revision_data"),
    )

    app.register_blueprint(analyze_bp)
