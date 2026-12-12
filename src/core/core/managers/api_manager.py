from flask import has_request_context, jsonify, request
from flask_cors import CORS
from sqlalchemy import event
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

import core.api as core_api
from core.audit import init_app as init_audit
from core.log import logger
from core.managers.db_manager import handle_database_error


@event.listens_for(Session, "after_begin")
def import_snapshot(session, transaction, connection: Connection):
    # Identity matches can span different hashes, including rows that do not exist yet.
    # Check those predicates optimistically on each import transaction, including each item in a batch.
    if transaction.parent is not None or isinstance(session.bind, Connection) or not has_request_context():
        return
    if request.method not in {"POST", "PUT"} or request.endpoint not in {
        "worker.news_items_worker",
        "worker.stories_worker",
        "worker.misp_stories_worker",
        "connectors.resolve_story_conflict",
        "connectors.resolve_news_item_conflict",
        "assess.news_items",
    }:
        return
    if connection.dialect.name == "postgresql":
        connection.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")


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
