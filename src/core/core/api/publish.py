from flask import Blueprint, Flask, jsonify, request
from flask.views import MethodView
from flask_jwt_extended import current_user

from core.config import Config
from core.managers import queue_manager
from core.managers.auth_manager import auth_required
from core.managers.decorators import extract_args
from core.model import product, product_type, publisher_preset
from core.service.cache_invalidation import SCOPE_PUBLISH_VIEWS, invalidate_frontend_cache_on_success
from core.service.product import ProductService


class ProductTypes(MethodView):
    @auth_required("PUBLISH_ACCESS")
    def get(self):
        return product_type.ProductType.get_all_for_api(None, with_count=False, user=current_user)


class ProductChoices(MethodView):
    @auth_required("PUBLISH_ACCESS")
    def get(self):
        return product.Product.get_choices_for_api(current_user)


class ProductTypeChoices(MethodView):
    @auth_required("PUBLISH_ACCESS")
    def get(self):
        return product_type.ProductType.get_choices_for_api(current_user, request.args.getlist("report_ids"))


class ProductMetadata(MethodView):
    @auth_required("PUBLISH_ACCESS")
    def get(self, product_id: str):
        return product.Product.get_for_api(product_id, current_user, include_render=False)


class PublisherPresets(MethodView):
    @auth_required("PUBLISH_ACCESS")
    @extract_args("search", "page", "limit", "sort", "order", "fetch_all")
    def get(self, preset_id: str | None = None, filter_args: dict | None = None):
        if preset_id:
            return publisher_preset.PublisherPreset.get_for_publish_api(preset_id)
        return publisher_preset.PublisherPreset.get_all_for_publish_api(filter_args)


class Products(MethodView):
    @auth_required("PUBLISH_ACCESS")
    def get(self, product_id: str | None = None):
        if product_id:
            return product.Product.get_for_api(product_id, current_user)

        filter_keys = ["search", "range", "sort", "order", "page", "limit", "offset", "fetch_all"]
        filter_args: dict[str, str | int | list] = {k: v for k, v in request.args.items() if k in filter_keys}

        return product.Product.get_all_for_api(filter_args=filter_args, with_count=True, user=current_user)

    @auth_required("PUBLISH_CREATE")
    def post(self):
        data = request.json or {}
        selected_type = product_type.ProductType.get(data.get("product_type_id"))
        if selected_type is None:
            return {"error": "Product type not found"}, 404
        if not selected_type.allowed_with_acl(current_user, require_write_access=False):
            return {"error": "User does not have access to this product type"}, 403
        if report_ids := data.get("report_items"):
            response, status = product_type.ProductType.get_choices_for_api(current_user, report_ids)
            if status != 200:
                return response, status
            if selected_type.id not in {item["id"] for item in response["items"]}:
                return {"error": "Selected product type does not support the selected reports"}, 400
        new_product = product.Product.add(data, user_id=current_user.id)
        invalidate_frontend_cache_on_success(201, scopes=(SCOPE_PUBLISH_VIEWS,))
        response = {"message": "New Product created", "id": new_product.id, "product": new_product.to_detail_dict(user=current_user)}
        if new_product.auto_publish_restricted:
            response["warning"] = product.Product.AUTO_PUBLISH_RESTRICTED_MESSAGE
        return jsonify(response), 201

    @auth_required("PUBLISH_UPDATE")
    def put(self, product_id: str | None = None):
        if not product_id:
            return {"error": "No product_id provided"}, 400
        response, status = product.Product.update(product_id, request.json, user=current_user)
        invalidate_frontend_cache_on_success(status, scopes=(SCOPE_PUBLISH_VIEWS,), object_ids={"product": product_id})
        return response, status

    @auth_required("PUBLISH_DELETE")
    def delete(self, product_id: str | None = None):
        if not product_id:
            return {"error": "No product_id provided"}, 400
        selected_product = product.Product.get(product_id)
        if selected_product is None:
            return {"error": "Product not found"}, 404
        if not selected_product.product_type or not selected_product.product_type.allowed_with_acl(current_user, require_write_access=True):
            return {"error": "User is not allowed to delete product"}, 403
        response, status = product.Product.delete(product_id)
        invalidate_frontend_cache_on_success(status, scopes=(SCOPE_PUBLISH_VIEWS,), object_ids={"product": product_id})
        return response, status


class PublishProduct(MethodView):
    @auth_required("PUBLISH_PRODUCT")
    def post(self, product_id: str, publisher_id: str):
        response, status = queue_manager.queue_manager.publish_product(product_id, publisher_id, user_id=current_user.id)
        invalidate_frontend_cache_on_success(status, scopes=(SCOPE_PUBLISH_VIEWS,), object_ids={"product": product_id})
        return response, status


class ProductsRender(MethodView):
    @auth_required("PUBLISH_ACCESS")
    def post(self, product_id: str):
        response, status = queue_manager.queue_manager.generate_product(product_id, user_id=current_user.id)
        invalidate_frontend_cache_on_success(status, scopes=(SCOPE_PUBLISH_VIEWS,), object_ids={"product": product_id})
        return response, status

    @auth_required("PUBLISH_ACCESS")
    def get(self, product_id: str):
        selected_product = product.Product.get(product_id)
        if selected_product is None:
            return {"error": "Product not found"}, 404
        if not selected_product.product_type or not selected_product.product_type.allowed_with_acl(current_user, require_write_access=False):
            return {"error": "User is not allowed to read product"}, 403
        return ProductService.get_render(selected_product, current_user)


class AutoRenderProducts(MethodView):
    @auth_required("PUBLISH_ACCESS")
    def get(self, report_item_id: str):
        products, error = ProductService.autopublish_product(report_item_id, current_user)
        if products:
            # Restricted linked content can turn auto-publish off on these products.
            invalidate_frontend_cache_on_success(200, scopes=(SCOPE_PUBLISH_VIEWS,))
        if error:
            return error
        product_list = [product.to_dict() for product in products]
        return {"products": product_list}, 200


class PublishedReports(MethodView):
    def get(self, product_id: str):
        return ProductService.get_published_report(product_id)


def initialize(app: Flask):
    publish_bp = Blueprint("publish", __name__, url_prefix=f"{Config.APPLICATION_ROOT}api/publish")
    published_reports_bp = Blueprint("published_reports", __name__, url_prefix=f"{Config.APPLICATION_ROOT}reports")

    publish_bp.add_url_rule("/products/<string:product_id>/render", view_func=ProductsRender.as_view("render_product"))
    publish_bp.add_url_rule(
        "/products/<string:product_id>/publishers/<string:publisher_id>", view_func=PublishProduct.as_view("publish_product")
    )
    publish_bp.add_url_rule("/products", view_func=Products.as_view("products"), methods=["GET", "POST"])
    publish_bp.add_url_rule("/products/<string:product_id>", view_func=Products.as_view("product"), methods=["GET", "PUT", "DELETE"])
    publish_bp.add_url_rule("/product-types", view_func=ProductTypes.as_view("product_types"))
    publish_bp.add_url_rule("/product-choices", view_func=ProductChoices.as_view("product_choices"))
    publish_bp.add_url_rule("/product-type-choices", view_func=ProductTypeChoices.as_view("product_type_choices"))
    publish_bp.add_url_rule("/product-metadata/<string:product_id>", view_func=ProductMetadata.as_view("product_metadata"))
    publish_bp.add_url_rule("/publisher-presets", view_func=PublisherPresets.as_view("publisher_presets"))
    publish_bp.add_url_rule("/publisher-presets/<string:preset_id>", view_func=PublisherPresets.as_view("publisher_preset"))
    publish_bp.add_url_rule("/products/auto-render/<string:report_item_id>", view_func=AutoRenderProducts.as_view("auto_render_products"))
    published_reports_bp.add_url_rule("/<string:product_id>", view_func=PublishedReports.as_view("published_report"))
    app.register_blueprint(publish_bp)
    app.register_blueprint(published_reports_bp)
