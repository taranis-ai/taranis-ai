from flask import Blueprint, Flask

from frontend.views.asset_cve_views import asset_cves
from frontend.views.asset_intelligence_views import asset_scan, asset_triggers
from frontend.views.asset_sbom_views import (
    asset_inventory,
    asset_services,
    discovery_progress,
    discovery_upload,
    preview_sbom,
    sbom_progress,
    upload_sbom,
)
from frontend.views.asset_tactical_views import tactical
from frontend.views.asset_terrain_views import edit_terrain, terrain
from frontend.views.asset_views import AssetView, component_news


def init(app: Flask):
    asset_bp = Blueprint("assets", __name__, url_prefix=f"{app.config['APPLICATION_ROOT']}")

    asset_bp.add_url_rule("/assets", view_func=AssetView.as_view("assets"))
    asset_bp.add_url_rule("/assets/cti", view_func=AssetView.all_cti_dialog, endpoint="assets_cti")
    asset_bp.add_url_rule("/assets/cves", view_func=asset_cves, endpoint="assets_cves")
    asset_bp.add_url_rule("/assets/tactical", view_func=tactical, endpoint="tactical")
    for view in ("topology", "geography"):
        asset_bp.add_url_rule(f"/assets/{view}", endpoint=view, view_func=terrain, defaults={"view": view})
        asset_bp.add_url_rule(f"/assets/{view}", endpoint=f"edit_{view}", view_func=edit_terrain, defaults={"view": view}, methods=["POST"])
    asset_bp.add_url_rule("/assets/<string:asset_id>/cves", view_func=asset_cves, endpoint="asset_cves")
    asset_bp.add_url_rule("/assets/<string:asset_id>", view_func=AssetView.as_view("asset"))
    asset_bp.add_url_rule("/assets/<string:asset_id>/components/<string:component_id>/news", view_func=component_news)
    asset_bp.add_url_rule("/assets/<string:asset_id>/cti", view_func=AssetView.cti_dialog, endpoint="asset_cti")

    asset_bp.add_url_rule("/assets/discovery-imports", view_func=discovery_upload, methods=["POST"])
    asset_bp.add_url_rule("/assets/discovery-imports/<string:upload_id>", view_func=discovery_progress, methods=["GET", "POST"])
    asset_bp.add_url_rule("/assets/<string:asset_id>/services", view_func=asset_services)
    asset_bp.add_url_rule("/assets/sbom-uploads/<string:upload_id>", view_func=sbom_progress, endpoint="sbom_progress")
    asset_bp.add_url_rule("/assets/import-sbom", view_func=upload_sbom, endpoint="sbom_upload", methods=["GET", "POST"])
    asset_bp.add_url_rule("/assets/sbom-imports/<string:import_id>", view_func=preview_sbom, endpoint="sbom_preview", methods=["GET", "POST"])
    asset_bp.add_url_rule("/assets/<string:asset_id>/sbom", view_func=asset_inventory, endpoint="asset_sbom")
    asset_bp.add_url_rule("/assets/<string:asset_id>/triggers", view_func=asset_triggers, endpoint="asset_triggers", methods=["GET", "POST"])
    asset_bp.add_url_rule("/assets/<string:asset_id>/match-runs", view_func=asset_scan, endpoint="asset_scan", methods=["GET", "POST"])

    asset_bp.add_url_rule(
        "/assets/<string:asset_id>/sbom/cves/<string:cve_id>",
        view_func=AssetView.cve_matching,
        endpoint="asset_cve_matching",
        methods=["POST"],
    )
    app.register_blueprint(asset_bp)
