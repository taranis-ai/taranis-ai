import hashlib
import secrets
from uuid import UUID

from flask import Blueprint, Flask, current_app, request
from flask.views import MethodView
from flask_jwt_extended import current_user
from models.taranis_connector import INTEGRATION_WARNING, SETTINGS_ERROR, FeedPage, FeedQuery, Position, SubscriberCreate
from models.types import CONNECTOR_TYPES
from models.worker_parameters import TaranisConnectorParameters
from psycopg.errors import SerializationFailure
from pydantic import ValidationError
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError

from core.config import Config
from core.log import logger
from core.managers import queue_manager
from core.managers.auth_manager import api_key_required, auth_required
from core.managers.db_manager import db
from core.managers.realtime_publisher import realtime_publisher
from core.model.connector import Connector
from core.model.osint_source import OSINTSource, OSINTSourceGroup
from core.model.taranis_connector import PULL_TASK, TaranisConnector, TaranisSubscriber
from core.service.cache_invalidation import cache_invalidation_service
from core.service.taranis_feed import INTEGRATION_COLLECTORS, feed_page
from core.service.taranis_subscriber import SyncConflict, apply_page


def settings_parameters(state: TaranisConnector | None):
    if not state:
        return {}
    return {
        "MODE": state.mode,
        "GENERATION": state.generation,
        "SOURCE_GROUP_ID": state.source_group_id,
        "PROVIDER_URL": state.provider_url,
        "LOOKBACK_DAYS": state.lookback_days,
        "INTERVAL_MINUTES": state.interval_minutes,
    }


def status(state: TaranisConnector | None):
    integration_sources = OSINTSourceGroup.osint_sources.any(OSINTSource.type.in_(INTEGRATION_COLLECTORS))
    groups = db.session.execute(
        select(OSINTSourceGroup.id, OSINTSourceGroup.name, integration_sources.label("has_integrations"))
        .where(OSINTSourceGroup.default.is_(False))
        .order_by(OSINTSourceGroup.name)
    ).mappings()
    options = [dict(group) for group in groups]
    if not state:
        return {"mode": "off", "interval_minutes": 5, "source_groups": options}
    return {
        "mode": state.mode,
        "generation": state.generation,
        "source_groups": options,
        "warning": INTEGRATION_WARNING
        if state.mode == "provider" and any(g["id"] == state.source_group_id and g["has_integrations"] for g in options)
        else None,
        "source_group_id": state.source_group_id,
        "provider_url": state.provider_url,
        "lookback_days": state.lookback_days,
        "interval_minutes": state.interval_minutes,
        "subscribers": [dict(row) for row in db.session.execute(select(TaranisSubscriber.id, TaranisSubscriber.name)).mappings()],
        "initialized": bool(state.position),
        "last_success": state.serialize_datetime(state.last_success) if state.last_success else None,
        "provider_id": (state.position or {}).get("provider"),
        "sync_error": state.error,
    }


class Settings(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    def get(self):
        return status(TaranisConnector.current())


def _invalidate_cache() -> None:
    try:
        cache_invalidation_service.invalidate_all()
    except RedisError:
        logger.exception("Could not invalidate the frontend cache after a committed Taranis change")


def save_connector(item: Connector, data: dict, creating: bool, patch: bool):
    if "ADMIN_OPERATIONS" not in current_user.get_permissions():
        return {"error": "Admin Operations permission is required."}, 403
    state = TaranisConnector.current(lock=True)
    parameters = data.get("parameters")
    if patch and isinstance(parameters, dict):
        current = settings_parameters(state)
        current.pop("GENERATION", None)
        parameters = current | parameters
    try:
        values = TaranisConnectorParameters.model_validate(parameters)
    except ValidationError:
        return {"error": SETTINGS_ERROR}, 400
    stale = {"error": "Connector settings changed. Reload before saving."}, 409
    if creating:
        if db.session.scalar(select(Connector.id).where(Connector.type == CONNECTOR_TYPES.TARANIS_CONNECTOR)):
            return {"error": "A Taranis AI connector already exists. Edit it in Connectors."}, 409
    elif not state or values.GENERATION != UUID(state.generation):
        return stale
    if not state:
        state = TaranisConnector()
    previous_mode = state.mode
    warning = None
    if values.MODE == "provider":
        group = OSINTSourceGroup.get(str(values.SOURCE_GROUP_ID)) if values.SOURCE_GROUP_ID else None
        if group is None or group.default:
            return {"error": "Select a non-default OSINT source group to publish."}, 400
        state.source_group_id = group.id
        if any(source.type in INTEGRATION_COLLECTORS for source in group.osint_sources):
            warning = INTEGRATION_WARNING
    if values.MODE == "subscriber":
        if state.position and values.PROVIDER_URL != state.provider_url:
            return {"error": "This subscription has started. Keep its original provider URL."}, 409
        if values.PROVIDER_URL != state.provider_url and "CONFIG_CONNECTOR_UPDATE" not in current_user.get_permissions():
            return {"error": "Config connector update permission is required to approve a provider destination."}, 403
        if not values.TOKEN and (not state.credential or state.provider_url != values.PROVIDER_URL):
            return {"error": "Enter a credential for this provider URL."}, 400
        if state.position and values.LOOKBACK_DAYS != state.lookback_days:
            return {"error": "Initial history can only be set before the first pull."}, 409
        if values.TOKEN:
            state.credential = values.TOKEN.get_secret_value()
        state.provider_url = values.PROVIDER_URL
        state.interval_minutes, state.lookback_days = values.INTERVAL_MINUTES, values.LOOKBACK_DAYS
    state.mode = values.MODE
    state.generation = state.uuid7_str()
    if not creating:
        item.apply_update(data, patch)
    saved_generation = state.generation
    db.session.add_all([state, item])
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        # A competing first save can create the singleton after our read.
        if creating and TaranisConnector.current():
            return stale
        raise
    _invalidate_cache()
    result = {"id": item.id, "generation": saved_generation, "message": "Connector created successfully" if creating else "Connector updated"}
    if schedule_warning := _update_pull_schedule(previous_mode):
        result["schedule_warning"] = schedule_warning
    if warning:
        result["warning"] = warning
    return result, 201 if creating else 200


def _enqueue_pull():
    return queue_manager.queue_manager.enqueue_task(
        "connectors", PULL_TASK, meta={"task": PULL_TASK, "name": "Pull Taranis AI Connector", "user_id": current_user.id}
    )


def _update_pull_schedule(previous_mode: str | None) -> str | None:
    # Serialize Redis updates against later saves and manual syncs using the latest committed mode.
    state = TaranisConnector.current(lock=True)
    assert state is not None
    queue = queue_manager.queue_manager
    if state.mode == "subscriber":
        scheduled = queue.register_cron_job(state.get_cron_spec(), preserve_next=True)
        started = previous_mode == state.mode or _enqueue_pull()
        if not scheduled or not started:
            return "Settings saved. The pull queue is unavailable. Restore the queue and use Sync now."
    elif state.provider_url and not queue.unregister_cron_job(PULL_TASK):
        return "Settings saved. Could not remove the pull schedule. Restore the queue and save again."
    return None


def delete_connector(item: Connector):
    if "ADMIN_OPERATIONS" not in current_user.get_permissions():
        return {"error": "Admin Operations permission is required."}, 403
    state = TaranisConnector.current(lock=True)
    if state:
        if state.mode != "off":
            return {"error": "Switch the Taranis AI connector off before deleting it."}, 409
        state.generation = state.uuid7_str()
        state.credential = None
        state.source_group_id = None
        db.session.execute(db.delete(TaranisSubscriber))
    db.session.delete(item)
    db.session.commit()
    return {"message": "Connector deleted", "id": item.id}, 200


def sync():
    if "ADMIN_OPERATIONS" not in current_user.get_permissions():
        return {"error": "Admin Operations permission is required."}, 403
    state = TaranisConnector.current(lock=True)
    if not state or state.mode != "subscriber":
        return {"error": "Subscriber mode is required."}, 409
    queue = queue_manager.queue_manager
    if not queue.register_cron_job(state.get_cron_spec(), preserve_next=True) or not _enqueue_pull():
        return {"error": "The connector queue is unavailable."}, 503
    return {"message": "Pull queued."}, 202


class Subscribers(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    @auth_required("CONFIG_CONNECTOR_UPDATE")
    def post(self):
        state = TaranisConnector.current(lock=True)
        if not state or state.mode != "provider" or not state.source_group_id:
            return {"error": "Select a publishing OSINT source group in Provider mode first."}, 409
        try:
            values = SubscriberCreate.model_validate(request.get_json(silent=True))
        except ValidationError:
            return {"error": "Enter a subscriber name of up to 160 characters."}, 400
        token = secrets.token_urlsafe(32)
        subscriber = TaranisSubscriber(name=values.name, token_digest=hashlib.sha256(token.encode()).hexdigest())
        db.session.add(subscriber)
        db.session.commit()
        return {"token": token}, 201

    @auth_required("ADMIN_OPERATIONS")
    @auth_required("CONFIG_CONNECTOR_UPDATE")
    def delete(self, key_id):
        db.session.execute(db.delete(TaranisSubscriber).where(TaranisSubscriber.id == str(key_id)))
        db.session.commit()
        return {}, 200


class Feed(MethodView):
    def get(self):
        auth = request.authorization
        token = auth.token if auth and auth.type == "bearer" else None
        if not token:
            return {"error": "Feed access denied."}, 401
        for attempt in range(2):
            try:
                return self._page(token)
            except OperationalError as exc:
                db.session.rollback()
                if attempt or not isinstance(exc.orig, SerializationFailure):
                    raise

    @staticmethod
    def _page(token):
        if db.engine.dialect.name == "postgresql":
            # Use one snapshot for the source checks, story membership and serialized content.
            db.session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        if not db.session.scalar(
            db.select(TaranisSubscriber.id).where(TaranisSubscriber.token_digest == hashlib.sha256(token.encode()).hexdigest())
        ):
            return {"error": "Feed access denied."}, 401
        state = TaranisConnector.current(lock=True)
        if not state or state.mode != "provider" or not state.source_group_id:
            return {"error": "Feed access denied."}, 401
        try:
            raw = request.args.get("position")
            position = Position.model_validate_json(raw) if raw else None
            query = FeedQuery.model_validate(request.args.to_dict())
            page = feed_page(state, position, query.days, query.limit)
        except (ValueError, OverflowError):
            db.session.rollback()
            return {"error": "Invalid feed position, limit or lookback."}, 400
        db.session.commit()
        return page.model_dump(mode="json")


class Worker(MethodView):
    @api_key_required
    def get(self):
        state = TaranisConnector.current()
        if not state or state.mode != "subscriber":
            return {"enabled": False}
        if not state.credential or not state.provider_url:
            return {"error": "A provider URL and subscriber credential are required."}, 409
        return {
            "enabled": True,
            "max_bytes": current_app.config["MAX_CONTENT_LENGTH"],
            "generation": state.generation,
            "url": state.provider_url,
            "token": state.credential,
            "position": state.position,
            "days": state.lookback_days,
        }

    @api_key_required
    def post(self):
        data = request.get_json(silent=True)
        state = TaranisConnector.current(lock=True)
        if (
            not isinstance(data, dict)
            or not state
            or state.mode != "subscriber"
            or data.get("generation") != state.generation
            or data.get("previous") != state.position
        ):
            return {"error": "Subscription changed. Retry the pull."}, 409
        state.last_run = state.utcnow()
        if data.get("failed"):
            match data["failed"]:
                case "too_large":
                    state.error = "One feed record exceeds the transfer size limit. Increase the request limit before retrying."
                case "import":
                    state.error = "Local import failed. Check Core and proxy availability."
                case "database_busy":
                    state.error = "The local database was busy. The next pull will retry this page."
                case _:
                    state.error = "Unable to read the provider feed. Check the URL, credential, TLS and provider status."
            db.session.commit()
            return {}, 200
        try:
            page = FeedPage.model_validate(data["page"])
            if state.position and str(page.position.provider) != state.position["provider"]:
                raise ValueError
            apply_page(page)
            position = page.position.model_dump(mode="json")
            state.position = position
            state.error = None
            if page.caught_up:
                state.last_success = state.last_run
            db.session.commit()
        except (KeyError, ValueError, IntegrityError) as exc:
            db.session.rollback()
            message = (
                exc.public_message
                if isinstance(exc, SyncConflict)
                else "Cannot import this feed page. Check for conflicting local data or incompatible provider metadata."
            )
            state = TaranisConnector.current(lock=True)
            if state and data.get("generation") == state.generation and data.get("previous") == state.position:
                state.last_run = state.utcnow()
                state.error = message
                db.session.commit()
            logger.warning("Taranis feed page rejected (%s)", type(exc).__name__)
            return {"error": message}, 409
        if page.records:
            _invalidate_cache()
            realtime_publisher.assess_changed()
        return {"caught_up": page.caught_up, "position": position}


def initialize(app: Flask):
    bp = Blueprint("taranis_connector", __name__, url_prefix=f"{Config.APPLICATION_ROOT}api/taranis-connector")

    @bp.after_request
    def private(response):
        response.cache_control.no_store = True
        return response

    bp.add_url_rule("/settings", view_func=Settings.as_view("settings"))
    subscribers = Subscribers.as_view("subscribers")
    bp.add_url_rule("/subscribers", view_func=subscribers, methods=["POST"])
    bp.add_url_rule("/subscribers/<uuid:key_id>", view_func=subscribers, methods=["DELETE"])
    bp.add_url_rule("/v1/feed", view_func=Feed.as_view("feed"))
    bp.add_url_rule("/worker", view_func=Worker.as_view("worker"))
    app.register_blueprint(bp)
