from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED

from flask import jsonify, make_response, request
from flask_cors import CORS
from models.base import TaranisBaseModel
from models.task import TaskSubmission
from psycopg.errors import DeadlockDetected, LockNotAvailable, SerializationFailure
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm.exc import StaleDataError

import core.api as core_api
from core.audit import init_app as init_audit
from core.log import logger
from core.managers.db_manager import db


def initialize(app):
    CORS(app)

    app.url_map.strict_slashes = False
    app.register_error_handler(OperationalError, handle_database_error)
    app.register_error_handler(StaleDataError, handle_database_error)
    app.register_error_handler(400, handle_bad_request)
    app.register_error_handler(401, handle_unauthorized)
    app.register_error_handler(404, handle_not_found)

    core_api.settings.initialize(app)
    core_api.analyze.initialize(app)
    core_api.assess.initialize(app)
    core_api.assets.initialize(app)
    core_api.auth.initialize(app)
    core_api.bots.initialize(app)
    core_api.chat.initialize(app)
    core_api.config.initialize(app)
    core_api.connectors.initialize(app)
    core_api.dashboard.initialize(app)
    core_api.discussion.initialize(app)
    core_api.health.initialize(app)
    core_api.isalive.initialize(app)
    core_api.publish.initialize(app)
    core_api.realtime.initialize(app)
    core_api.user.initialize(app)
    core_api.task.initialize(app)
    core_api.worker.initialize(app)
    core_api.static.initialize(app)
    init_audit(app)


def handle_database_error(error: OperationalError | StaleDataError):
    db.session.rollback()
    if isinstance(error, StaleDataError):
        return {"error": "This item changed during the save. Open the latest version and reapply your changes."}, 409
    sqlite_code = getattr(error.orig, "sqlite_errorcode", 0) & 0xFF
    if isinstance(error.orig, (DeadlockDetected, LockNotAvailable, SerializationFailure)) or sqlite_code in (SQLITE_BUSY, SQLITE_LOCKED):
        return {"error": "Another edit is in progress. Retry the save."}, 409
    logger.exception("Database operation failed")
    return {"error": "Database operation failed."}, 500


def handle_request_validation_error(error: ValidationError):
    if request.endpoint == "tasks.tasks" and request.method == "POST":
        return make_response({"error": TaskSubmission.format_validation_errors(error)}, 400)

    prefix = "Invalid query parameters" if request.blueprint == "tasks" else "Validation failed"
    return make_response(TaranisBaseModel.validation_error_response(error, prefix), 400)


def handle_bad_request(e):
    if hasattr(e, "description"):
        return jsonify(error=str(e.description)), 400
    return jsonify(error="Bad request"), 400


def handle_unauthorized(e):
    if hasattr(e, "description"):
        return jsonify(error=str(e.description)), 401
    return jsonify(error="Unauthorized"), 401


def handle_not_found(e):
    logger.debug(f"404 not found: {request.path} ({e})")
    if hasattr(e, "item"):
        return jsonify(error=f"{e.item} not found"), 404
    return jsonify(error="Not found"), 404
