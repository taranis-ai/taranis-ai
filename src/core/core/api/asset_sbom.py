"""User-scoped SBOM previews, confirmation and inventory replacement."""

from contextlib import suppress

from flask import Blueprint, current_app, request
from flask.views import MethodView
from flask_jwt_extended import current_user
from models.file_transfer import PART_SIZE, TOKEN_HEADER, TransferError
from models.sbom import SbomComponentBatch, SbomCreateAsset, SbomPreparation, SbomReplaceAsset, SbomUploadRequest
from pydantic import ValidationError
from redis.exceptions import RedisError
from werkzeug.http import parse_content_range_header

from core.managers.auth_manager import api_key_required, auth_required
from core.managers.db_manager import db
from core.model.asset import Asset
from core.model.asset_intelligence import AssetTrigger
from core.model.asset_sbom import AssetSbomUpload
from core.service.asset_intelligence import asset_triggers, start_match_run
from core.service.asset_sbom import SbomImportError, apply_import, asset_inventory, inventory_page, owned_import
from core.service.cache_invalidation import invalidate_frontend_cache_on_success
from core.service.sbom_upload import (
    TERMINAL_STATUSES,
    accessible_upload,
    begin_preview,
    connection,
    discard_file,
    fail_upload,
    finish_preview,
    persist_batch,
    refresh_upload,
    reserve_upload,
    stage_upload,
    upload_status,
    user_file,
)


def applied_response(asset: Asset, changed: bool, status: int):
    if changed:
        invalidate_frontend_cache_on_success(status, models=("asset",), object_ids={"asset": asset.id})
        if {"ASSETS_ACCESS", "ASSESS_ACCESS"}.issubset(current_user.get_permissions()) and db.session.scalar(
            asset_triggers(asset.id).where(AssetTrigger.enabled.is_(True)).limit(1)
        ):
            start_match_run(asset.id, current_user)
    return {"id": asset.id, "message": "SBOM applied." if changed else "This SBOM has already been applied."}, status if changed else 200


bp = Blueprint("sbom", __name__)


@bp.errorhandler(TransferError)
@bp.errorhandler(SbomImportError)
def import_error(error):
    db.session.rollback()
    return {"error": error.public_message}, error.status


@bp.errorhandler(RedisError)
def unavailable(_error):
    db.session.rollback()
    current_app.logger.exception("SBOM transfer unavailable")
    return {"error": "Temporary file storage is unavailable. Please retry."}, 503


@bp.post("/assets/sbom-imports")
@auth_required("ASSETS_CREATE")
def reserve():
    data = SbomUploadRequest.checked(request.get_json(silent=True), request.max_content_length)
    return reserve_upload(data, current_user, request.args.get("asset_id") or None)


@bp.put("/assets/sbom-uploads/<file_id>/parts/<int:index>")
@auth_required("ASSETS_CREATE")
def upload_part(file_id: str, index: int):
    file = user_file(file_id, current_user)
    request.max_content_length = min(PART_SIZE, request.max_content_length or PART_SIZE)
    file.append(connection(), index, request.get_data(cache=False))
    return "", 204


@bp.delete("/assets/sbom-uploads/<file_id>/parts")
@auth_required("ASSETS_CREATE")
def discard_unfinished(file_id: str):
    discard_file(file_id, current_user)
    return "", 204


@bp.post("/assets/sbom-uploads/<file_id>/complete")
@auth_required("ASSETS_CREATE")
def complete(file_id: str):
    upload = stage_upload(file_id, current_user)
    return upload_status(upload), 200 if upload.status in TERMINAL_STATUSES else 202


class SbomUploadProgress(MethodView):
    @auth_required("ASSETS_CREATE")
    def get(self, upload_id: str):
        upload = accessible_upload(upload_id, current_user)
        # A broker outage still permits reading the last committed status.
        with suppress(RedisError):
            refresh_upload(upload)
        status = upload_status(upload)
        db.session.commit()
        return status, 200


def prepared_body(upload: AssetSbomUpload, chunk: bytes) -> bytes | None:
    if "Content-Range" not in request.headers:
        if not request.is_json:
            raise SbomImportError("Invalid prepared SBOM data.", 400)
        return chunk
    span = parse_content_range_header(request.headers["Content-Range"])
    if not span or span.units != "bytes" or span.start is None or span.stop is None or not span.length or span.stop > span.length:
        raise SbomImportError("Invalid SBOM byte range.", 400)
    if upload.status != "PROCESSING":
        raise SbomImportError("This SBOM is not accepting prepared inventory.", 409)
    # A worker retry starts the same JSON payload again at byte zero.
    prefix = (upload.partial_payload or b"") if span.start else b""
    if span.start != len(prefix):
        raise SbomImportError("SBOM chunks must arrive in order.", 409)
    body = prefix + chunk
    if len(body) != span.stop:
        raise SbomImportError("Invalid SBOM byte range.", 400)
    if span.stop < span.length:
        upload.partial_payload = body
        return None
    upload.partial_payload = None
    return body


class WorkerSbomUpload(MethodView):
    @api_key_required
    def post(self, upload_id: str, action: str):
        try:
            upload = accessible_upload(upload_id, worker_token=request.headers.get(TOKEN_HEADER, ""))
            chunk = request.get_data()
            if action == "start":
                if upload.status != "QUEUED":
                    raise SbomImportError("This SBOM is already being prepared.", 409)
                upload.status = "PROCESSING"
            elif action in ("begin", "components"):
                body = prepared_body(upload, chunk)
                if body is not None:
                    if action == "begin":
                        begin_preview(upload, SbomPreparation.model_validate_json(body))
                    else:
                        persist_batch(upload, SbomComponentBatch.model_validate_json(body))
            elif action == "complete":
                finish_preview(upload)
            elif action == "failure":
                # Only a worker's explicitly curated validation message is displayable.
                data = request.get_json(silent=True)
                message = data.get("public_message") if isinstance(data, dict) else None
                if isinstance(message, str) and len(message) <= 500:
                    fail_upload(upload, message)
                else:
                    fail_upload(upload)
            else:
                return {"error": "Unknown SBOM preparation action."}, 404
            upload.updated = upload.utcnow()
            db.session.commit()
            return upload_status(upload), 200
        except ValidationError:
            db.session.rollback()
            return {"error": "Invalid prepared SBOM data."}, 400


class SbomPreview(MethodView):
    @auth_required("ASSETS_CREATE")
    def get(self, import_id: str):
        target_id = request.args.get("asset_id") or None
        record = owned_import(import_id, current_user, target_id)
        page = request.args.get("page", default=1, type=int)
        return inventory_page(record, current_user, page, target_id), 200

    @auth_required("ASSETS_CREATE")
    def post(self, import_id: str):
        try:
            data = SbomCreateAsset.model_validate(request.get_json(silent=True))
            asset, changed = apply_import(import_id, current_user, create=data)
            return applied_response(asset, changed, 201)
        except ValidationError:
            return {
                "error": "Check the destination group, asset name (1–255 characters), description and tags (up to 200 characters each)."
            }, 400


class AssetSbomInventory(MethodView):
    @auth_required("ASSETS_ACCESS")
    def get(self, asset_id: str):
        record = asset_inventory(asset_id, current_user)
        return inventory_page(record, current_user, request.args.get("page", default=1, type=int)), 200

    @auth_required("ASSETS_CREATE")
    def put(self, asset_id: str):
        try:
            data = SbomReplaceAsset.model_validate(request.get_json(silent=True))
            asset, changed = apply_import(
                data.import_id,
                current_user,
                asset_id=asset_id,
                expected_sha256=data.expected_sha256,
                enable_software_matching=data.enable_software_matching,
            )
            return applied_response(asset, changed, 200)
        except ValidationError:
            return {"error": "Provide a preview import ID and the expected current SBOM hash."}, 400


bp.add_url_rule("/assets/sbom-uploads/<string:upload_id>", view_func=SbomUploadProgress.as_view("sbom_upload_progress"))
bp.add_url_rule("/worker/sbom-uploads/<string:upload_id>/<string:action>", view_func=WorkerSbomUpload.as_view("worker_sbom_upload"))
bp.add_url_rule("/assets/sbom-imports/<string:import_id>", view_func=SbomPreview.as_view("sbom_preview"))
bp.add_url_rule("/assets/<string:asset_id>/sbom", view_func=AssetSbomInventory.as_view("asset_sbom"))


def initialize(app, base_route: str):
    app.register_blueprint(bp, url_prefix=base_route)
