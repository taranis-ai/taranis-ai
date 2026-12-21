"""Stage private uploads and persist worker-prepared inventory in bounded batches."""

import hashlib
from datetime import timedelta

from models.sbom import SbomComponentBatch, SbomSummary, SbomUploadStatus
from redis.exceptions import RedisError

from core.managers import queue_manager
from core.managers.db_manager import db
from core.model.asset_sbom import AssetSbomComponent, AssetSbomImport, AssetSbomUpload
from core.model.task import Task
from core.model.user import User
from core.service.asset_sbom import SbomImportError, accessible_asset


PREPARATION_FAILED = "Unable to prepare the SBOM. Upload the file again to retry."
TERMINAL_STATUSES = {"READY", "FAILED"}


def upload_status(upload: AssetSbomUpload) -> dict:
    return SbomUploadStatus.model_validate(upload, from_attributes=True).model_dump(exclude_none=False)


def accessible_upload(upload_id: str, user: User | None = None) -> AssetSbomUpload:
    upload = db.session.scalar(db.select(AssetSbomUpload).filter_by(id=upload_id).with_for_update())
    if not upload or (user and (upload.user_id != user.id or upload.organization_id != user.organization_id)):
        raise SbomImportError("SBOM upload unavailable.", 404)
    owner = user or (db.session.get(User, upload.user_id) if upload.user_id else None)
    authorized = owner and owner.organization_id == upload.organization_id and "ASSETS_CREATE" in owner.get_permissions()
    if not owner or not authorized or (upload.target_asset_id and not accessible_asset(upload.target_asset_id, owner)):
        fail_upload(upload, "Access to this SBOM upload is no longer available.")
        db.session.commit()
        raise SbomImportError("SBOM upload unavailable.", 404)
    return upload


def fail_upload(upload: AssetSbomUpload, message: str = PREPARATION_FAILED) -> None:
    if upload.status in TERMINAL_STATUSES:
        return
    upload.status, upload.error, upload.source = "FAILED", message, None
    upload.partial_payload = None
    if upload.import_id and (record := db.session.get(AssetSbomImport, upload.import_id)):
        upload.import_id = None
        db.session.delete(record)


def refresh_upload(upload: AssetSbomUpload) -> None:
    if upload.status in TERMINAL_STATUSES:
        return
    task = Task.get_by_job_id(upload.id)
    age = upload.utcnow() - upload.updated
    expired = age > timedelta(hours=24 if upload.status == "QUEUED" else 1)
    # Allow for the commit-to-enqueue gap. A Redis restart can discard a queued job.
    if upload.status == "QUEUED" and not expired and age > timedelta(minutes=1):
        redis = queue_manager.queue_manager.redis
        if redis is not None:
            try:
                expired = queue_manager.active_job_status(redis, upload.id) is None
            except RedisError:
                # A broker outage does not prove that the queued job was lost.
                pass
    if expired or (task and task.status == "FAILURE"):
        fail_upload(upload)


def stage_upload(raw: bytes, filename: str, user: User, target_asset_id: str | None) -> AssetSbomUpload:
    manager = queue_manager.queue_manager
    if manager.queue_action_error():
        raise SbomImportError("SBOM processing is unavailable. Please try again later.", 503)
    if not user.organization_id:
        raise SbomImportError("An organization is required to import an SBOM.", 403)
    if target_asset_id and not accessible_asset(target_asset_id, user):
        raise SbomImportError("Asset not found.", 404)
    digest = hashlib.sha256(raw).hexdigest()
    # Serialize the first upload too, when there is no existing upload row to lock.
    db.session.execute(db.update(User).where(User.id == user.id).values(name=User.name))
    previous = db.session.scalars(
        db.select(AssetSbomUpload)
        .filter_by(user_id=user.id, organization_id=user.organization_id, target_asset_id=target_asset_id, sha256=digest)
        .where(AssetSbomUpload.status != "FAILED")
        .order_by(AssetSbomUpload.created.desc())
        .with_for_update()
    )
    for upload in previous:
        refresh_upload(upload)
        if upload.status == "READY":
            record = db.session.get(AssetSbomImport, upload.import_id)
            if not record or (
                record.asset_id and ((target_asset_id and record.asset_id != target_asset_id) or not accessible_asset(record.asset_id, user))
            ):
                continue
        if upload.status != "FAILED":
            db.session.commit()
            return upload
    upload = AssetSbomUpload(
        user_id=user.id, organization_id=user.organization_id, target_asset_id=target_asset_id, filename=filename, sha256=digest, source=raw
    )
    db.session.add(upload)
    db.session.commit()
    if not manager.enqueue_task(
        "misc",
        "sbom_import_task",
        upload.id,
        job_id=upload.id,
        job_timeout=1800,
        meta={"task": "sbom_import_task", "user_id": upload.user_id, "worker_id": upload.id, "worker_type": "sbom_import_task"},
    ):
        fail_upload(upload, "Unable to queue SBOM processing. Upload the file again to retry.")
        db.session.commit()
        raise SbomImportError(upload.error, 503)
    return upload


def begin_preview(upload: AssetSbomUpload, summary: SbomSummary) -> None:
    if upload.status in TERMINAL_STATUSES or upload.import_id:
        return
    assert upload.user_id is not None
    record = AssetSbomImport(upload.filename, upload.sha256, upload.user_id, upload.organization_id, summary.model_dump())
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
    upload.status, upload.source = "READY", None
    upload.partial_payload = None


def expire_uploads() -> None:
    """Release abandoned source files even when the user never returns to the progress page."""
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
