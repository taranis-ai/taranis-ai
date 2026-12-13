from secrets import token_urlsafe

from flask import Blueprint, Flask, redirect, render_template, request, session, url_for
from flask.views import MethodView
from flask_jwt_extended import current_user
from models.taranis_connector import INTEGRATION_WARNING, SETTINGS_ERROR, ConnectorSettings
from pydantic import ValidationError
from redis.exceptions import RedisError

from frontend.auth import admin_required
from frontend.cache import cache
from frontend.core_api import CoreApi
from frontend.log import logger
from frontend.utils.router_helpers import is_htmx_request
from frontend.views import (
    ACLView,
    AdminDashboardView,
    AdminNotificationView,
    AttributeView,
    BotView,
    ConnectorView,
    OrganizationView,
    ProductTypeView,
    PublisherView,
    ReportItemTypeView,
    RoleView,
    SourceGroupView,
    SourceView,
    TemplateView,
    UserView,
    WordListView,
)
from frontend.views.admin_views.scheduler_views import (
    ScheduleQueuesAPI,
    SchedulerView,
)


class ImportUsers(MethodView):
    @admin_required()
    def get(self):
        return UserView.import_view()

    @admin_required()
    def post(self):
        return UserView.import_post_view()


class ExportOSINTSources(MethodView):
    @admin_required()
    def get(self):
        return SourceView.export_view()


class ImportOSINTSources(MethodView):
    @admin_required()
    def get(self):
        return SourceView.import_view()

    @admin_required()
    def post(self):
        return SourceView.import_post_view()


class BulkCreateOSINTSources(MethodView):
    @admin_required()
    def get(self):
        return SourceView.bulk_create_view()

    @admin_required()
    def post(self):
        return SourceView.bulk_create_post_view()


class CuratedOSINTSourceLists(MethodView):
    @admin_required()
    def get(self):
        return SourceView.curated_lists_view()

    @admin_required()
    def post(self):
        return SourceView.curated_lists_post_view()


class OSINTSourceCollect(MethodView):
    @admin_required()
    def post(self, osint_source_id: str | None = None):
        if osint_source_id:
            return SourceView.collect_osint_source(osint_source_id)
        return SourceView.collect_all_osint_sources()


class ImportWordLists(MethodView):
    @admin_required()
    def get(self):
        return WordListView.import_view()

    @admin_required()
    def post(self):
        return WordListView.import_post_view()


class ACLItemAPI(MethodView):
    @admin_required()
    def get(self):
        item_type = request.args.get("item_type", "")
        return ACLView.get_acl_item_ids_view(item_type)


class OSINTSourceParameterAPI(MethodView):
    @admin_required()
    def get(self, osint_source_id: str):
        collector_type = request.args.get("type", "")
        bulk = request.args.get("bulk", "").lower() in {"true", "1", "yes", "on"}
        return SourceView.get_osint_source_parameters_view(osint_source_id, collector_type, bulk=bulk)


class PublisherParameterAPI(MethodView):
    @admin_required()
    def get(self, publisher_id: str):
        publisher_type = request.args.get("type", "")
        return PublisherView.get_publisher_parameters_view(publisher_id, publisher_type)


class ProductTypeParameterAPI(MethodView):
    @admin_required()
    def get(self, product_type_id: str) -> str:
        presenter_type = request.args.get("type", "")
        return ProductTypeView.get_product_type_parameters_view(product_type_id, presenter_type)


class ReportItemTypeGroupsAPI(MethodView):
    @admin_required()
    def post(self):
        group_index = request.form.get("group_index", type=int) or 0
        return ReportItemTypeView.get_report_item_type_groups_view(group_index)


class ReportItemTypeGroupItemAPI(MethodView):
    @admin_required()
    def post(self):
        group_index = request.form.get("attribute_group_index", type=int) or 0
        attribute_index = request.form.get("attribute_index", type=int) or 0
        return ReportItemTypeView.get_report_item_type_group_items_view(group_index, attribute_index)


class TaranisConnectorView(MethodView):
    endpoint = "/taranis-connector"

    @admin_required()
    def get(self):
        message = session.pop("connector_message", None)
        handle = session.get("connector_receipt")
        if not handle:
            return self.render(message=message)
        state = CoreApi().api_get(f"{self.endpoint}/settings")
        retry = "Credential temporarily unavailable. Reload within 60 seconds of issuance to try again."
        if not state or cache.client is None:
            return self.render(error=retry, state=state or {"mode": "off"})
        try:
            token = cache.client.getdel(self.receipt_key(handle))
        except RedisError:
            logger.exception("Could not retrieve the one-time subscriber credential")
            return self.render(error=retry, state=state)
        session.pop("connector_receipt")
        if not token:
            return self.render(error="Credential unavailable. Revoke the issued credential before trying again.", state=state)
        return self.render(token=token, state=state)

    @staticmethod
    def receipt_key(handle):
        return f"taranis:connector-receipt:{current_user.id}:{handle}"

    def render(self, error=None, message=None, token=None, submitted=None, state=None):
        if state is None:
            state = CoreApi().api_get(f"{self.endpoint}/settings")
        return render_template(
            "connector/taranis.html",
            state=state or {"mode": "off"},
            values=(state or {"mode": "off"}) | (submitted or {}),
            fragment=is_htmx_request(),
            integration_warning=INTEGRATION_WARNING,
            error=error or ("Unable to load settings." if state is None else None),
            message=message,
            token=token,
        )

    @admin_required()
    def post(self):
        api = CoreApi()
        form = request.form
        submitted = None
        match form.get("action"):
            case "save":
                submitted = {"mode": form.get("mode"), "generation": form.get("generation") or None}
                if submitted["mode"] == "provider":
                    submitted["source_group_id"] = form.get("source_group_id") or None
                elif submitted["mode"] == "subscriber":
                    submitted.update(
                        provider_url=form.get("provider_url", ""),
                        provider_ip=form.get("provider_ip") or None,
                        lookback_days=form.get("lookback_days") or None,
                        interval_minutes=form.get("interval_minutes", "5"),
                    )
                try:
                    settings = ConnectorSettings.model_validate(submitted)
                except ValidationError:
                    return self.render(error=SETTINGS_ERROR, submitted=submitted), 400
                payload = settings.model_dump(mode="json", exclude_unset=True)
                if settings.mode == "subscriber" and form.get("token"):
                    payload["token"] = form["token"]
                response = api.api_put(f"{self.endpoint}/settings", payload)
            case "issue":
                if not is_htmx_request() and not cache.enabled:
                    return self.render(error="Enable JavaScript or restore the frontend cache to issue a credential."), 503
                response = api.api_post(f"{self.endpoint}/subscribers", {"name": form.get("name")})
            case "revoke":
                from uuid import UUID

                try:
                    key_id = UUID(form.get("id", ""))
                except ValueError:
                    return self.render(error="Invalid subscriber ID."), 400
                response = api.api_delete(f"{self.endpoint}/subscribers/{key_id}")
            case "sync":
                response = api.api_post(f"{self.endpoint}/sync")
            case _:
                return self.render(error="Invalid connector action."), 400
        payload = response.json() if response.headers.get("Content-Type", "").startswith("application/json") else {}
        if not response.ok:
            return self.render(
                error=payload.get("error", "Connector request failed."), submitted=submitted if response.status_code == 400 else None
            ), response.status_code
        if not is_htmx_request():
            if token := payload.get("token"):
                # Only a random handle enters the signed browser session. GETDEL consumes the result once.
                handle = token_urlsafe(32)
                assert cache.client is not None
                try:
                    cache.client.set(self.receipt_key(handle), token, ex=60)
                    session["connector_receipt"] = handle
                except RedisError:
                    logger.exception("Could not save the one-time subscriber credential")
                    session["connector_message"] = "Could not display the credential. Revoke it before trying again."
            else:
                session["connector_message"] = payload.get("message", "Saved.")
            return redirect(url_for("admin.taranis_connector"), code=303)
        if form.get("action") == "save":
            return self.render(message="Saved.", state=payload)
        return self.render(message=payload.get("message", "Saved."), token=payload.get("token"))


class ConnectorParameterAPI(MethodView):
    @admin_required()
    def get(self, connector_id: str):
        connector_type = request.args.get("type", "")
        return ConnectorView.get_connector_parameters_view(connector_id, connector_type)


def init(app: Flask):
    admin_bp = Blueprint("admin", __name__, url_prefix=f"{app.config['APPLICATION_ROOT']}/admin")

    admin_bp.add_url_rule("/", view_func=AdminDashboardView.as_view("dashboard"))
    admin_bp.add_url_rule("/notifications", view_func=AdminNotificationView.as_view("notifications"))

    admin_bp.add_url_rule("/attributes", view_func=AttributeView.as_view("attributes"))
    admin_bp.add_url_rule("/attributes/<string:attribute_id>", view_func=AttributeView.as_view("edit_attribute"))

    admin_bp.add_url_rule("/users", view_func=UserView.as_view("users"))
    admin_bp.add_url_rule("/users/<string:user_id>", view_func=UserView.as_view("edit_user"))
    admin_bp.add_url_rule("/export/users", view_func=UserView.export_view, methods=["GET"], endpoint="export_users")
    admin_bp.add_url_rule("/import/users", view_func=ImportUsers.as_view("import_users"))

    admin_bp.add_url_rule("/scheduler", view_func=SchedulerView.as_view("scheduler"))
    admin_bp.add_url_rule("/scheduler/job/<string:job_id>", view_func=SchedulerView.as_view("edit_job"))
    admin_bp.add_url_rule("/scheduler/jobs", view_func=SchedulerView.as_view("scheduler_jobs_table"), defaults={"initial_tab": "scheduled"})
    admin_bp.add_url_rule("/scheduler/queues", view_func=ScheduleQueuesAPI.as_view("scheduler_queue_cards"))
    admin_bp.add_url_rule("/scheduler/active", view_func=SchedulerView.as_view("scheduler_active_jobs"), defaults={"initial_tab": "active"})
    admin_bp.add_url_rule("/scheduler/failed", view_func=SchedulerView.as_view("scheduler_failed_jobs"), defaults={"initial_tab": "failed"})
    admin_bp.add_url_rule(
        "/scheduler/completed", view_func=SchedulerView.as_view("scheduler_completed_runs"), defaults={"initial_tab": "completed"}
    )
    admin_bp.add_url_rule("/scheduler/history", view_func=SchedulerView.as_view("scheduler_history"), defaults={"initial_tab": "history"})

    admin_bp.add_url_rule("/organizations", view_func=OrganizationView.as_view("organizations"))
    admin_bp.add_url_rule("/organizations/<string:organization_id>", view_func=OrganizationView.as_view("edit_organization"))

    admin_bp.add_url_rule("/roles", view_func=RoleView.as_view("roles"))
    admin_bp.add_url_rule("/roles/<string:role_id>", view_func=RoleView.as_view("edit_role"))

    admin_bp.add_url_rule("/acls", view_func=ACLView.as_view("acls"))
    admin_bp.add_url_rule("/acls/<string:acl_id>", view_func=ACLView.as_view("edit_acl"))
    admin_bp.add_url_rule("/acl/item_ids", view_func=ACLItemAPI.as_view("acl_item_ids"))

    admin_bp.add_url_rule("/connectors/taranis", view_func=TaranisConnectorView.as_view("taranis_connector"))
    admin_bp.add_url_rule("/connectors", view_func=ConnectorView.as_view("connectors"))
    admin_bp.add_url_rule("/connectors/<string:connector_id>", view_func=ConnectorView.as_view("edit_connector"))
    admin_bp.add_url_rule("/connector_parameters/<string:connector_id>", view_func=ConnectorParameterAPI.as_view("connector_parameters"))

    admin_bp.add_url_rule("/source_groups", view_func=SourceGroupView.as_view("osint_source_groups"))
    admin_bp.add_url_rule("/source_groups/<string:osint_source_group_id>", view_func=SourceGroupView.as_view("edit_osint_source_group"))

    admin_bp.add_url_rule("/sources", view_func=SourceView.as_view("osint_sources"))
    admin_bp.add_url_rule(
        "/sources/collectors/<any(stop,resume,'confirm-interruption'):action>", view_func=SourceView.change_collector_state, methods=["POST"]
    )
    admin_bp.add_url_rule("/sources/bulk", view_func=BulkCreateOSINTSources.as_view("bulk_create_osint_sources"))
    admin_bp.add_url_rule("/sources/<string:osint_source_id>", view_func=SourceView.as_view("edit_osint_source"))
    admin_bp.add_url_rule("/source_parameters/<string:osint_source_id>", view_func=OSINTSourceParameterAPI.as_view("osint_source_parameters"))
    admin_bp.add_url_rule(
        "/toggle_source_state/<string:osint_source_id>/<string:new_state>", view_func=SourceView.toggle_osint_source_state, methods=["POST"]
    )
    admin_bp.add_url_rule("/export/osint_sources", view_func=ExportOSINTSources.as_view("export_osint_sources"))
    admin_bp.add_url_rule("/import/osint_sources", view_func=ImportOSINTSources.as_view("import_osint_sources"))
    admin_bp.add_url_rule(
        "/sources/curated",
        view_func=CuratedOSINTSourceLists.as_view("curated_osint_source_lists"),
        methods=["GET", "POST"],
    )
    admin_bp.add_url_rule(
        "/source_preview/<string:osint_source_id>",
        view_func=SourceView.get_osint_source_preview_view,
        methods=["GET"],
        endpoint="osint_source_preview",
    )
    admin_bp.add_url_rule(
        "/source_preview/<string:osint_source_id>",
        view_func=SourceView.retrigger_osint_source_preview_view,
        methods=["POST"],
        endpoint="osint_source_preview_retrigger",
    )
    admin_bp.add_url_rule("/source_collect", view_func=OSINTSourceCollect.as_view("collect_osint_source_all"))
    admin_bp.add_url_rule("/source_collect/<string:osint_source_id>", view_func=OSINTSourceCollect.as_view("collect_osint_source"))

    admin_bp.add_url_rule("/bots", view_func=BotView.as_view("bots"))
    admin_bp.add_url_rule("/bots/<string:bot_id>", view_func=BotView.as_view("edit_bot"))
    admin_bp.add_url_rule(
        "/bot_parameters/<string:bot_id>", view_func=BotView.get_bot_parameters_view, methods=["GET"], endpoint="bot_parameters"
    )
    admin_bp.add_url_rule(
        "/bot_index_availability", view_func=BotView.get_bot_index_availability, methods=["GET"], endpoint="bot_index_availability"
    )
    admin_bp.add_url_rule("/bot_dag_preview", view_func=BotView.preview_bot_dag, methods=["POST"], endpoint="bot_dag_preview")
    admin_bp.add_url_rule("/toggle_bot_state/<string:bot_id>/<string:new_state>", view_func=BotView.toggle_bot_state, methods=["POST"])
    admin_bp.add_url_rule("/bot_execute/<string:bot_id>", view_func=BotView.execute_bot, methods=["POST"])

    admin_bp.add_url_rule("/report_types", view_func=ReportItemTypeView.as_view("report_item_types"))
    admin_bp.add_url_rule("/report_types/<string:report_item_type_id>", view_func=ReportItemTypeView.as_view("edit_report_item_type"))
    admin_bp.add_url_rule("/add_report_type_group", view_func=ReportItemTypeGroupsAPI.as_view("add_report_item_types_group"))
    admin_bp.add_url_rule("/add_report_type_group_item", view_func=ReportItemTypeGroupItemAPI.as_view("add_report_item_types_group_item"))

    admin_bp.add_url_rule("/product_types", view_func=ProductTypeView.as_view("product_types"))
    admin_bp.add_url_rule("/product_types/<string:product_type_id>", view_func=ProductTypeView.as_view("edit_product_type"))
    admin_bp.add_url_rule(
        "/product_type_parameters/<string:product_type_id>", view_func=ProductTypeParameterAPI.as_view("product_type_parameters")
    )

    admin_bp.add_url_rule("/templates", view_func=TemplateView.as_view("template_data"))
    admin_bp.add_url_rule("/templates/<string:template>", view_func=TemplateView.as_view("edit_template"))

    admin_bp.add_url_rule("/publisher", view_func=PublisherView.as_view("publisher_presets"))
    admin_bp.add_url_rule("/publisher/<string:publisher_preset_id>", view_func=PublisherView.as_view("edit_publisher_preset"))
    admin_bp.add_url_rule("/publisher_parameters/<string:publisher_id>", view_func=PublisherParameterAPI.as_view("publisher_parameters"))

    admin_bp.add_url_rule("/word_lists", view_func=WordListView.as_view("word_lists"))
    admin_bp.add_url_rule("/word_lists/<string:word_list_id>", view_func=WordListView.as_view("edit_word_list"))
    admin_bp.add_url_rule("/export/word_lists", view_func=WordListView.export_view, methods=["GET"], endpoint="export_word_lists")
    admin_bp.add_url_rule("/import/word_lists", view_func=ImportWordLists.as_view("import_word_lists"))
    admin_bp.add_url_rule("/update-word_lists", view_func=WordListView.update_word_lists, methods=["POST"], endpoint="update_all_word_lists")
    admin_bp.add_url_rule(
        "/load_default_word_lists", view_func=WordListView.load_default_word_lists, methods=["POST"], endpoint="load_default_word_lists"
    )

    app.register_blueprint(admin_bp)
