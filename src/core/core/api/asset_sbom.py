"""User-scoped SBOM previews, confirmation and inventory replacement."""

from flask import Response, current_app, request
from flask.views import MethodView
from flask_jwt_extended import current_user
from models.sbom import SbomComponentBatch, SbomCreateAsset, SbomReplaceAsset, SbomSummary
from pydantic import ValidationError
from werkzeug.http import parse_content_range_header
from werkzeug.utils import secure_filename

from core.managers.auth_manager import api_key_required, auth_required
from core.managers.db_manager import db
from core.model.asset import Asset
from core.model.asset_sbom import AssetSbomUpload
from core.service.asset_sbom import SbomImportError, apply_import, asset_inventory, inventory_page, owned_import
from core.service.cache_invalidation import invalidate_frontend_cache_on_success
from core.service.sbom_upload import (
    accessible_upload,
    begin_preview,
    fail_upload,
    finish_preview,
    persist_batch,
    refresh_upload,
    stage_upload,
    upload_status,
)


def applied_response(asset: Asset, changed: bool, status: int):
    if changed:
        invalidate_frontend_cache_on_success(status, models=("asset",), object_ids={"asset": asset.id})
    return {"id": asset.id, "message": "SBOM applied." if changed else "This SBOM has already been applied."}, status if changed else 200


class SbomUpload(MethodView):
    @auth_required("ASSETS_CREATE")
    def post(self):
        request.max_content_length = current_app.config["SBOM_MAX_CONTENT_LENGTH"]
        upload = request.files.get("file")
        if not upload or len(request.files.getlist("file")) != 1:
            return {"error": "Select a CycloneDX JSON file."}, 400
        try:
            upload_job = stage_upload(
                upload.read(),
                secure_filename(upload.filename or "sbom.json")[:255] or "sbom.json",
                current_user,
                target_asset_id=request.args.get("asset_id") or None,
            )
            return upload_status(upload_job), 200 if upload_job.status == "READY" else 202
        except SbomImportError as exc:
            db.session.rollback()
            return {"error": exc.public_message}, exc.status


class SbomUploadProgress(MethodView):
    @auth_required("ASSETS_CREATE")
    def get(self, upload_id: str):
        try:
            upload = accessible_upload(upload_id, current_user)
            refresh_upload(upload)
            status = upload_status(upload)
            db.session.commit()
            return status, 200
        except SbomImportError as exc:
            db.session.rollback()
            return {"error": exc.public_message}, exc.status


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
    def get(self, upload_id: str):
        try:
            upload = accessible_upload(upload_id)
            if upload.status not in ("QUEUED", "PROCESSING") or upload.source is None:
                return {"error": "SBOM source is no longer available."}, 409
            upload.status, upload.updated = "PROCESSING", upload.utcnow()
            raw = upload.source
            db.session.commit()
            return Response(raw, mimetype="application/octet-stream", headers={"Cache-Control": "no-store"})
        except SbomImportError as exc:
            db.session.rollback()
            return {"error": exc.public_message}, exc.status

    @api_key_required
    def post(self, upload_id: str, action: str):
        try:
            upload = accessible_upload(upload_id)
            chunk = request.get_data()
            if action in ("begin", "components"):
                body = prepared_body(upload, chunk)
                if body is not None:
                    if action == "begin":
                        begin_preview(upload, SbomSummary.model_validate_json(body))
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
        except SbomImportError as exc:
            db.session.rollback()
            return {"error": exc.public_message}, exc.status


class SbomPreview(MethodView):
    @auth_required("ASSETS_CREATE")
    def get(self, import_id: str):
        try:
            record = owned_import(import_id, current_user)
            page = request.args.get("page", default=1, type=int)
            return inventory_page(record, current_user, page, request.args.get("asset_id")), 200
        except SbomImportError as exc:
            db.session.rollback()
            return {"error": exc.public_message}, exc.status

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
        except SbomImportError as exc:
            db.session.rollback()
            return {"error": exc.public_message}, exc.status


class AssetSbomInventory(MethodView):
    @auth_required("ASSETS_ACCESS")
    def get(self, asset_id: str):
        try:
            record = asset_inventory(asset_id, current_user)
            return inventory_page(record, current_user, request.args.get("page", default=1, type=int)), 200
        except SbomImportError as exc:
            db.session.rollback()
            return {"error": exc.public_message}, exc.status

    @auth_required("ASSETS_CREATE")
    def put(self, asset_id: str):
        try:
            data = SbomReplaceAsset.model_validate(request.get_json(silent=True))
            asset, changed = apply_import(
                data.import_id,
                current_user,
                asset_id=asset_id,
                expected_sha256=data.expected_sha256,
            )
            return applied_response(asset, changed, 200)
        except ValidationError:
            return {"error": "Provide a preview import ID and the expected current SBOM hash."}, 400
        except SbomImportError as exc:
            db.session.rollback()
            return {"error": exc.public_message}, exc.status


def initialize(app, base_route: str):
    app.add_url_rule(f"{base_route}/assets/sbom-uploads/<string:upload_id>", view_func=SbomUploadProgress.as_view("sbom_upload_progress"))
    worker_view = WorkerSbomUpload.as_view("worker_sbom_upload")
    app.add_url_rule(f"{base_route}/worker/sbom-uploads/<string:upload_id>", view_func=worker_view, methods=["GET"])
    app.add_url_rule(f"{base_route}/worker/sbom-uploads/<string:upload_id>/<string:action>", view_func=worker_view, methods=["POST"])
    app.add_url_rule(f"{base_route}/assets/sbom-imports", view_func=SbomUpload.as_view("sbom_upload"))
    app.add_url_rule(f"{base_route}/assets/sbom-imports/<string:import_id>", view_func=SbomPreview.as_view("sbom_preview"))
    app.add_url_rule(f"{base_route}/assets/<string:asset_id>/sbom", view_func=AssetSbomInventory.as_view("asset_sbom"))
