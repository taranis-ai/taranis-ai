import json
from typing import Any

import pandas as pd
import plotly.express as px
from flask import abort, make_response, render_template, request, url_for
from flask.typing import ResponseReturnValue
from flask_jwt_extended import current_user
from models.dashboard import Cluster, Dashboard, NewsItemConflict, PizzintStatus, StoryConflict, TrendingCluster
from models.user import ProfileSettingsDashboard
from werkzeug.exceptions import HTTPException

from frontend.auth import auth_required, update_current_user_cache
from frontend.core_api import CoreApi
from frontend.data_persistence import DataPersistenceLayer
from frontend.log import logger
from frontend.utils.form_data_parser import parse_formdata
from frontend.utils.router_helpers import is_htmx_request, parse_paging_data
from frontend.views.analyst_review_views import AnalystReviewView
from frontend.views.base_view import BaseView
from frontend.views.story_views import StoryView


class DashboardView(BaseView):
    model = Dashboard
    icon = "home"
    htmx_list_template = "dashboard/index.html"
    htmx_update_template = "dashboard/index.html"
    default_template = "dashboard/index.html"
    base_route = "base.dashboard"
    _is_admin = False
    _read_only = True

    @classmethod
    def static_view(cls):
        try:
            if dashboard_items := DataPersistenceLayer().get_objects(cls.model):
                dashboard = dashboard_items[0]
            else:
                return render_template("errors/404.html", error="No Dashboard items found"), 404
        except HTTPException:
            raise
        except Exception as exc:
            logger.error(f"Error retrieving {cls.model_name()} items: {exc}")
            return render_template("errors/404.html", error="No Dashboard items found"), 404

        try:
            trending_clusters = DataPersistenceLayer().get_objects(TrendingCluster)
            dashboard_config = current_user.profile.dashboard
        except HTTPException:
            raise
        except Exception:
            trending_clusters = []
            dashboard_config = ProfileSettingsDashboard()

        saved_filters = StoryView.get_saved_filter_links()

        return (
            render_template(
                "dashboard/index.html",
                data=dashboard,
                clusters=trending_clusters,
                dashboard_config=dashboard_config,
                saved_filters=saved_filters,
                can_start_analyst_review=AnalystReviewView.has_permissions(),
            ),
            200,
        )

    @classmethod
    @auth_required()
    def get_cluster(cls, cluster_name: str):
        try:
            paging = parse_paging_data(request.args.to_dict(flat=False))
            logger.debug(f"Fetching Cluster {cluster_name} with: {paging=}")

            cluster_endpoint = f"{Cluster._core_endpoint}/{cluster_name}"
            cluster = DataPersistenceLayer().get_objects_by_endpoint(Cluster, cluster_endpoint, paging)

        except ValueError:
            logger.exception(f"No cluster found for type: {cluster_name}")
            cluster = None
        except HTTPException:
            raise
        except Exception:
            logger.exception(f"Error fetching cluster for type: {cluster_name}")
            cluster = None

        if not cluster:
            return render_template("errors/404.html", error="No cluster found"), 404

        if cluster_name in {"Country", "Location"}:
            country_data = [item.model_dump() for item in cluster]
            country_chart = cls.render_country_chart(country_data)
        else:
            country_chart = None

        columns = [
            {"title": "Name", "field": "name", "sortable": True, "renderer": None},
            {"title": "Size", "field": "size", "sortable": True, "renderer": None},
        ]

        return render_template(
            "dashboard/cluster.html",
            data=cluster,
            columns=columns,
            cluster_name=cluster_name,
            country_chart=country_chart,
            dashboard_config=current_user.profile.dashboard,
            base_route=url_for("base.cluster", cluster_name=cluster_name),
        ), 200

    @classmethod
    @auth_required()
    def edit_dashboard(cls):
        try:
            trending_clusters = CoreApi().api_get("/dashboard/cluster-names")
            if trending_clusters:
                trending_clusters = trending_clusters.get("items", [])
        except HTTPException:
            raise
        except Exception:
            trending_clusters = []

        return render_template("dashboard/edit.html", dashboard=current_user.profile.dashboard, clusters=trending_clusters)

    @classmethod
    @auth_required()
    def pizzint_card(cls):
        try:
            status = DataPersistenceLayer().get_object(PizzintStatus) or PizzintStatus()
        except HTTPException:
            raise
        except Exception:
            logger.exception("Failed to load PizzINT dashboard status")
            status = PizzintStatus()
        return render_template("dashboard/pizzint_card.html", pizzint=status)

    @classmethod
    @auth_required()
    def conflict_menu(cls):
        return render_template("conflicts/conflict_menu.html")

    @classmethod
    @auth_required()
    def story_conflict_view(cls):
        result = CoreApi().get_story_conflicts()
        conflict_list = []
        if result is not None:
            conflict_list = [cls._build_story_conflict_payload(conflict) for conflict in result.get("conflicts", [])]
        template = "conflicts/_story_conflicts_list.html" if is_htmx_request() else "conflicts/story_conflicts.html"
        return render_template(template, story_conflicts=conflict_list)

    @classmethod
    @auth_required()
    def news_item_conflict_view(cls):
        try:
            persistence_layer = DataPersistenceLayer()
            conflict_cache_object = persistence_layer.get_objects(NewsItemConflict, use_cache=False)
            conflicts = conflict_cache_object.items
            internal_story_ids = {story_id for conflict in conflicts for story_id in conflict.local_story_ids}

            story_summaries = cls._load_internal_story_summaries(persistence_layer, internal_story_ids)
            handoff_story_id = request.args.get("story_id")
            notification = None
            if handoff_story_id and all(conflict.incoming_story_id != handoff_story_id for conflict in conflicts):
                notification = {
                    "message": (
                        "This review is unavailable or has already been resolved. "
                        "If it is still pending, ask an analyst with access to the matched Story to review it."
                    ),
                    "persistent": True,
                }
            partial = is_htmx_request()
            template = "conflicts/_news_item_conflicts_list.html" if partial else "conflicts/news_item_conflicts.html"
            return render_template(
                template,
                conflicts=conflicts,
                story_summaries=story_summaries,
                handoff_story_id=handoff_story_id,
                notification=notification,
                partial=partial,
            )
        except HTTPException:
            raise
        except Exception as error:
            logger.exception(f"Failed to render News Item Conflict View: {error}")
            return render_template("errors/404.html", error="No news item conflicts found"), 404

    @staticmethod
    def _load_internal_story_summaries(persistence_layer: DataPersistenceLayer, story_ids: set[str]) -> dict[str, dict]:
        internal_story_summaries: dict[str, dict] = {}
        for story_id in story_ids:
            summary_endpoint = f"/connectors/story-summary/{story_id}"
            if summary_response := persistence_layer.api.api_get(summary_endpoint):
                internal_story_summaries[story_id] = summary_response
        return internal_story_summaries

    @staticmethod
    def _load_incoming_story_snapshot(incoming_story_id: str | None) -> dict | None:
        if not incoming_story_id:
            return None

        try:
            persistence_layer = DataPersistenceLayer()
            conflict_cache_object = persistence_layer.get_objects(NewsItemConflict, use_cache=False)
            for conflict in conflict_cache_object.items:
                if conflict.incoming_story_id == incoming_story_id:
                    return conflict.incoming_story
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception(f"Failed loading incoming story snapshot for {incoming_story_id}: {exc}")
        return None

    @staticmethod
    def _deserialize_story_blob(data: str | dict | None) -> dict:
        """
        Convert stored JSON strings into dictionaries for template/HTMX usage.
        """
        if isinstance(data, dict):
            return data
        if not data:
            return {}
        if isinstance(data, str):
            try:
                return json.loads(data)
            except json.JSONDecodeError:
                logger.error("Unable to decode story blob for conflict payload")
        return {}

    @classmethod
    def _build_story_conflict_payload(cls, conflict: dict) -> dict:
        conflict_model = StoryConflict(**conflict)
        conflict_data = conflict_model.model_dump()
        conflict_data["existing_story"] = cls._deserialize_story_blob(conflict_model.existing_story)
        conflict_data["incoming_story"] = cls._deserialize_story_blob(conflict_model.incoming_story)
        return conflict_data

    @classmethod
    def _extract_request_payload(cls) -> dict[str, object]:
        payload = request.get_json(silent=True)
        if isinstance(payload, dict):
            return payload
        return parse_formdata(request.form)

    @staticmethod
    def _safe_json_load(value: str | None) -> object | None:
        if not value:
            return None
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            logger.error("Invalid JSON payload fragment for news conflict request")
        return None

    @staticmethod
    def _normalize_incoming_story(raw_value: object) -> dict | None:
        if isinstance(raw_value, str):
            raw_value = raw_value.strip()
            if not raw_value:
                return None
            try:
                raw_value = json.loads(raw_value)
            except json.JSONDecodeError:
                logger.error("incoming_story payload is not valid JSON")
                return None

        return raw_value if isinstance(raw_value, dict) else None

    @staticmethod
    def _conflict_error(message, status):
        notification = {"message": message, "error": True}
        return make_response(render_template("notification/index.html", notification=notification, oob=False), status)

    @classmethod
    @auth_required("ASSESS_UPDATE")
    def resolve_story_conflict(cls, story_id: str):
        resolved = request.form.get("resolved_story")

        if not resolved:
            return cls._conflict_error("Missing resolved_story", 400)

        try:
            resolved_json = json.loads(resolved)
        except Exception:
            return cls._conflict_error("Invalid JSON in resolved_story", 400)

        api = CoreApi()
        resp = api.resolve_story_conflict(story_id, resolved_json, request.form.get("version", ""))

        if not resp.ok:
            body = cls._response_payload(resp) or {}
            errors = body.get("details", {}).get("errors", [])
            error = errors[0].get("error") if errors else body.get("error")
            if resp.status_code == 409 and isinstance(error, dict) and error.get("conflicts_number"):
                return cls.redirect_htmx(url_for("base.news_item_conflicts", story_id=story_id, _anchor=f"conflict-{story_id}"))
            message = error if isinstance(error, str) else None
            return cls._conflict_error(message or "Story conflict resolution failed", resp.status_code)

        return cls.story_conflict_view()

    @classmethod
    @auth_required("ASSESS_UPDATE")
    def resolve_news_item_conflict_post(cls):
        """
        Keep local story but ingest unique items.
        Accepts JSON or standard form submissions.
        """
        try:
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                payload = parse_formdata(request.form)
            if not isinstance(payload, dict):
                return cls._conflict_error("Invalid payload", 400)

            incoming_story_id = payload.get("incoming_story_id")
            if not incoming_story_id:
                return cls._conflict_error("Missing incoming_story_id", 400)

            raw_news_items = payload.get("news_items")
            if isinstance(raw_news_items, str):
                raw_news_items = cls._safe_json_load(raw_news_items)
            if not isinstance(raw_news_items, list):
                return cls._conflict_error("Missing news_items", 400)

            api_payload = {
                "incoming_story_id": incoming_story_id,
                "news_items": raw_news_items,
                "version": payload.get("version"),
            }

            response = CoreApi().api_post("/connectors/conflicts/news-items/resolve", json_data=api_payload)

            if not response.ok:
                logger.error(f"Core API error: {response.status_code} {response.text}")
                return make_response(cls.get_notification_from_response(response, oob=False), response.status_code)

            return cls.news_item_conflict_view()

        except HTTPException:
            raise
        except Exception as exc:
            logger.exception(f"Failed POST add-unique-items: {exc}")
            return cls._conflict_error("Internal error adding unique news items", 500)

    @classmethod
    @auth_required("ASSESS_UPDATE")
    def resolve_news_item_conflict_put(cls):
        try:
            payload = cls._extract_request_payload()

            incoming_story = cls._normalize_incoming_story(payload.get("incoming_story"))
            if not incoming_story:
                incoming_story = cls._load_incoming_story_snapshot(str(payload.get("incoming_story_id")))
            if not incoming_story:
                logger.error("Unable to resolve conflict without incoming story data")
                return cls._conflict_error("Unable to load incoming story data", 400)

            payload["incoming_story"] = incoming_story

            api = CoreApi()
            response = api.api_put("/connectors/conflicts/news-items/resolve", json_data=payload)

            if not response.ok:
                return make_response(cls.get_notification_from_response(response, oob=False), response.status_code)

            return cls.news_item_conflict_view()

        except HTTPException:
            raise
        except Exception as exc:
            logger.exception(f"Failed PUT news-item conflict resolve: {exc}")
            return cls._conflict_error("Internal error resolving conflict", 500)

    @classmethod
    def render_country_chart(cls, country_data: list[dict]) -> str:
        df = pd.DataFrame(country_data)

        fig = px.scatter_geo(df, locations="name", locationmode="country names", size="size", hover_name="name", projection="natural earth")
        fig.update_traces(marker={"sizemode": "area", "sizemin": 4})
        fig.update_layout(margin={"l": 0, "r": 0, "t": 0, "b": 0})

        # Return only the div/JS part so it can be used in Jinja directly
        return fig.to_html(full_html=False, include_plotlyjs="cdn")

    def get(self, **kwargs: Any) -> ResponseReturnValue:
        return self.static_view()

    def post(self, *args, **kwargs) -> ResponseReturnValue:
        form_data = parse_formdata(request.form)
        form_data = {"dashboard": form_data.get("dashboard", {})}
        core_response = CoreApi().update_user_profile(form_data)
        update_current_user_cache()

        if not core_response:
            html = render_template(
                "notification/index.html",
                notification={"message": "Failed to update dashboard settings", "error": True},
            )
            return make_response(html, 400)

        notification_html = self.get_notification_from_response(core_response)

        if core_response.ok:
            self.add_flash_notification(core_response)
            response = make_response("", 204)
            response.headers["HX-Redirect"] = url_for("base.dashboard")
            return response

        return make_response(notification_html, core_response.status_code or 400)

    def put(self, **kwargs):
        return abort(405)

    def delete(self, **kwargs):
        return abort(405)
