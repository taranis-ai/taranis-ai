from uuid import UUID

from flask import Blueprint, Flask, Response, request
from flask_jwt_extended import current_user
from models.admin import ExportStoriesQuery
from models.file_transfer import PART_SIZE, FileTransfer, TransferError, UploadSize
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
    try:
        size = UploadSize.model_validate(request.get_json(silent=True)).size
    except ValidationError:
        return {"error": "Select a nonempty file."}, 400
    return upload_status(transfers.begin(current_user.id, transfers.IMPORT, expected=size)), 201


@bp.route("/assess/imports/<uuid:file_id>", methods=["GET", "DELETE"])
@auth_required("ASSESS_CREATE")
def upload(file_id: UUID):
    redis = transfers.connection()
    file = FileTransfer.get(redis, str(file_id), transfers.IMPORT, current_user.id)
    if request.method == "DELETE":
        if file.state != "writing":
            raise TransferError("Import already queued.")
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


@bp.post("/assess/imports/<uuid:file_id>/complete")
@auth_required("ASSESS_CREATE")
def complete(file_id: UUID):
    file = FileTransfer.get(transfers.connection(), str(file_id), transfers.IMPORT, current_user.id)
    if file.state == "writing":
        transfers.finish_upload(file)
    return {"id": file.id, "message": "Story import queued."}, 202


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


@bp.get("/worker/story-exports/<uuid:file_id>")
@api_key_required
def export_page(file_id: UUID):
    return transfers.export_page(str(file_id), request.args.get("after"))


@bp.post("/worker/story-imports/<uuid:file_id>")
@api_key_required
def process_import(file_id: UUID):
    return transfers.process_import(str(file_id))


def initialize(app: Flask):
    app.register_blueprint(bp, url_prefix=f"{Config.APPLICATION_ROOT}api")
