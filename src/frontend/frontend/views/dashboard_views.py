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
            internal_story_ids = {conflict.existing_story_id for conflict in conflicts}

            story_summaries = cls._load_internal_story_summaries(persistence_layer, internal_story_ids)
            grouped_conflicts = cls._group_conflicts_by_incoming_story(conflicts)
            template = "conflicts/_news_item_conflicts_list.html" if is_htmx_request() else "conflicts/news_item_conflicts.html"
            return render_template(
                template,
                grouped_conflicts=grouped_conflicts,
                story_summaries=story_summaries,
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
    def _group_conflicts_by_incoming_story(conflicts: list[NewsItemConflict]) -> dict[str, dict]:
        groups: dict[str, dict] = {}
        for conflict in conflicts:
            group = groups.setdefault(
                conflict.incoming_story_id,
                {
                    "incoming_story": conflict.incoming_story,
                    "version": conflict.version,
                    "internal_story_ids": set(),
                    "matched": set(),
                },
            )
            group["internal_story_ids"].add(conflict.existing_story_id)
            group["matched"].add(conflict.news_item_id)
        for group in groups.values():
            group["unique_count"] = sum(1 for item in group["incoming_story"]["news_items"] if item.get("id") not in group["matched"])
        return groups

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
    def _conflict_error(cls, status: int):
        message = "Conflict changed. Reload and review it again." if status == 409 else "Unable to resolve conflict."
        return cls.render_response_notification({"error": message}), status

    @classmethod
    @auth_required("ASSESS_UPDATE")
    def resolve_story_conflict(cls, story_id: str):
        try:
            resolution = json.loads(request.form.get("resolved_story", ""))
        except json.JSONDecodeError:
            return cls.render_response_notification({"error": "Invalid JSON in story resolution."}), 400
        response = CoreApi().resolve_story_conflict(story_id, resolution, request.form.get("version", ""))
        if not response.ok:
            return cls._conflict_error(response.status_code)
        return cls.story_conflict_view()

    @classmethod
    @auth_required("ASSESS_UPDATE")
    def resolve_news_item_conflict(cls):
        api = CoreApi()
        submit = api.api_put if request.method == "PUT" else api.api_post
        response = submit("/connectors/conflicts/news-items", json_data=request.form.to_dict())
        if not response.ok:
            return cls._conflict_error(response.status_code)
        return cls.news_item_conflict_view()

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
