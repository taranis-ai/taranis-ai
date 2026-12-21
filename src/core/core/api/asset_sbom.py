"""User-scoped SBOM previews, confirmation and inventory replacement."""

from math import ceil

from flask import Response, current_app, request
from flask.views import MethodView
from flask_jwt_extended import current_user
from models.sbom import SBOM_PAGE_SIZE, SbomComponentBatch, SbomCreateAsset, SbomInventory, SbomReplaceAsset, SbomSummary
from pydantic import ValidationError
from werkzeug.http import parse_content_range_header
from werkzeug.utils import secure_filename

from core.managers.auth_manager import api_key_required, auth_required
from core.managers.db_manager import db
from core.model.asset import Asset, AssetGroup
from core.model.asset_sbom import AssetSbomComponent, AssetSbomImport, AssetSbomUpload
from core.service.asset_sbom import SbomImportError, accessible_asset, apply_import, compare_import, current_import, owned_import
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


def inventory_response(record: AssetSbomImport) -> dict:
    pages = max(1, ceil(record.summary["component_count"] / SBOM_PAGE_SIZE))
    page = min(pages, max(1, request.args.get("page", default=1, type=int)))
    components = db.session.scalars(
        db.select(AssetSbomComponent)
        .filter_by(import_id=record.id)
        .order_by(AssetSbomComponent.position)
        .offset((page - 1) * SBOM_PAGE_SIZE)
        .limit(SBOM_PAGE_SIZE)
    ).all()
    comparison = None
    groups = []
    if target_id := request.args.get("asset_id"):
        if not (target := accessible_asset(target_id, current_user)):
            raise SbomImportError("Asset not found.", 404)
        comparison = compare_import(record, target)
    elif not record.asset_id:
        choices = AssetGroup.get_filter_query({"organization": current_user.organization})
        groups = [dict(row) for row in db.session.execute(choices.with_only_columns(AssetGroup.id, AssetGroup.name)).mappings()]
    return SbomInventory(
        id=record.id,
        asset_id=record.asset_id,
        filename=record.filename,
        sha256=record.sha256,
        imported_at=record.serialize_datetime(record.confirmed or record.created),
        summary=record.summary,
        components=[{**c.inventory, "id": c.id} for c in components],
        page=page,
        pages=pages,
        comparison=comparison,
        groups=groups,
    ).model_dump(mode="json")


def applied_response(asset: Asset, changed: bool, status: int):
    if changed:
        invalidate_frontend_cache_on_success(status, models=("asset",), object_ids={"asset": asset.id})
    return {"id": asset.id, "message": "SBOM applied." if changed else "This SBOM has already been applied."}, status if changed else 200


class SbomUpload(MethodView):
    @auth_required("ASSETS_CREATE")
    def head(self):
        """Let ingress check the user's upload permission before accepting a large body."""
        return "", 204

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
            return inventory_response(owned_import(import_id, current_user)), 200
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
        if not accessible_asset(asset_id, current_user):
            return {"error": "Asset not found."}, 404
        if not (record := current_import(asset_id)):
            return {"error": "This asset has no SBOM inventory."}, 404
        try:
            return inventory_response(record), 200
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
