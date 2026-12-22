from secrets import compare_digest

from flask import Blueprint, Flask, Response, jsonify, request
from flask.views import MethodView
from flask_jwt_extended import current_user
from models.admin import ExportStoriesQuery
from models.file_transfer import PART_SIZE, TOKEN_HEADER, FileTransfer, TransferError, UploadSize, transfer_result
from models.task import UserTask
from pydantic import ValidationError
from redis.exceptions import RedisError

from core.config import Config
from core.log import logger
from core.managers.auth_manager import api_key_required, auth_required
from core.service import story_transfer as transfers
from core.service.admin import AdminService


def transfer_error(error: TransferError):
    return {"error": error.public_message}, error.status


def unavailable(_error):
    logger.exception("File storage unavailable")
    return {"error": "Temporary file storage is unavailable."}, 503


def upload_status(upload: FileTransfer | UserTask) -> Response:
    if isinstance(upload, UserTask):
        return jsonify(id=upload.id, state="finished", status=upload.status)
    return jsonify(id=upload.id, part_size=PART_SIZE, size=upload.size, checksums=upload.checksums, state=upload.state)


def upload_or_result(file_id: str) -> FileTransfer | UserTask:
    redis = transfers.connection()
    try:
        return FileTransfer.get(redis, file_id, transfers.IMPORT, current_user.id)
    except TransferError:
        # Completion may have succeeded and released the bytes before the browser got its response.
        result = transfer_result(redis, current_user.id, file_id)
        if result and result.task == transfers.IMPORT:
            return result
        raise


class BeginUpload(MethodView):
    @auth_required("ASSESS_CREATE")
    def post(self):
        upload = UploadSize.checked(request.get_json(silent=True), Config.MAX_CONTENT_LENGTH)
        options = {"reservation": str(upload.reservation)} if upload.reservation else {}
        return upload_status(transfers.begin(current_user.id, transfers.IMPORT, expected=upload.size, options=options)), 201


class Upload(MethodView):
    @auth_required("ASSESS_CREATE")
    def get(self, file_id: str):
        return upload_status(upload_or_result(file_id))

    @auth_required("ASSESS_CREATE")
    def delete(self, file_id: str):
        redis = transfers.connection()
        file = FileTransfer.get(redis, file_id, transfers.IMPORT, current_user.id)
        if file.state != "writing":
            return {"error": "Import already queued.", "state": file.state}, 409
        file.delete(redis)
        return "", 204


class UploadPart(MethodView):
    @auth_required("ASSESS_CREATE")
    def put(self, file_id: str, index: int):
        redis = transfers.connection()
        file = FileTransfer.get(redis, file_id, transfers.IMPORT, current_user.id)
        request.max_content_length = min(PART_SIZE, Config.MAX_CONTENT_LENGTH)
        return upload_status(file.append(redis, index, request.get_data(cache=False)))


class CompleteUpload(MethodView):
    @auth_required("ASSESS_CREATE")
    def post(self, file_id: str):
        file = upload_or_result(file_id)
        if isinstance(file, UserTask):
            return upload_status(file)
        if file.state == "writing":
            transfers.finish_upload(file)
        return {"id": file.id, "message": "Story import queued."}, 202


class ExportStories(MethodView):
    @auth_required("ADMIN_OPERATIONS")
    def post(self):
        try:
            filters = ExportStoriesQuery.model_validate(request.args.to_dict())
        except ValidationError as exc:
            return {"error": ExportStoriesQuery.format_validation_errors(exc)}, 400
        file = transfers.start_export(current_user.id, filters)
        return {"id": file.id, "message": "Story export queued."}, 202


class ExportFile(MethodView):
    @staticmethod
    def _ready_file(redis, file_id: str) -> FileTransfer:
        file = FileTransfer.get(redis, file_id, transfers.EXPORT, current_user.id)
        if file.state != "ready":
            raise TransferError("Export is not ready.")
        return file

    @auth_required("ADMIN_OPERATIONS")
    def get(self, file_id: str):
        redis = transfers.connection()
        file = self._ready_file(redis, file_id)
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

    @auth_required("ADMIN_OPERATIONS")
    def delete(self, file_id: str):
        redis = transfers.connection()
        self._ready_file(redis, file_id).delete(redis)
        return "", 204


def worker_file(file_id: str, purpose: str) -> FileTransfer:
    file = FileTransfer.get(transfers.connection(), file_id, purpose)
    if not compare_digest(request.headers.get(TOKEN_HEADER, "").encode(), file.worker_token.encode()):
        raise TransferError("Worker is not authorized for this file.", 403)
    return file


class ExportPage(MethodView):
    @api_key_required
    def get(self, file_id: str):
        return transfers.export_page(worker_file(file_id, transfers.EXPORT), request.args.get("after"))


class ProcessImport(MethodView):
    @api_key_required
    def post(self, file_id: str):
        return transfers.process_import(worker_file(file_id, transfers.IMPORT))


def initialize(app: Flask):
    story_transfer_bp = Blueprint("story_transfer", __name__, url_prefix=f"{Config.APPLICATION_ROOT}api")
    story_transfer_bp.register_error_handler(TransferError, transfer_error)
    story_transfer_bp.register_error_handler(RedisError, unavailable)

    story_transfer_bp.add_url_rule("/assess/imports", view_func=BeginUpload.as_view("begin_upload"))
    story_transfer_bp.add_url_rule("/assess/imports/<file_id>", view_func=Upload.as_view("upload"))
    story_transfer_bp.add_url_rule("/assess/imports/<file_id>/<int:index>", view_func=UploadPart.as_view("upload_part"))
    story_transfer_bp.add_url_rule("/assess/imports/<file_id>/complete", view_func=CompleteUpload.as_view("complete"))
    story_transfer_bp.add_url_rule("/settings/export-stories", view_func=ExportStories.as_view("export"))
    story_transfer_bp.add_url_rule("/settings/export-stories/<file_id>", view_func=ExportFile.as_view("download"))
    story_transfer_bp.add_url_rule("/worker/story-exports/<file_id>", view_func=ExportPage.as_view("export_page"))
    story_transfer_bp.add_url_rule("/worker/story-imports/<file_id>", view_func=ProcessImport.as_view("process_import"))

    app.register_blueprint(story_transfer_bp)
