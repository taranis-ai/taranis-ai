from flask import Blueprint, Flask

from frontend.views.product_views import ProductView, translate_product_access_message


def init(app: Flask):
    publish_bp = Blueprint("publish", __name__, url_prefix=f"{app.config['APPLICATION_ROOT']}")

    publish_bp.add_url_rule("/publish", view_func=ProductView.as_view("publish"))
    publish_bp.add_url_rule("/publish/<string:product_id>", view_func=ProductView.as_view("product"))
    publish_bp.add_url_rule("/product/<string:product_id>", view_func=ProductView.as_view("product_"))
    publish_bp.add_url_rule(
        "/product/<string:product_id>/download", view_func=ProductView.product_download, methods=["GET"], endpoint="product_download"
    )
    publish_bp.add_url_rule(
        "/product/<string:product_id>/render", view_func=ProductView.product_render, methods=["POST"], endpoint="product_render"
    )
    publish_bp.add_url_rule(
        "/product/<string:product_id>/publish", view_func=ProductView.product_publish, methods=["POST"], endpoint="product_publish"
    )

    publish_bp.add_app_template_filter(translate_product_access_message)
    app.register_blueprint(publish_bp)
