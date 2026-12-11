from functools import wraps

from flask import Blueprint, Flask, g, make_response, request
from flask.views import MethodView
from flask_jwt_extended import current_user
from flask_openapi import validate_request
from models.base import TaranisBaseModel
from models.task import TaskHistoryFilter, TaskRunFilter, TaskSubmission, UserTaskFilter
from pydantic import ValidationError

from core.config import Config
from core.log import logger
from core.managers.auth_manager import api_key_or_auth_required, api_key_required, auth_required
from core.service.task import TaskService


def task_validation_error(error: ValidationError):
    if request.method == "POST":
        return make_response({"error": TaskSubmission.format_validation_errors(error)}, 400)
    return make_response(TaranisBaseModel.validation_error_response(error, "Invalid query parameters"), 400)


def _require_json_object(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        # shortcut: flask-openapi also parses JSON strings, remove this guard when it requires an object.
        if not isinstance(request.get_json(silent=True), dict):
            return {"error": "No data provided"}, 400
        return view(*args, **kwargs)

    return wrapper


class Task(MethodView):
    @api_key_or_auth_required("CONFIG_OSINT_SOURCE_ACCESS")
    @validate_request()
    def get(self, query: TaskHistoryFilter):
        filter_args = query.model_dump(exclude={"fetch_all"})
        if query.fetch_all:
            filter_args["fetch_all"] = "true"
        return TaskService.get_tasks(filter_args=filter_args, user=g.authenticated_user)

    @api_key_required
    @_require_json_object
    @validate_request()
    def post(self, body: TaskSubmission):
        logger.debug(f"Received task result with id {body.id} and status {body.status}")
        return TaskService.save_task_result(body)

    @api_key_or_auth_required("CONFIG_OSINT_SOURCE_UPDATE")
    def delete(self):
        return {"error": "No task_id provided"}, 400


class TaskDetail(MethodView):
    @api_key_or_auth_required("CONFIG_OSINT_SOURCE_ACCESS")
    def get(self, task_id: str):
        return TaskService.get_task(task_id)

    @api_key_or_auth_required("CONFIG_OSINT_SOURCE_UPDATE")
    def delete(self, task_id: str):
        return TaskService.delete_task(task_id)


class UserTasks(MethodView):
    @auth_required()
    @validate_request()
    def get(self, query: UserTaskFilter):
        return TaskService.get_user_tasks(current_user.id, query)


class CompletedRuns(MethodView):
    @api_key_or_auth_required("CONFIG_OSINT_SOURCE_ACCESS")
    @validate_request()
    def get(self, query: TaskRunFilter):
        return TaskService.get_completed_runs(query)


def initialize(app: Flask):
    task_bp = Blueprint("tasks", __name__, url_prefix=f"{Config.APPLICATION_ROOT}api/tasks")
    task_bp.add_url_rule("", view_func=Task.as_view("tasks"))
    task_bp.add_url_rule("/runs", view_func=CompletedRuns.as_view("completed_runs"), methods=["GET"])
    task_bp.add_url_rule("/user", view_func=UserTasks.as_view("user_tasks"), methods=["GET"])
    task_bp.add_url_rule("/<string:task_id>", view_func=TaskDetail.as_view("task"), methods=["GET", "DELETE"])
    app.register_blueprint(task_bp)
