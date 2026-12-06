import base64
import hashlib
import hmac
import secrets

from cryptography.fernet import Fernet, InvalidToken
from flask import Blueprint, jsonify, request
from models.admin import CronSpec
from models.taranis_connector import ConnectorSettings, FeedPage, Position
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from core.config import Config
from core.log import logger
from core.managers import queue_manager
from core.managers.auth_manager import api_key_required, auth_required
from core.managers.db_manager import db
from core.managers.realtime_publisher import realtime_publisher
from core.model.taranis_connector import SubscriberKey, TaranisConnector
from core.service.cache_invalidation import invalidate_frontend_cache_on_success
from core.service.taranis_feed import activate, feed_page, publication_barrier
from core.service.taranis_subscriber import SyncConflict, apply_page


TASK = "taranis_connector_pull"


def cron_spec(state):
    return CronSpec(
        job_id=TASK,
        queue_name="connectors",
        func_path="worker.connectors.taranis_connector.pull",
        interval=state.interval_minutes * 60,
        meta={"name": "Pull Taranis AI Connector"},
    )


def _cipher():
    key = hmac.digest(Config.JWT_SECRET_KEY.encode(), b"taranis-connector-credential-v1", "sha256")
    return Fernet(base64.urlsafe_b64encode(key))


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _status(state):
    if not state:
        return {"mode": "off", "interval_minutes": 5}
    return {
        "mode": state.mode,
        "provider_url": state.provider_url,
        "lookback_days": state.lookback_days,
        "interval_minutes": state.interval_minutes,
        "subscribers": [{"name": key.name, "id": key.id} for key in db.session.scalars(db.select(SubscriberKey))],
        "initialized": bool(state.position),
        "last_success": state.serialize_datetime(state.last_success) if state.last_success else None,
        "provider_id": (state.position or {}).get("provider"),
        "sync_error": state.error,
    }


def initialize(app):
    bp = Blueprint("taranis_connector", __name__, url_prefix=f"{Config.APPLICATION_ROOT}api/taranis-connector")

    @bp.after_request
    def private(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @bp.get("/settings")
    @auth_required("ADMIN_OPERATIONS")
    def settings():
        return _status(TaranisConnector.current())

    @bp.put("/settings")
    @auth_required("ADMIN_OPERATIONS")
    def configure():
        try:
            values = ConnectorSettings.model_validate(request.get_json(silent=True))
        except ValidationError:
            return {"error": "Invalid connector settings. Check the HTTPS URL, lookback and sync interval."}, 400
        publication_barrier(exclusive=True)
        state = TaranisConnector.current(lock=True)
        if not state:
            state = TaranisConnector()
            db.session.add(state)
            db.session.flush()
        previous = state.mode
        if values.mode == "subscriber":
            if not values.provider_url or not (values.token or state.credential):
                return {"error": "Enter a provider URL and subscriber credential."}, 400
            if state.provider_url and state.provider_url != values.provider_url and not values.token:
                return {"error": "Enter a credential for the new provider URL."}, 400
            if state.position and values.lookback_days != state.lookback_days:
                return {"error": "Initial history can only be set before the first pull."}, 409
            if values.token:
                if Config.JWT_SECRET_KEY == "supersecret":
                    return {"error": "Configure a private JWT_SECRET_KEY before storing a subscriber credential."}, 400
                state.credential = _cipher().encrypt(values.token.get_secret_value().encode()).decode()
            state.provider_url = values.provider_url
            state.interval_minutes, state.lookback_days = values.interval_minutes, values.lookback_days
        state.mode = values.mode
        state.generation = state.uuid7_str()
        if state.mode == "provider" and previous != state.mode:
            activate(state)
        db.session.commit()
        queue = queue_manager.queue_manager
        if state.mode == "subscriber":
            scheduled = queue.register_cron_job(cron_spec(state))
            started = previous == state.mode or queue.enqueue_task("connectors", TASK)
            if not scheduled or not started:
                return {"error": "Settings saved. The pull queue is unavailable. Restore the queue and use Sync now."}, 503
        elif previous == "subscriber":
            queue.unregister_cron_job(TASK)
        return _status(state)

    @bp.post("/sync")
    @auth_required("ADMIN_OPERATIONS")
    def sync():
        state = TaranisConnector.current()
        if not state or state.mode != "subscriber":
            return {"error": "Subscriber mode is required."}, 409
        if not queue_manager.queue_manager.enqueue_task("connectors", TASK):
            return {"error": "The connector queue is unavailable."}, 503
        return {"message": "Pull queued."}, 202

    @bp.post("/subscribers")
    @auth_required("ADMIN_OPERATIONS")
    def issue():
        state = TaranisConnector.current(lock=True)
        if not state or state.mode != "provider":
            return {"error": "Provider mode is required."}, 409
        body = request.get_json(silent=True)
        name = body.get("name") if isinstance(body, dict) else None
        if not isinstance(name, str) or not name.strip() or len(name) > 160:
            return {"error": "Enter a subscriber name of up to 160 characters."}, 400
        token = secrets.token_urlsafe(32)
        db.session.add(SubscriberKey(name=name.strip(), digest=_digest(token)))
        db.session.commit()
        return {"token": token}, 201

    @bp.delete("/subscribers/<uuid:key_id>")
    @auth_required("ADMIN_OPERATIONS")
    def revoke(key_id):
        if key := SubscriberKey.get(str(key_id)):
            db.session.delete(key)
            db.session.commit()
        return {}, 200

    @bp.get("/v1/feed")
    def feed():
        auth = request.headers.get("Authorization", "")
        state = TaranisConnector.current()
        if (
            not state
            or state.mode != "provider"
            or not auth.startswith("Bearer ")
            or not db.session.scalar(db.select(SubscriberKey.id).where(SubscriberKey.digest == _digest(auth[7:])))
        ):
            return {"error": "Feed access denied."}, 401
        try:
            raw = request.args.get("position")
            days = request.args.get("days")
            lookback = int(days) if days is not None else None
            if lookback is not None and not 0 <= lookback <= 365000:
                raise ValueError
            page = feed_page(state, Position.model_validate_json(raw) if raw else None, lookback)
            return jsonify(page.model_dump(mode="json"))
        except (ValueError, OverflowError):
            return {"error": "Invalid feed position or lookback."}, 400

    @bp.get("/worker")
    @api_key_required
    def worker_config():
        state = TaranisConnector.current()
        if not state or state.mode != "subscriber":
            return {"enabled": False}
        if not state.credential:
            return {"error": "A subscriber credential is required."}, 409
        try:
            token = _cipher().decrypt(state.credential.encode()).decode()
        except InvalidToken:
            return {"error": "Replace the stored subscriber credential."}, 409
        return {
            "enabled": True,
            "generation": state.generation,
            "url": state.provider_url,
            "token": token,
            "position": state.position,
            "days": state.lookback_days,
        }

    @bp.post("/worker")
    @api_key_required
    def receive():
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
        if data.get("failed"):
            state.error = "Unable to read the provider feed. Check the URL, credential, TLS and provider status."
            db.session.commit()
            return {}, 200
        try:
            page = FeedPage.model_validate(data["page"])
            if state.position and str(page.position.provider) != state.position["provider"]:
                raise ValueError
            apply_page(page)
            state.position = page.position.model_dump(mode="json")
            state.error = None
            if page.caught_up:
                state.last_success = state.utcnow()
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
                state.error = message
                db.session.commit()
            logger.warning("Taranis feed page rejected (%s)", type(exc).__name__)
            return {"error": message}, 409
        if page.records:
            invalidate_frontend_cache_on_success(200, full=True)
            realtime_publisher.assess_changed()
        return {"caught_up": page.caught_up}

    app.register_blueprint(bp)
