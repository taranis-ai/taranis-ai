"""Queue preparation, review the private preview, then create or update an asset."""

from contextlib import suppress

from flask import flash, redirect, render_template, request, url_for
from flask_jwt_extended import current_user
from models.sbom import SBOM_MAX_BYTES, SbomInventory, SbomUploadStatus
from requests import RequestException

from frontend.auth import auth_required
from frontend.data_persistence import DataPersistenceLayer
from frontend.log import logger
from frontend.views.asset_views import asset_display_name


def _render_upload(target_id=None, error=None, status=200, read_only=False):
    return render_template(
        "assets/sbom_upload.html",
        target_asset_id=target_id,
        asset_name=asset_display_name(target_id),
        error=error,
        read_only=read_only,
        sbom_max_bytes=SBOM_MAX_BYTES,
    ), status


def _render_inventory(inventory: SbomInventory, preview=False, error=None, status=200):
    return render_template(
        "assets/sbom_inventory.html",
        inventory=inventory,
        preview=preview,
        error=error,
        name=request.form.get("name", inventory.summary.suggested_name),
        tags_text=request.form.get("tags_text", ""),
        group_id=request.form.get("asset_group_id", ""),
        description=request.form.get("description", inventory.summary.description[:10000]),
        asset_name=inventory.comparison.asset_name if inventory.comparison else asset_display_name(inventory.asset_id),
    ), status


@auth_required("ASSETS_CREATE")
def upload_sbom():
    return _render_upload(target_id=request.args.get("asset_id"))


@auth_required("ASSETS_CREATE")
def sbom_progress(upload_id: str):
    target_id = request.args.get("asset_id")
    progress = None
    error, status = None, 200
    try:
        progress = DataPersistenceLayer().get_required_object(SbomUploadStatus, upload_id)
        target_id = progress.target_asset_id
        if progress.status == "READY" and progress.import_id:
            target = url_for("assets.sbom_preview", import_id=progress.import_id, asset_id=target_id)
            if request.headers.get("HX-Request"):
                return "", 200, {"HX-Redirect": target}
            return redirect(target, code=303)
    except (RequestException, ValueError) as exc:
        logger.exception("SBOM processing status unavailable")
        status = exc.response.status_code if isinstance(exc, RequestException) and exc.response is not None else 502
        error = "Unable to load SBOM processing status. Please reload this page."
    return render_template(
        "assets/sbom_progress.html",
        progress=progress,
        upload_id=upload_id,
        target_asset_id=target_id,
        asset_name=asset_display_name(target_id),
        error=error,
    ), status


def _applied_redirect(asset_id: str, message: str):
    if "ASSETS_ACCESS" in current_user.permissions:
        return redirect(url_for("assets.asset_sbom", asset_id=asset_id), code=303)
    flash(message, "success")
    return redirect(url_for("assets.sbom_upload"), code=303)


@auth_required("ASSETS_CREATE")
def preview_sbom(import_id: str):
    persistence = DataPersistenceLayer()
    target_id = request.args.get("asset_id", "")
    error = None
    status = 200
    try:
        if request.method == "POST":
            if target_id:
                response = persistence.api.api_put(
                    f"/assets/{target_id}/sbom",
                    {
                        "import_id": import_id,
                        "enable_software_matching": "enable_software_matching" in request.form,
                        "expected_sha256": request.form.get("expected_sha256") or None,
                    },
                )
            else:
                response = persistence.api.api_post(
                    f"/assets/sbom-imports/{import_id}",
                    {
                        "enable_software_matching": "enable_software_matching" in request.form,
                        "name": request.form.get("name", ""),
                        "asset_group_id": request.form.get("asset_group_id", ""),
                        "description": request.form.get("description", ""),
                        "tags": request.form.get("tags_text", "").splitlines(),
                    },
                )
            payload = response.json()
            if response.ok:
                return _applied_redirect(payload["id"], payload["message"])
            error, status = payload.get("error", "Unable to apply this SBOM."), response.status_code
        inventory = persistence.get_required_object(
            SbomInventory, f"sbom-imports/{import_id}", {"page": request.args.get("page", 1), "asset_id": target_id}
        )
        if inventory.asset_id and (not target_id or target_id == inventory.asset_id):
            return _applied_redirect(inventory.asset_id, "This SBOM has already been applied.")
        return _render_inventory(inventory, preview=True, error=error, status=status)
    except (RequestException, ValueError) as exc:
        return _inventory_error(exc, target_id, read_only=False)


@auth_required("ASSETS_ACCESS")
def asset_inventory(asset_id: str):
    try:
        inventory = DataPersistenceLayer().get_required_object(SbomInventory, f"{asset_id}/sbom", {"page": request.args.get("page", 1)})
        return _render_inventory(inventory)
    except (RequestException, ValueError) as exc:
        return _inventory_error(exc, asset_id, read_only=True)


def _inventory_error(exc, target_id, read_only):
    status = 502
    message = "Unable to load the inventory. Please try again." if read_only else "Unable to load the SBOM preview. Please try again."
    if isinstance(exc, RequestException) and exc.response is not None:
        status = exc.response.status_code
        if status < 500:
            with suppress(ValueError):
                payload = exc.response.json()
                if isinstance(payload, dict) and payload.get("error"):
                    message = payload["error"]
    else:
        logger.exception("SBOM inventory unavailable")
    if request.headers.get("HX-Request"):
        return render_template("notification/index.html", notification={"message": message, "error": True}, oob=False), status
    return _render_upload(target_id=target_id, error=message, read_only=read_only, status=status)
