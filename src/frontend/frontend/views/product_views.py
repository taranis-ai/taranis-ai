from typing import Any

from flask import abort, flash, redirect, render_template, request, url_for
from flask.typing import ResponseReturnValue
from flask_babel import gettext
from models.product import Product, ProductMetadata, ProductTypeChoice, PublisherPreset
from models.report import ReportItem
from requests import HTTPError, RequestException
from werkzeug.exceptions import HTTPException

from frontend.auth import auth_required
from frontend.cache_models import PagingData
from frontend.core_api import CoreApi
from frontend.data_persistence import DataPersistenceLayer
from frontend.filters import render_count, render_datetime, render_item_type, render_story_count, translate_product_message
from frontend.log import logger
from frontend.utils.router_helpers import is_htmx_request
from frontend.views.base_view import BaseView
from frontend.views.discussion_views import discussion_preview


class ProductView(BaseView):
    model = Product
    icon = "paper-airplane"
    htmx_list_template = "publish/product_table.html"
    htmx_update_template = "publish/product.html"
    edit_template = "publish/product_view.html"
    default_template = "publish/index.html"

    base_route = "publish.publish"
    edit_route = "publish.product"

    @classmethod
    def get_form_action(cls, object_id: str = "0") -> str:
        return cls.get_edit_route(product_id=object_id)

    @classmethod
    def _normalize_form_data(cls, form_data: dict[str, Any]) -> dict[str, Any]:
        form_data.pop("_continue_action", None)
        return form_data

    @classmethod
    def get_notification_from_dict(cls, response: dict[str, Any]) -> dict[str, Any]:
        notification = super().get_notification_from_dict(response)
        if isinstance(message := notification.get("message"), str):
            notification["message"] = translate_product_message(message)
        return notification

    @classmethod
    def get_default_actions(cls) -> list[dict[str, Any]]:
        actions = super().get_default_actions()
        actions.insert(
            1,
            {
                "label": "Create copy",
                "icon": "document-duplicate",
                "type": "link",
                "url_template": url_for("publish.product", product_id="0") + "?copy_from={item_id}",
            },
        )
        return actions

    @classmethod
    def get_columns(cls) -> list[dict[str, Any]]:
        return [
            {"title": "Title", "field": "title", "sortable": True, "renderer": None},
            {"title": "Created", "field": "created", "sortable": True, "renderer": render_datetime, "render_args": {"field": "created"}},
            {"title": "Type", "field": "type", "sortable": True, "renderer": render_item_type},
            {
                "title": "Reports",
                "field": "report_items",
                "sortable": True,
                "renderer": render_count,
                "render_args": {"field": "report_items"},
            },
            {
                "title": "Stories",
                "field": "story_count",
                "sortable": True,
                "renderer": render_story_count,
                "render_args": {"field": "story_count"},
            },
        ]

    @staticmethod
    def _supported_report_row(report: dict[str, Any]) -> dict[str, Any]:
        """Return a Report Items table row with the story count and the created timestamp cut to seconds."""
        row = dict(report)
        if isinstance(created := row.get("created"), str):
            row["created"] = created[:19]
        row["story_count"] = len(row.get("stories") or [])
        return row

    @staticmethod
    def _locked_report_rows(selected_report_ids: list[str], readable_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Rows for a locked editor: readable linked reports in full, restricted ones by ID only."""
        readable_by_id = {str(row["id"]): row for row in readable_rows}
        return [readable_by_id.get(report_id) or {"id": report_id, "restricted": True} for report_id in selected_report_ids]

    @classmethod
    def edit_view(cls, object_id: str = "0"):
        panel = is_htmx_request() and request.headers.get("HX-Target", "").split("#")[-1] == "report-product-preview"
        if not panel and not request.args.get("report_preview"):
            return super().edit_view(object_id)

        # Preview only the saved output, without applying the Product editor's Report preselection.
        report_id = request.args.get("report_id" if panel else "report_preview")
        status = 200
        product = None
        try:
            product = DataPersistenceLayer().get_required_object(Product, object_id)
        except HTTPError as exc:
            status = exc.response.status_code if exc.response is not None and exc.response.status_code in {403, 404} else 502
        except RequestException, ValueError:
            logger.exception("Could not load Product preview")
            status = 502
        return render_template("analyze/product_preview.html", product=product, report_id=report_id, standalone=not panel), status

    @classmethod
    def get_extra_context(cls, base_context: dict[str, Any]) -> dict[str, Any]:
        """Add publishers, selectable report rows, and compatible product types to the product editor context."""
        if cls.model_name() not in base_context:
            return base_context
        dpl = DataPersistenceLayer()
        base_context["publishers"] = []

        product: Product = base_context[cls.model_name()]
        if request.method == "GET" and cls.is_create_object_id(product.id) and (copy_from := request.args.get("copy_from")):
            source = dpl.get_object(ProductMetadata, copy_from)
            if source is None:
                abort(404)
            if warning := getattr(source, "report_access_warning", None):
                abort(403, description=translate_product_message(warning))
            product = Product(
                id="0",
                product_type_id=source.product_type_id,
                title=f"{source.title} Copy",
                description=source.description,
                report_items=list(source.report_items),
            )
            base_context[cls.model_name()] = product
            base_context["supported_reports"] = list(getattr(source, "supported_reports", None) or [])
        is_edit = product.id not in {None, "0"}
        if is_edit:
            base_context["comment_preview"] = discussion_preview("product", str(product.id))
            base_context["submit_text"] = gettext("Update Product - %(title)s", title=product.title)
            base_context["publishers"] = [{"id": p.id, "name": p.name} for p in dpl.get_objects(PublisherPreset)]
        if isinstance(error := base_context.get("error"), str):
            base_context["error"] = translate_product_message(error)
        base_context["is_edit"] = is_edit

        selected_report_items = [str(report_item_id) for report_item_id in product.report_items if report_item_id]
        supported_reports = base_context.get("supported_reports", list(getattr(product, "supported_reports", None) or []))

        report_access_warning = getattr(product, "report_access_warning", None)
        base_context["report_access_warning"] = report_access_warning
        resume_action = request.form.get("_continue_action")
        if (
            request.method in {"POST", "PUT"}
            and is_edit
            and not report_access_warning
            and not base_context.get("error")
            and not base_context.get("form_error")
            and resume_action in {"render", "publish"}
        ):
            base_context["resume_action"] = resume_action
        if not report_access_warning and (report_id := request.args.get("report_id")) and (report := dpl.get_object(ReportItem, report_id)):
            if report_id not in selected_report_items:
                selected_report_items.append(report_id)

            if all(str(item["id"]) != report_id for item in supported_reports):
                supported_reports.append(report.model_dump(mode="json"))

        base_context["selected_report_items"] = selected_report_items
        base_context["supported_reports"] = [cls._supported_report_row(report) for report in supported_reports]
        if report_access_warning:
            base_context["locked_report_rows"] = cls._locked_report_rows(selected_report_items, base_context["supported_reports"])

        report_ids = [] if report_access_warning else sorted(set(selected_report_items))
        product_types: list[ProductTypeChoice] = []
        # Bound URLs while requiring each choice to support the entire selection.
        for offset in range(0, max(1, len(report_ids)), 50):
            paging_data = PagingData(query_params={"report_ids": report_ids[offset : offset + 50]}).set_fetch_all()
            choices = list(dpl.get_objects(ProductTypeChoice, paging_data))
            if offset == 0:
                product_types = choices
            else:
                compatible_ids = {pt.id for pt in choices}
                product_types = [pt for pt in product_types if pt.id in compatible_ids]
        base_context["product_types"] = [{"id": pt.id, "name": pt.title} for pt in product_types]

        return base_context

    @classmethod
    @auth_required()
    def product_download(cls, product_id: str):
        try:
            core_resp = CoreApi().download_product(product_id)
            if core_resp.ok:
                # Older Core versions also returned presenter errors with status 200.
                if core_resp.headers.get("Content-Disposition", "").partition(";")[0].strip().lower() != "attachment":
                    abort(502)
                return CoreApi.stream_proxy(core_resp, "products_export")

            logger.error(f"Download product failed with status {core_resp.status_code}")
            return cls.get_notification_from_response(core_resp), 400
        except HTTPException:
            raise
        except Exception:
            logger.exception("Download product failed")
            error = gettext("Failed to download product")

        return render_template("notification/index.html", notification={"message": error, "error": True}), 400

    @classmethod
    @auth_required()
    def product_render(cls, product_id: str):
        report_id = request.form.get("report_preview") if not is_htmx_request() else None
        try:
            core_resp = CoreApi().render_product(product_id)
            if not report_id:
                return cls.render_worker_task_notification(core_resp), core_resp.status_code
            queued = core_resp.ok
        except HTTPException:
            raise
        except Exception:
            logger.exception("Render product failed")
            if not report_id:
                error = gettext("Failed to render product")
                return render_template("notification/index.html", notification={"message": error, "error": True}), 400
            queued = False

        if queued:
            flash(gettext("Render queued. Refresh to see the new output."), "success")
        else:
            flash(gettext("Failed to render Product"), "error")
        return redirect(url_for("publish.product", product_id=product_id, report_preview=report_id), code=303)

    @classmethod
    @auth_required()
    def product_publish(cls, product_id: str):
        try:
            publisher = request.form.get("publisher", "")
            core_resp = CoreApi().publish_product(product_id, publisher_id=publisher)
            if not core_resp.ok:
                return cls.get_notification_from_response(core_resp), core_resp.status_code

            return cls.render_worker_task_notification(core_resp), 200
        except HTTPException:
            raise
        except Exception:
            logger.exception("Publish product failed")
            error = gettext("Failed to publish product")

        return render_template("notification/index.html", notification={"message": error, "error": True}), 400

    def post(self, *args, **kwargs) -> tuple[str, int] | ResponseReturnValue:
        object_id = self._get_object_id(kwargs) or "0"
        if request.form.get("_action") == "delete":
            return self.delete_view(object_id) if not self.is_create_object_id(object_id) else abort(405)
        return self.update_view(object_id=object_id)

    def put(self, **kwargs) -> tuple[str, int] | ResponseReturnValue:
        object_id = self._get_object_id(kwargs)
        if object_id is None:
            return abort(405)
        return self.update_view(object_id=object_id)
