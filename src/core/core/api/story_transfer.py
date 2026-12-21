from secrets import compare_digest
from uuid import UUID

from flask import Blueprint, Flask, Response, request
from flask_jwt_extended import current_user
from models.admin import ExportStoriesQuery
from models.file_transfer import PART_SIZE, TOKEN_HEADER, FileTransfer, TransferError, UploadSize, transfer_result
from pydantic import ValidationError
from redis.exceptions import RedisError

from core.config import Config
from core.log import logger
from core.managers.auth_manager import api_key_required, auth_required
from core.service import story_transfer as transfers
from core.service.admin import AdminService


bp = Blueprint("story_transfer", __name__)


@bp.errorhandler(TransferError)
def transfer_error(error: TransferError):
    return {"error": error.public_message}, error.status


@bp.errorhandler(RedisError)
def unavailable(_error):
    logger.exception("File storage unavailable")
    return {"error": "Temporary file storage is unavailable."}, 503


def upload_status(file: FileTransfer) -> dict:
    return {"id": file.id, "part_size": PART_SIZE, "size": file.size, "checksums": file.checksums, "state": file.state}


@bp.post("/assess/imports")
@auth_required("ASSESS_CREATE")
def begin_upload():
    upload = UploadSize.checked(request.get_json(silent=True), Config.MAX_CONTENT_LENGTH)
    options = {"reservation": str(upload.reservation)} if upload.reservation else {}
    return upload_status(transfers.begin(current_user.id, transfers.IMPORT, expected=upload.size, options=options)), 201


@bp.route("/assess/imports/<uuid:file_id>", methods=["GET", "DELETE"])
@bp.post("/assess/imports/<uuid:file_id>/complete", endpoint="complete")
@auth_required("ASSESS_CREATE")
def upload(file_id: UUID):
    redis = transfers.connection()
    try:
        file = FileTransfer.get(redis, str(file_id), transfers.IMPORT, current_user.id)
    except TransferError:
        # Completion may have succeeded and released the bytes before the browser got its response.
        result = transfer_result(redis, current_user.id, str(file_id))
        if request.method != "DELETE" and result and result.task == transfers.IMPORT:
            return {"id": result.id, "state": "finished", "status": result.status}
        raise
    if request.method == "POST":
        if file.state == "writing":
            transfers.finish_upload(file)
        return {"id": file.id, "message": "Story import queued."}, 202
    if request.method == "DELETE":
        if file.state != "writing":
            return {"error": "Import already queued.", "state": file.state}, 409
        file.delete(redis)
        return "", 204
    return upload_status(file)


@bp.put("/assess/imports/<uuid:file_id>/<int:index>")
@auth_required("ASSESS_CREATE")
def upload_part(file_id: UUID, index: int):
    redis = transfers.connection()
    file = FileTransfer.get(redis, str(file_id), transfers.IMPORT, current_user.id)
    request.max_content_length = min(PART_SIZE, Config.MAX_CONTENT_LENGTH)
    return upload_status(file.append(redis, index, request.get_data(cache=False)))


@bp.post("/settings/export-stories")
@auth_required("ADMIN_OPERATIONS")
def export():
    try:
        filters = ExportStoriesQuery.model_validate(request.args.to_dict())
    except ValidationError as exc:
        return {"error": ExportStoriesQuery.format_validation_errors(exc)}, 400
    file = transfers.start_export(current_user.id, filters)
    return {"id": file.id, "message": "Story export queued."}, 202


@bp.route("/settings/export-stories/<uuid:file_id>", methods=["GET", "DELETE"])
@auth_required("ADMIN_OPERATIONS")
def download(file_id: UUID):
    redis = transfers.connection()
    file = FileTransfer.get(redis, str(file_id), transfers.EXPORT, current_user.id)
    if file.state != "ready":
        raise TransferError("Export is not ready.")
    if request.method == "DELETE":
        file.delete(redis)
        return "", 204
    start, stop = 0, file.size
    status = 200
    if "Range" in request.headers and request.headers.get("If-Range", f'"{file.id}"') == f'"{file.id}"':
        bounds = request.range.range_for_length(file.size) if request.range else None
        if not bounds:
            return "", 416, {"Content-Range": f"bytes */{file.size}"}
        start, stop = bounds
        status = 206
    response = Response(file.parts(redis, start, stop), status=status, mimetype="application/json")
    filename = AdminService.export_filename(file.updated_at, file.options["metadata"])
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Accept-Ranges"] = "bytes"
    response.set_etag(file.id)
    response.content_length = stop - start
    if status == 206:
        response.headers["Content-Range"] = f"bytes {start}-{stop - 1}/{file.size}"
    return response


def worker_file(file_id: UUID, purpose: str) -> FileTransfer:
    file = FileTransfer.get(transfers.connection(), str(file_id), purpose)
    if not compare_digest(request.headers.get(TOKEN_HEADER, "").encode(), file.worker_token.encode()):
        raise TransferError("Worker is not authorized for this file.", 403)
    return file


@bp.get("/worker/story-exports/<uuid:file_id>")
@api_key_required
def export_page(file_id: UUID):
    return transfers.export_page(worker_file(file_id, transfers.EXPORT), request.args.get("after"))


@bp.post("/worker/story-imports/<uuid:file_id>")
@api_key_required
def process_import(file_id: UUID):
    return transfers.process_import(worker_file(file_id, transfers.IMPORT))


def initialize(app: Flask):
    app.register_blueprint(bp, url_prefix=f"{Config.APPLICATION_ROOT}api")
