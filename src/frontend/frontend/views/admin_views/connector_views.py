from secrets import token_urlsafe
from typing import Any, ClassVar
from uuid import UUID

from flask import flash, redirect, render_template, request, session
from flask_jwt_extended import current_user
from models.admin import Connector
from models.taranis_connector import INTEGRATION_WARNING
from models.types import CONNECTOR_TYPES
from models.worker_parameters import get_worker_definition
from redis.exceptions import RedisError
from requests import RequestException

from frontend.cache import cache
from frontend.config import Config
from frontend.core_api import CoreApi
from frontend.data_persistence import DataPersistenceLayer
from frontend.filters import render_icon, render_truncated, render_worker_status
from frontend.log import logger
from frontend.utils.router_helpers import is_htmx_request
from frontend.views.admin_views.admin_base_view import AdminBaseView


class ConnectorView(AdminBaseView):
    model = Connector
    icon = "link"
    _index = 115

    connector_types: ClassVar[dict[str, dict[str, str]]] = {
        member.value: {"id": member.value, "name": get_worker_definition(member).name} for member in CONNECTOR_TYPES
    }

    @classmethod
    def get_extra_context(cls, base_context: dict) -> dict[str, Any]:
        parameters = {}
        parameter_values = {}

        connector = base_context.get(cls.model_name())
        if connector and (connector_type := connector.type):
            parameter_values = connector.parameters
            if connector_type == CONNECTOR_TYPES.TARANIS_CONNECTOR:
                state = getattr(connector, "taranis_status", None) or CoreApi().api_get("/taranis-connector/settings")
                base_context.update(state=state, integration_warning=INTEGRATION_WARNING)
                if request.method == "GET":
                    base_context.update(cls.credential_receipt(state))
            else:
                parameters = cls.get_worker_parameters(worker_type=connector_type)

        base_context["parameters"] = parameters
        base_context["parameter_values"] = parameter_values
        base_context["worker_parameters_selected"] = bool(connector and connector.type)
        base_context["connector_types"] = [
            option
            for key, option in cls.connector_types.items()
            if key != CONNECTOR_TYPES.TARANIS_CONNECTOR or "ADMIN_OPERATIONS" in current_user.permissions
        ]
        base_context["secret_reveal_url"] = (
            f"{Config.TARANIS_BASE_PATH.rstrip('/')}/api/config/parameter-secrets/connectors/{connector.id}"
            if connector and connector.id
            else ""
        )
        return base_context

    @classmethod
    def handle_submit_success(cls, object_id: str, core_response: dict):
        if warning := core_response.get("schedule_warning"):
            flash(warning, "warning")
            return cls.redirect_htmx(cls.get_edit_route(connector_id=core_response["id"]))
        return super().handle_submit_success(object_id, core_response)

    @classmethod
    def get_columns(cls) -> list[dict[str, Any]]:
        return [
            {"title": "Icon", "field": "icon", "sortable": False, "renderer": render_icon},
            {"title": "State", "field": "state", "sortable": False, "renderer": render_worker_status},
            {
                "title": "Name",
                "field": "name",
                "sortable": True,
                "renderer": render_truncated,
                "render_args": {"field": "name"},
            },
            {
                "title": "Type",
                "field": "type",
                "sortable": False,
                "renderer": lambda item: cls.connector_types[item.type]["name"] if item.type else "",
            },
        ]

    @classmethod
    def get_connector_parameters_view(cls, connector_id: str, connector_type: str):
        connector_type = connector_type.lower().strip()
        if not connector_id and not connector_type:
            logger.warning("No connector ID or type provided.")

        if connector_type == CONNECTOR_TYPES.TARANIS_CONNECTOR:
            state = CoreApi().api_get("/taranis-connector/settings")
            values = {}
            if state and state.get("initialized"):
                values = {"PROVIDER_URL": state["provider_url"], "LOOKBACK_DAYS": state["lookback_days"]}
            return render_template("connector/taranis.html", state=state, integration_warning=INTEGRATION_WARNING, parameter_values=values)
        parameters = cls.get_worker_parameters(worker_type=connector_type)
        return render_template("partials/worker_parameters.html", parameters=parameters, worker_parameters_selected=True)

    @classmethod
    def get_object_by_id(cls, object_id: str) -> Connector | None:
        return DataPersistenceLayer().get_object(Connector, object_id, use_cache=False)

    @staticmethod
    def receipt_key(handle):
        return f"taranis:connector-receipt:{current_user.id}:{handle}"

    @classmethod
    def credential_receipt(cls, state):
        handle = session.get("connector_receipt")
        if not handle:
            return {}
        retry = "Credential temporarily unavailable. Reload within 60 seconds of issuance to try again."
        if not state or cache.client is None:
            return {"error": retry}
        try:
            token = cache.client.getdel(cls.receipt_key(handle))
        except RedisError:
            logger.exception("Could not retrieve the one-time subscriber credential")
            return {"error": retry}
        session.pop("connector_receipt")
        return {"token": token} if token else {"error": "Credential unavailable. Revoke the issued credential before trying again."}

    def post(self, *args, **kwargs):
        action = request.form.get("action")
        if not action:
            return super().post(*args, **kwargs)
        connector_id = kwargs.get("connector_id")
        if not connector_id or not (item := self.get_object_by_id(connector_id)) or item.type != CONNECTOR_TYPES.TARANIS_CONNECTOR:
            return "Connector not found", 404
        api = CoreApi()
        try:
            match action:
                case "issue":
                    if not is_htmx_request() and not cache.enabled:
                        return "Enable JavaScript or restore the frontend cache to issue a credential.", 503
                    response = api.api_post("/taranis-connector/subscribers", {"name": request.form.get("name")})
                case "revoke":
                    try:
                        key_id = UUID(request.form.get("id", ""))
                    except ValueError:
                        return "Invalid subscriber ID.", 400
                    response = api.api_delete(f"/taranis-connector/subscribers/{key_id}")
                case "sync":
                    response = api.api_post(f"/config/connectors/{connector_id}/pull")
                case _:
                    return "Invalid connector action.", 400
            payload = response.json() if response.headers.get("Content-Type", "").startswith("application/json") else {}
        except RequestException:
            logger.exception(f"Could not confirm Taranis connector action {action}")
            error = "Could not confirm the action. Reload to check the connector status before retrying."
            if action == "issue":
                error = "Could not confirm issuance. Reload and revoke any newly issued credential before retrying."
            if is_htmx_request():
                return render_template("connector/taranis_actions.html", connector_id=connector_id, state=None, error=error), 502
            self.add_flash_notification({"error": error})
            return redirect(self.get_edit_route(connector_id=connector_id), code=303)
        if is_htmx_request():
            return render_template(
                "connector/taranis_actions.html",
                connector_id=connector_id,
                state=api.api_get("/taranis-connector/settings"),
                message=payload.get("message"),
                error=None if response.ok else payload.get("error", "Connector request failed."),
                token=payload.get("token"),
            ), response.status_code
        if token := payload.get("token"):
            handle = token_urlsafe(32)
            assert cache.client is not None
            try:
                cache.client.set(self.receipt_key(handle), token, ex=60)
                session["connector_receipt"] = handle
            except RedisError:
                logger.exception("Could not save the one-time subscriber credential")
                self.add_flash_notification({"error": "Could not display the credential. Revoke it before trying again."})
        else:
            self.add_flash_notification(response)
        return redirect(self.get_edit_route(connector_id=connector_id), code=303)
