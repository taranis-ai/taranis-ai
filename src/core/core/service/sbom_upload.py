"""Stage private uploads and persist worker-prepared inventory in bounded batches."""

import hashlib
from datetime import timedelta
from secrets import compare_digest

from models.file_transfer import PART_SIZE, FileTransfer, TransferError
from models.sbom import SBOM_MAX_BYTES, SbomComponentBatch, SbomPreparation, SbomUploadRequest, SbomUploadStatus
from redis.exceptions import RedisError
from werkzeug.utils import secure_filename

from core.config import Config
from core.log import logger
from core.managers import queue_manager
from core.managers.db_manager import db
from core.model.asset_sbom import AssetSbomComponent, AssetSbomImport, AssetSbomUpload
from core.model.user import User
from core.service.asset_sbom import SbomImportError, accessible_asset
from core.service.task_events import notify_task_change


PREPARATION_FAILED = "Unable to prepare the SBOM. Upload the file again to retry."
TERMINAL_STATUSES = {"READY", "FAILED"}


def upload_status(upload: AssetSbomUpload) -> dict:
    return SbomUploadStatus.model_validate(upload, from_attributes=True).model_dump(exclude_none=False)


def worker_file(upload: AssetSbomUpload, token: str) -> FileTransfer:
    file = FileTransfer.get(connection(), upload.file_id, "sbom", upload.user_id)
    if not compare_digest(token.encode(), file.worker_token.encode()):
        raise SbomImportError("Worker is not authorized for this upload.", 403)
    return file


def accessible_upload(upload_id: str, user: User | None = None, worker_token: str = "") -> AssetSbomUpload:
    upload = db.session.scalar(db.select(AssetSbomUpload).filter_by(id=upload_id).with_for_update())
    if not upload or (user and (upload.user_id != user.id or upload.organization_id != user.organization_id)):
        raise SbomImportError("SBOM upload unavailable.", 404)
    if not user and worker_file(upload, worker_token).state != "processing":
        raise SbomImportError("Worker has not claimed this upload.", 403)
    owner = user or (db.session.get(User, upload.user_id) if upload.user_id else None)
    authorized = owner and owner.organization_id == upload.organization_id and "ASSETS_CREATE" in owner.get_permissions()
    if not owner or not authorized or (upload.target_asset_id and not accessible_asset(upload.target_asset_id, owner)):
        fail_upload(upload, "Access to this SBOM upload is no longer available.")
        db.session.commit()
        raise SbomImportError("SBOM upload unavailable.", 404)
    return upload


def _release_transfer(redis, file_id: str, user_id: str | None) -> None:
    # A worker can claim a ready file once between the read and delete.
    for attempt in range(2):
        try:
            FileTransfer.get(redis, file_id, "sbom", user_id).delete(redis)
            return
        except TransferError as exc:
            if exc.status == 404:
                return
            if exc.status != 409 or attempt:
                raise


def fail_upload(upload: AssetSbomUpload, message: str = PREPARATION_FAILED) -> None:
    if upload.status in TERMINAL_STATUSES:
        return
    redis = queue_manager.queue_manager.redis
    if redis is not None:
        try:
            _release_transfer(redis, upload.file_id, upload.user_id)
        except (RedisError, TransferError):
            logger.exception("Could not release the SBOM transfer before expiry")
    upload.status, upload.error = "FAILED", message
    upload.partial_payload = None
    if upload.import_id and (record := db.session.get(AssetSbomImport, upload.import_id)):
        upload.import_id = None
        db.session.delete(record)


def refresh_upload(upload: AssetSbomUpload) -> None:
    if upload.status in TERMINAL_STATUSES:
        return
    age = upload.utcnow() - upload.updated
    expired = age > timedelta(hours=24 if upload.status == "QUEUED" else 1)
    redis = queue_manager.queue_manager.redis
    if not expired and redis is not None:
        try:
            # The source can expire before its queued job, even during the enqueue grace period.
            FileTransfer.get(redis, upload.file_id, "sbom", upload.user_id)
            if upload.status == "QUEUED" and age > timedelta(minutes=1):
                expired = queue_manager.active_job_status(redis, upload.id) is None
        except TransferError:
            expired = True
    if expired:
        fail_upload(upload)


def connection():
    manager = queue_manager.queue_manager
    if manager.queue_action_error() or manager.redis is None:
        raise SbomImportError("SBOM processing is unavailable. Please try again later.", 503)
    return manager.redis


def check_target(user: User, target_id: str | None) -> None:
    if not user.organization_id:
        raise SbomImportError("An organization is required to import an SBOM.", 403)
    if target_id and not accessible_asset(target_id, user):
        raise SbomImportError("Asset not found.", 404)


def reserve_upload(data: SbomUploadRequest, user: User, target_id: str | None) -> tuple[dict, int]:
    check_target(user, target_id)
    redis = connection()
    options = {
        "organization_id": user.organization_id,
        "target_asset_id": target_id,
        "filename": secure_filename(data.filename)[:255] or "sbom.json",
    }
    # A retry replays the parts. Redis checks each part against its original digest.
    for file in FileTransfer.active(redis, user.id):
        if file.purpose != "sbom":
            continue
        moved = file.options["organization_id"] != user.organization_id
        if moved or file.state != "writing":
            upload = db.session.scalar(db.select(AssetSbomUpload).filter_by(file_id=file.id, user_id=user.id).with_for_update())
            if not upload or upload.status in TERMINAL_STATUSES:
                _release_transfer(redis, file.id, user.id)
                continue
            if moved:
                fail_upload(upload, "Access to this SBOM upload is no longer available.")
            else:
                refresh_upload(upload)
            db.session.commit()
            if upload.status == "FAILED":
                continue
        if file.options == options and file.expected == data.size:
            return {"id": file.id, "part_size": PART_SIZE}, 200
        if file.state == "writing":
            return {"error": "Finish or discard your previous SBOM upload.", "unfinished_id": file.id}, 409
    file = FileTransfer.begin(
        redis,
        user.id,
        "sbom",
        min(SBOM_MAX_BYTES, Config.TRANSFER_MAX_BYTES),
        Config.TRANSFER_MAX_FILES,
        Config.TRANSFER_TTL_SECONDS,
        expected=data.size,
        options=options,
    )
    return {"id": file.id, "part_size": PART_SIZE}, 201


def discard_file(file_id: str, user: User) -> None:
    redis = connection()
    file = FileTransfer.get(redis, file_id, "sbom", user.id)
    if file.options["organization_id"] != user.organization_id or file.state != "writing":
        raise TransferError("Only unfinished uploads can be discarded.")
    file.delete(redis)


def user_file(file_id: str, user: User) -> FileTransfer:
    file = FileTransfer.get(connection(), file_id, "sbom", user.id)
    if user.organization_id != file.options["organization_id"]:
        raise SbomImportError("SBOM upload unavailable.", 404)
    check_target(user, file.options["target_asset_id"])
    return file


def stage_upload(file_id: str, user: User) -> AssetSbomUpload:
    redis = connection()
    # Serialize completion and deduplication, including the first upload for this user.
    db.session.execute(db.update(User).where(User.id == user.id).values(name=User.name))
    owned = db.select(AssetSbomUpload).filter_by(user_id=user.id, organization_id=user.organization_id)
    upload = db.session.scalar(owned.filter_by(file_id=file_id).with_for_update())
    if upload:
        check_target(user, upload.target_asset_id)
        if upload.status != "QUEUED" or queue_manager.active_job_status(redis, upload.id):
            refresh_upload(upload)
            db.session.commit()
            return upload
    file = user_file(file_id, user)
    if file.size != file.expected or file.state != "writing":
        raise TransferError("File is incomplete or already queued.")
    if not upload:
        # Fixed part boundaries let Core identify duplicate files without downloading them.
        digest = hashlib.sha256("".join(file.checksums).encode()).hexdigest()
        target_id = file.options["target_asset_id"]
        previous = owned.filter_by(target_asset_id=target_id, parts_digest=digest).where(AssetSbomUpload.status != "FAILED")
        for prior in db.session.scalars(previous.with_for_update()):
            refresh_upload(prior)
            if prior.status == "QUEUED" and not queue_manager.active_job_status(redis, prior.id):
                continue
            if prior.status == "READY":
                record = db.session.get(AssetSbomImport, prior.import_id)
                if not record or (record.asset_id and not accessible_asset(record.asset_id, user)):
                    continue
            if prior.status != "FAILED":
                file.delete(redis)
                db.session.commit()
                return prior
        upload = AssetSbomUpload(user.id, user.organization_id, target_id, file.options["filename"], file.id, digest)
        db.session.add(upload)
    db.session.commit()

    def enqueue(pipe):
        if not queue_manager.queue_manager.enqueue_task(
            "misc",
            "sbom_import_task",
            file.id,
            job_id=upload.id,
            pipeline=pipe,
            job_timeout=1800,
            meta={"task": "sbom_import_task", "user_id": upload.user_id, "worker_id": upload.id, "worker_type": "sbom_import_task"},
        ):
            raise TransferError("Unable to queue SBOM processing. Retry the upload.", 503)

    file.finish(redis, enqueue=enqueue)
    notify_task_change([user.id])
    return upload


def begin_preview(upload: AssetSbomUpload, prepared: SbomPreparation) -> None:
    if upload.status in TERMINAL_STATUSES or upload.import_id:
        return
    assert upload.user_id is not None
    record = AssetSbomImport(upload.filename, prepared.sha256, upload.user_id, upload.organization_id, prepared.summary.model_dump())
    db.session.add(record)
    db.session.flush()
    upload.import_id = record.id
    upload.status = "PROCESSING"


def persist_batch(upload: AssetSbomUpload, batch: SbomComponentBatch) -> None:
    record = db.session.get(AssetSbomImport, upload.import_id) if upload.import_id else None
    if upload.status != "PROCESSING" or not record:
        raise SbomImportError("This SBOM is not accepting prepared inventory.", 409)
    received = upload.components_received
    expected = record.summary["component_count"]
    if batch.offset + len(batch.items) <= received:
        return
    if batch.offset != received or received + len(batch.items) > expected:
        raise SbomImportError("SBOM batches must arrive in order.", 409)
    rows = [
        {"import_id": record.id, "position": position, "inventory": item.model_dump(exclude={"id"})}
        for position, item in enumerate(batch.items, start=received)
    ]
    db.session.execute(db.insert(AssetSbomComponent), rows)
    upload.components_received += len(batch.items)


def finish_preview(upload: AssetSbomUpload) -> None:
    if upload.status == "READY":
        return
    record = db.session.get(AssetSbomImport, upload.import_id) if upload.import_id else None
    if not record or upload.status != "PROCESSING" or upload.components_received != record.summary["component_count"]:
        raise SbomImportError("The prepared SBOM is incomplete.", 409)
    upload.status = "READY"
    upload.partial_payload = None


def expire_uploads() -> None:
    """Discard abandoned partial previews even when the user never returns to the progress page."""
    now = AssetSbomUpload.utcnow()
    stale_ids = db.session.scalars(
        db.select(AssetSbomUpload.id).where(
            ((AssetSbomUpload.status == "QUEUED") & (AssetSbomUpload.updated < now - timedelta(hours=24)))
            | ((AssetSbomUpload.status == "PROCESSING") & (AssetSbomUpload.updated < now - timedelta(hours=1)))
        )
    ).all()
    for upload_id in stale_ids:
        upload = db.session.scalar(db.select(AssetSbomUpload).filter_by(id=upload_id).with_for_update())
        if upload:
            refresh_upload(upload)
            db.session.commit()
