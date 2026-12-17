from flask import Blueprint, Flask, request

from frontend.views.asset_sbom_views import asset_inventory, preview_sbom, sbom_progress, upload_sbom
from frontend.views.asset_views import AssetView


def init(app: Flask):
    asset_bp = Blueprint("assets", __name__, url_prefix=f"{app.config['APPLICATION_ROOT']}")

    @asset_bp.before_request
    def sbom_upload_limit():
        # JWT verification reads the multipart CSRF field before the view runs.
        if request.endpoint == "assets.sbom_upload" and request.method == "POST":
            request.max_content_length = app.config["SBOM_MAX_CONTENT_LENGTH"]

    asset_bp.add_url_rule("/assets", view_func=AssetView.as_view("assets"))
    asset_bp.add_url_rule("/assets/cti", view_func=AssetView.all_cti_dialog, endpoint="assets_cti")
    asset_bp.add_url_rule("/assets/<string:asset_id>", view_func=AssetView.as_view("asset"))
    asset_bp.add_url_rule("/assets/<string:asset_id>/cti", view_func=AssetView.cti_dialog, endpoint="asset_cti")

    asset_bp.add_url_rule("/assets/sbom-uploads/<string:upload_id>", view_func=sbom_progress, endpoint="sbom_progress")
    asset_bp.add_url_rule("/assets/import-sbom", view_func=upload_sbom, endpoint="sbom_upload", methods=["GET", "POST"])
    asset_bp.add_url_rule("/assets/sbom-imports/<string:import_id>", view_func=preview_sbom, endpoint="sbom_preview", methods=["GET", "POST"])
    asset_bp.add_url_rule("/assets/<string:asset_id>/sbom", view_func=asset_inventory, endpoint="asset_sbom")

    app.register_blueprint(asset_bp)
