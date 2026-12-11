import base64
import json
import secrets
from datetime import datetime
from io import BytesIO
from typing import Any, cast
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from flask import render_template, url_for
from lxml import html
from lxml.html import fromstring
from models.admin import OSINTSource, ReportItemType
from models.task import Task, TaskResult
from models.types import COLLECTOR_TYPES
from models.user import AssessSavedFilter
from requests import ConnectTimeout
from werkzeug.datastructures import MultiDict

from frontend.cache import add_user_to_cache, cache
from frontend.cache_models import CacheObject
from frontend.config import Config
from frontend.views.admin_views.dashboard_views import AdminDashboardView
from frontend.views.admin_views.publisher_views import ProductTypeView
from frontend.views.admin_views.report_type_views import ReportItemTypeView
from frontend.views.admin_views.source_views import SourceView
from frontend.views.admin_views.word_list_views import WordListView
from frontend.views.base_view import BaseView


_VALID_PNG_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg=="
_VALID_PNG_BYTES = base64.b64decode(_VALID_PNG_BASE64)


VIEW_ITEMS = BaseView._registry.items()
VIEW_IDS = list(BaseView._registry.keys())
CRUD_ITEMS = [(name, cls) for name, cls in VIEW_ITEMS if not getattr(cls, "_read_only", False)]
CRUD_IDS = [name for name, _ in CRUD_ITEMS]
ADMIN_VIEWS = [(name, cls) for name, cls in VIEW_ITEMS if getattr(cls, "_is_admin", False)]
ADMIN_IDS = [name for name, _ in ADMIN_VIEWS]


def assert_admin_navigation(document, view_name):
    tree = html.fromstring(document)
    links = tree.xpath('//aside[@id="sidebar"]//a[@data-tour-target]')
    assert {link.get("data-testid") for link in links} == {f"admin-menu-{name}" for name in ADMIN_IDS}
    assert len(links) == len(ADMIN_IDS)
    assert links[0].get("data-testid") == "admin-menu-Admin Dashboard"
    assert not links[0].xpath("ancestor::details")
    current = tree.xpath('//aside//a[@aria-current="page"]')
    assert len(current) == 1
    assert current[0].get("data-testid") == f"admin-menu-{view_name}"
    assert "menu-active" in current[0].get("class").split()
    groups = current[0].xpath("ancestor::details")
    assert tree.xpath("//aside//details[@open]") == tree.xpath("//aside//details")
    assert len(groups) == (0 if view_name in {"Admin Dashboard", "Settings"} else 1)


def test_native_delete_rejects_create_id(authenticated_client):
    response = authenticated_client.post(SourceView.get_edit_route(osint_source_id="0"), data={"_action": "delete"})
    assert response.status_code == 405


def test_conflict_form_uses_local_id_for_replacement_and_offers_only_new_items(
    app, authenticated_client, auth_user, responses_mock, htmx_header
):
    fresh = {"id": "fresh", "title": "New"}
    incoming = {"id": "target", "news_items": [{"id": "upstream", "title": "Duplicate"}, fresh, fresh]}
    conflict = {
        "incoming_story_id": "target",
        "version": "reviewed-version",
        "incoming_story": incoming,
        "local_story_ids": ["owner"],
        "unique_news_item_indices": [1],
        "matches": [{"existing_story_id": "owner", "news_item_id": "local", "incoming_news_item_id": "upstream"}],
    }
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/connectors/conflicts/news-items", json={"items": [conflict]})
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/connectors/story-summary/owner", json={"id": "owner", "news_item_data": [{"id": "local"}]})

    response = authenticated_client.get("/conflicts/news-items", headers=htmx_header)

    assert response.status_code == 200
    form = html.fromstring(response.text)
    assert form.xpath("//form/@hx-post") == ["/conflicts/news-items/resolve"]
    assert form.xpath("//form/@hx-put") == ["/conflicts/news-items/resolve"]
    assert form.xpath('//input[@name="incoming_news_item_ids[]"]/@value') == ["local"]
    assert form.xpath("//form[@hx-put]//button[@disabled]")
    assert json.loads(form.xpath('//input[@name="news_items"]/@value')[0]) == []

    author = auth_user.model_copy(update={"permissions": [*auth_user.permissions, "ASSESS_CREATE"]})
    add_user_to_cache(author.model_dump(mode="json"))
    with app.app_context():
        form = html.fromstring(authenticated_client.get("/conflicts/news-items", headers=htmx_header).text)
    assert not form.xpath("//form[@hx-put]//button[@disabled]")
    assert json.loads(form.xpath('//input[@name="news_items"]/@value')[0]) == [fresh]


def test_discard_deleted_destination_submits_no_articles(app, authenticated_client, auth_user, responses_mock, htmx_header):
    author = auth_user.model_copy(update={"permissions": [*auth_user.permissions, "ASSESS_CREATE"]})
    add_user_to_cache(author.model_dump(mode="json"))
    conflict = {
        "incoming_story_id": "deleted",
        "incoming_story": {"id": "deleted", "news_items": [{"id": "fresh", "title": "New"}]},
        "version": "reviewed",
        "matches": [],
        "local_story_ids": [],
        "unique_news_item_indices": [0],
        "destination_deleted": True,
    }
    api_url = f"{Config.TARANIS_CORE_URL}/connectors/conflicts/news-items"
    responses_mock.get(api_url, json={"items": [conflict]})
    post = responses_mock.post(f"{api_url}/resolve", json={"added_ids": []})
    with app.app_context():
        page = html.fromstring(authenticated_client.get("/conflicts/news-items", headers=htmx_header).text)
        (form,) = page.xpath("//form[@hx-post]")
        (discard,) = form.xpath(".//button[not(@disabled)]")
        assert discard.text_content().strip() == "Discard Incoming Story"
        assert not page.xpath("//form[@hx-put]//button[@disabled]")
        response = authenticated_client.post(form.get("hx-post"), data=dict(form.fields), headers=htmx_header)
    assert response.status_code == 200
    assert _json_request_body(post.calls[0]) == {"incoming_story_id": "deleted", "news_items": [], "version": "reviewed"}


@pytest.mark.parametrize("visible_ids", [None, ["target"], ["other"], []], ids=["stale", "visible", "other-visible", "empty"])
def test_resolving_story_conflict_shows_stale_error_or_article_review(authenticated_client, responses_mock, htmx_header, visible_ids):
    error = {"error": "Reload before resolving it."} if visible_ids is None else {"details": {"errors": [{"error": {"conflicts_number": 1}}]}}
    put = responses_mock.put(f"{Config.TARANIS_CORE_URL}/connectors/conflicts/stories/target/resolve", status=409, json=error)
    response = authenticated_client.post(
        "/conflicts/stories/target/resolve", headers=htmx_header, data={"resolved_story": "{}", "version": "reviewed"}
    )
    assert _json_request_body(put.calls[0])["version"] == "reviewed"
    if visible_ids is None:
        assert response.status_code == 409
        assert 'id="notification-bar"' in response.text and error["error"] in response.text
        return

    assert response.status_code == 204
    assert response.headers["HX-Redirect"] == "/conflicts/news-items?story_id=target#conflict-target"
    pending = [
        {
            "incoming_story_id": story_id,
            "incoming_story": {"id": story_id, "news_items": []},
            "local_story_ids": [],
            "matches": [],
            "unique_news_item_indices": [],
            "version": "current",
        }
        for story_id in visible_ids
    ]
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/connectors/conflicts/news-items", json={"items": pending})
    for headers in ({}, htmx_header):
        page = html.fromstring(authenticated_client.get(response.headers["HX-Redirect"], headers=headers).text)
        wrapper = page.get_element_by_id("newsitem-conflicts-wrapper")
        assert wrapper.xpath(".//details/@id") == [f"conflict-{story_id}" for story_id in visible_ids]
        if "target" in visible_ids:
            assert wrapper.xpath('.//details[@id="conflict-target"][@open]')
            assert not page.xpath('//*[@id="notification-message"]')
        else:
            (bar,) = page.xpath('//*[@id="notification-bar"]')
            (notice,) = bar.xpath('.//*[@role="alert"][@data-level="info"]/@data-message')
            assert "unavailable or has already been resolved" in notice
            assert "If it is still pending, ask an analyst with access to the matched Story" in notice
            if headers:
                assert bar.get("hx-swap-oob") == "true"
            assert "No conflicts found." not in wrapper.text_content()


def _json_request_body(call: Any) -> dict[str, Any]:
    body = call.request.body
    if isinstance(body, bytes):
        body = body.decode("utf-8")
    return json.loads(body or "{}")


def test_dashboard_limits_recent_tags_and_shows_saved_filters(authenticated_client, auth_user, responses_mock, mock_core_get_endpoints):
    _ = mock_core_get_endpoints
    saved_user = auth_user.model_copy(deep=True)
    saved_user.profile.assess_saved_filters = [
        AssessSavedFilter(
            id="filter-1",
            name="Shift queue",
            filters={"search": "incident", "tags": ["alpha"], "sort": "date_desc"},
        ),
        AssessSavedFilter(
            id="filter-2",
            name="Relevant queue",
            filters={"relevant": "true"},
        ),
        AssessSavedFilter(
            id="filter-3",
            name="Default queue",
            filters={"range": "shift"},
            is_default=True,
        ),
        AssessSavedFilter(
            id="filter-4",
            name="Hidden queue",
            filters={"search": "hidden"},
        ),
    ]
    add_user_to_cache(saved_user.model_dump(mode="json"))

    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/dashboard/trending-clusters",
        json={
            "items": [
                {"name": "Location", "size": 10, "tags": [{"name": "USA", "size": 6}]},
                {
                    "name": "Organization",
                    "size": 8,
                    "tags": [{"name": "AIT", "size": 3}],
                },
                {
                    "name": "Product",
                    "size": 6,
                    "tags": [{"name": "Taranis", "size": 2}],
                },
                {"name": "Person", "size": 4, "tags": [{"name": "Arthur", "size": 1}]},
            ],
            "total_count": 4,
        },
    )

    response = authenticated_client.get("/")

    assert response.status_code == 200
    tree = html.fromstring(response.text)

    default_cards = tree.xpath('//*[@data-testid="recently-active-tags-default"]//*[@data-testid="trending-card"]')
    extra_cards = tree.xpath('//*[@data-testid="recently-active-tags-extra"]//*[@data-testid="trending-card"]')

    assert len(default_cards) == 3
    assert "Person" not in " ".join(card.text_content() for card in default_cards)
    assert len(extra_cards) == 1
    assert "Person" in extra_cards[0].text_content()

    saved_filter_cards = tree.xpath('//*[@data-testid="dashboard-saved-filters-default"]//*[@data-testid="dashboard-saved-filter-card"]')
    extra_saved_filter_cards = tree.xpath('//*[@data-testid="dashboard-saved-filters-extra"]//*[@data-testid="dashboard-saved-filter-card"]')

    assert tree.xpath('//*[@data-testid="dashboard-saved-filters"]//*[text()="Saved Filters"]')
    assert len(saved_filter_cards) == 3
    assert "Hidden queue" not in " ".join(card.text_content() for card in saved_filter_cards)
    assert len(extra_saved_filter_cards) == 1
    assert "Hidden queue" in extra_saved_filter_cards[0].text_content()
    assert extra_saved_filter_cards[0].xpath('.//button[normalize-space()="Delete"]')
    assert "Default" in saved_filter_cards[2].xpath('.//*[@data-testid="saved-filter-filter-3"]')[0].text_content()

    saved_filter_row = saved_filter_cards[0].xpath('.//*[@data-testid="saved-filter-filter-1"]')[0]
    saved_filter_url = urlparse(saved_filter_cards[0].xpath('./a[text()="Shift queue"]')[0].get("href"))
    delete_button = saved_filter_row.xpath('.//button[normalize-space()="Delete"]')[0]

    assert not saved_filter_row.xpath('.//button[normalize-space()="Replace with current filters"]')
    assert not saved_filter_row.xpath('.//button[normalize-space()="Set default"]')
    assert delete_button.get("hx-delete") == url_for("assess.delete_saved_filter", filter_id="filter-1")
    assert delete_button.get("hx-target") == "closest [data-testid='dashboard-saved-filter-card']"
    assert delete_button.get("hx-swap") == "delete"
    assert saved_filter_url.path == url_for("assess.assess")
    assert parse_qs(saved_filter_url.query) == {
        "search": ["incident"],
        "tags": ["alpha"],
        "sort": ["date_desc"],
    }
    assert not tree.xpath('//*[@data-testid="dashboard-external-signals"]')


def test_dashboard_opt_in_lazy_loads_pizzint_card(authenticated_client, auth_user, responses_mock, mock_core_get_endpoints):
    _ = mock_core_get_endpoints
    saved_user = auth_user.model_copy(deep=True)
    saved_user.profile.timezone = "Europe/Vienna"
    saved_user.profile.dashboard.show_pizzint = True
    add_user_to_cache(saved_user.model_dump(mode="json"))
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/dashboard/trending-clusters",
        json={"items": [], "total_count": 0},
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/dashboard/pizzint",
        json={
            "state": "fresh",
            "level": 4,
            "smoothed_index": 42.5,
            "observed_at": "2026-08-23T09:00:00Z",
            "fetched_at": "2026-08-23T09:42:39Z",
            "reason": "compute_doughcon_v9: elevated",
        },
    )
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/dashboard/cluster-names", json={"items": []})

    dashboard_response = authenticated_client.get("/")
    dashboard_tree = html.fromstring(dashboard_response.text)
    placeholder = dashboard_tree.xpath('//*[@data-testid="pizzint-card-placeholder"]')[0]

    assert dashboard_response.status_code == 200
    assert placeholder.get("hx-get") == url_for("base.pizzint_card")
    assert placeholder.get("hx-trigger") == "load"

    edit_response = authenticated_client.get("/dashboard/edit")
    edit_tree = html.fromstring(edit_response.text)
    toggle = edit_tree.xpath('//input[@name="dashboard[show_pizzint]"][@type="checkbox"]')[0]
    assert toggle.get("checked") is not None

    card_response = authenticated_client.get("/dashboard/pizzint")
    card_tree = html.fromstring(card_response.text)
    card_text = card_tree.text_content()
    source_link = card_tree.xpath('//a[normalize-space()="PizzINT"]')[0]

    assert card_response.status_code == 200
    assert "DOUGHCON 4" in card_text
    assert "42.5/100" in card_text
    assert "23. August 2026 11:00" in card_text
    assert "DOUBLE TAKE • INCREASED INTELLIGENCE WATCH" in card_text
    assert "compute_doughcon_v9: elevated" not in card_text
    assert "One place spiking doesn't raise DOUGHCON" in card_text
    assert "DOUGHCON 1: Maximum Readiness" in " ".join(card_text.split())
    assert "Data correlation does not imply causation" in card_text
    assert source_link.get("target") == "_blank"
    assert source_link.get("rel") == "noopener noreferrer"
    assert card_tree.xpath('//summary[@aria-label="About DOUGHCON"]')


@pytest.mark.parametrize(
    ("payload", "expected_text", "unexpected_text"),
    [
        (
            {
                "state": "stale",
                "level": 5,
                "smoothed_index": 6.97,
                "observed_at": "2026-08-23T09:00:00Z",
                "fetched_at": "2026-08-23T09:42:39Z",
                "reason": "compute_doughcon_v9: quiet",
            },
            "Stale",
            "PizzINT data unavailable",
        ),
        (
            {
                "state": "unavailable",
                "level": None,
                "smoothed_index": None,
                "observed_at": None,
                "fetched_at": None,
                "reason": None,
            },
            "PizzINT data unavailable",
            "Smoothed index",
        ),
    ],
)
def test_pizzint_card_fallback_states(authenticated_client, responses_mock, payload, expected_text, unexpected_text):
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/dashboard/pizzint", json=payload)

    response = authenticated_client.get("/dashboard/pizzint")

    assert response.status_code == 200
    assert expected_text in response.text
    assert unexpected_text not in response.text


@pytest.mark.parametrize("view_name,view_cls", ADMIN_VIEWS, ids=ADMIN_IDS)
class TestAdminViews:
    def test_admin_views(self, view_name, view_cls):
        assert view_cls._is_admin
        assert view_cls.pretty_name() == view_name

    def test_list_view_renders(self, view_name, view_cls, authenticated_client, mock_core_get_endpoints):
        """
        For each BaseView subclass:
          - GET its base route (list view) → 200
          - the unique name we injected in mock_data appears in the HTML
        """

        payload = mock_core_get_endpoints[view_name]
        target_url = view_cls.get_base_route()
        resp = authenticated_client.get(target_url)

        assert resp.status_code == 200, f"{view_name!r} list-view did not return 200 (got {resp.status_code})"

        html = resp.get_data(as_text=True)

        expected = payload.get("_expect_object", None)
        assert expected is not None, f"Expected: {expected} item in {view_name!r} not found in payload: {payload!r}"

        assert expected in html, f"Expected {expected!r} in the {view_name!r} HTML but did not find it.\nHTML snippet: {html[200:500]}…"
        assert_admin_navigation(html, view_name)


@pytest.mark.parametrize("view_name,view_cls", CRUD_ITEMS, ids=CRUD_IDS)
class TestCRUDViews:
    def test_create_form_renders(
        self,
        view_name,
        view_cls,
        form_data,
        form_formats_from_models,
        authenticated_client,
        mock_core_get_endpoints,
    ):
        # GET the edit form for item_id
        item_id = "0"
        # from pdb import set_trace; set_trace()
        key = view_cls._get_object_key()
        url = view_cls.get_edit_route(**{key: item_id})
        resp = authenticated_client.get(url)
        assert resp.status_code == 200

        html = resp.get_data(as_text=True)
        print(f"FORMDATA FOR : {view_name}")
        print(form_formats_from_models[view_name])
        if view_cls._is_admin:
            assert_admin_navigation(html, view_name)
        actual_keys = form_data(html).get_cleaned_keys()
        allowed = form_formats_from_models[view_name]["allowed"]
        required = form_formats_from_models[view_name]["required"]

        missing_required = required - actual_keys
        extra = actual_keys - allowed

        assert not missing_required, f"{view_name!r} missing required fields: {missing_required} from {actual_keys!r}"
        assert not extra, f"{view_name!r} has unexpected fields: {extra}"

    def test_update_form_renders(
        self,
        view_name,
        view_cls,
        form_data,
        mock_core_get_item_endpoints,
        form_formats_from_models,
        authenticated_client,
    ):
        item_id = str(view_cls.model(**mock_core_get_item_endpoints[view_name]).id)
        key = view_cls._get_object_key()
        url = view_cls.get_edit_route(**{key: item_id})
        resp = authenticated_client.get(url)
        assert resp.status_code == 200

        html = resp.get_data(as_text=True)
        if view_cls._is_admin:
            assert_admin_navigation(html, view_name)
        actual_keys = form_data(html).get_cleaned_keys()
        allowed = form_formats_from_models[view_name]["allowed"]
        required = form_formats_from_models[view_name]["required"]

        missing_required = required - actual_keys
        extra = actual_keys - allowed

        assert not missing_required, f"{view_name!r} missing required fields: {missing_required} from {actual_keys!r}"
        assert not extra, f"{view_name!r} has unexpected fields: {extra}"

    # def test_create_form_submits(self, view_name, view_cls, mock_core_create_endpoints, authenticated_client):
    #     url = view_cls.get_base_route()
    #     resp = authenticated_client.post(url, data=mock_core_create_endpoints[view_name])
    #     assert resp.status_code == 200

    #     html = resp.get_data(as_text=True)
    #     assert "Successfully created" in html

    # def test_update_form_submits(self, view_name, view_cls, mock_core_update_endpoints, authenticated_client):
    #     # PUT to update existing item
    #     item_id = str(mock_core_update_endpoints[view_name]["items"][0]["id"])
    #     key = view_cls._get_object_key()
    #     url = view_cls.get_edit_route(**{key: item_id})
    #     resp = authenticated_client.put(url, data={})
    #     assert resp.status_code == 200

    #     html = resp.get_data(as_text=True)
    #     assert "Successfully updated" in html

    # def test_delete_form(self, view_name, view_cls, mock_core_delete_endpoints, authenticated_client):
    #     # DELETE existing item
    #     item_id = str(mock_core_delete_endpoints[view_name]["items"][0]["id"])
    #     url = view_cls.get_edit_route(item_id)
    #     resp = authenticated_client.delete(url)
    #     assert resp.status_code == 200

    #     html = resp.get_data(as_text=True)
    #     assert "Successfully deleted" in html


class TestSourceView:
    def test_sidebar_badges_are_shared_only_within_each_request(
        self, authenticated_client, auth_user, responses_mock, mock_core_get_endpoints, monkeypatch
    ):
        monkeypatch.setattr(cache, "client", None)
        responses_mock.replace("GET", f"{Config.TARANIS_CORE_URL}/users", json=auth_user.model_dump(mode="json"))
        badge_url = f"{Config.TARANIS_CORE_URL}/config/admin-menu-badges"
        responses_mock.replace("GET", badge_url, json={"osint_source": 4, "bot": 7})

        first = authenticated_client.get(SourceView.get_base_route())
        assert first.status_code == 200
        tree = html.fromstring(first.text)
        assert tree.xpath('//a[contains(@href, "state=failure")]/span[1]/text()') == ["4", "7"]
        assert tree.xpath("//aside//summary/span[@aria-label]/text()") == ["4", "7"]
        assert len([call for call in responses_mock.calls if call.request.url == badge_url]) == 1

        responses_mock.replace("GET", badge_url, json={"osint_source": 5, "bot": 8})
        second = authenticated_client.get(SourceView.get_base_route())
        assert second.status_code == 200
        tree = html.fromstring(second.text)
        assert tree.xpath('//a[contains(@href, "state=failure")]/span[1]/text()') == ["5", "8"]
        assert tree.xpath("//aside//summary/span[@aria-label]/text()") == ["5", "8"]
        assert len([call for call in responses_mock.calls if call.request.url == badge_url]) == 2

        responses_mock.replace("GET", badge_url, json={"osint_source": 0, "bot": 0})
        third = authenticated_client.get(SourceView.get_base_route())
        assert third.status_code == 200
        tree = html.fromstring(third.text)
        assert not tree.xpath('//aside//summary/span[@aria-label] | //aside//a[contains(@href, "state=failure")]')

    @pytest.mark.parametrize("status", [200, 409])
    def test_native_delete_redirects_with_notification(self, authenticated_client, responses_mock, status):
        core_url = f"{Config.TARANIS_CORE_URL}/config/osint-sources/source-1"
        message = "Source deleted" if status == 200 else "Source has related news items"
        responses_mock.delete(core_url, json={"message" if status == 200 else "error": message}, status=status)

        response = authenticated_client.post(SourceView.get_edit_route(osint_source_id="source-1"), data={"_action": "delete"})

        assert response.status_code == 302
        assert response.location == SourceView.get_base_route()
        assert len([call for call in responses_mock.calls if call.request.method == "DELETE" and call.request.url == core_url]) == 1
        with authenticated_client.session_transaction() as session:
            assert ("success" if status == 200 else "error", message) in session["_flashes"]

    def test_bulk_delete_renders_related_news_items_error(self, authenticated_client, responses_mock, htmx_header):
        core_url = f"{Config.TARANIS_CORE_URL}/config/osint-sources"
        related_data_error = (
            "The OSINT source could not be deleted because related news items exist. "
            "Enable force deletion to delete the source and its related data."
        )
        responses_mock.delete(core_url, json={"error": related_data_error}, status=409)

        response = authenticated_client.delete(
            SourceView.get_base_route(),
            data={"ids": ["source-safe", "source-blocked"]},
            headers=htmx_header,
        )

        assert response.status_code == 409
        assert related_data_error in response.get_data(as_text=True)
        assert responses_mock.calls[0].request.url == f"{core_url}?ids=source-safe&ids=source-blocked"

    def test_source_detail_renders_collection_rate(self, authenticated_client, responses_mock):
        source = OSINTSource(
            id="source-rate",
            name="Source rate",
            description="A test source",
            type=COLLECTOR_TYPES.RSS_COLLECTOR,
            parameters={"FEED_URL": "https://example.com/feed.xml"},
            news_items_count=9,
            collection_count=1,
            collection_period="day",
        )
        responses_mock.get(
            f"{Config.TARANIS_CORE_URL}/config/osint-sources/source-rate",
            json=source.model_dump(mode="json"),
            status=200,
        )

        response = authenticated_client.get(SourceView.get_edit_route(osint_source_id="source-rate", period="day"))

        assert response.status_code == 200
        assert "Recent collection: 1 article/day" in response.text
        tree = html.fromstring(response.text)
        assert tree.xpath('//*[@data-testid="detail-collection-period-day"][@aria-current="true"]')
        assert parse_qs(urlparse(responses_mock.calls[0].request.url).query)["period"] == ["day"]

    def test_bulk_create_view_uses_url_based_collectors(self, authenticated_client):
        create_form_response = authenticated_client.get(SourceView.get_edit_route(osint_source_id="0"))
        response = authenticated_client.get(url_for("admin.bulk_create_osint_sources"))

        assert create_form_response.status_code == 200
        assert 'data-testid="bulk-create-osint-sources-button"' in create_form_response.text
        assert response.status_code == 200
        assert "Bulk Create OSINT Sources" in response.text
        assert 'href="https://taranis.ai/docs/admin/collectors/"' in create_form_response.text
        assert "rss_collector" in response.text
        assert "simple_web_collector" in response.text
        assert "rt_collector" in response.text
        assert "misp_collector" in response.text
        assert "mastodon_collector" in create_form_response.text
        assert "mastodon_collector" not in response.text
        assert "manual_collector" not in response.text
        assert "ppn_collector" not in response.text

    def test_bulk_parameter_view_only_excludes_the_varying_url_for_bulk_requests(self, authenticated_client):
        bulk_response = authenticated_client.get(
            url_for(
                "admin.osint_source_parameters",
                osint_source_id="0",
                type="rss_collector",
                bulk="true",
            )
        )
        regular_response = authenticated_client.get(
            url_for(
                "admin.osint_source_parameters",
                osint_source_id="0",
                type="rss_collector",
                bulk="false",
            )
        )

        assert bulk_response.status_code == 200
        assert 'name="parameters[FEED_URL]"' not in bulk_response.text
        assert 'name="parameters[USER_AGENT]"' in bulk_response.text
        assert regular_response.status_code == 200
        assert 'name="parameters[FEED_URL]"' in regular_response.text

    def test_bulk_create_reports_core_import_failures_with_server_status(self, authenticated_client, responses_mock):
        endpoint = f"{Config.TARANIS_CORE_URL}/config/import-osint-sources"
        responses_mock.post(endpoint, json={"error": "Core import failed."}, status=503)
        responses_mock.post(endpoint, body=ConnectTimeout("Core request timed out"))
        form_data = MultiDict(
            [
                ("sources[][name]", "Feed One"),
                ("sources[][url]", "https://example.com/one.xml"),
                ("sources[][name]", "Feed Two"),
                ("sources[][url]", "https://example.com/two.xml"),
                ("type", "rss_collector"),
            ]
        )

        upstream_failure = authenticated_client.post(url_for("admin.bulk_create_osint_sources"), data=form_data)
        transport_failure = authenticated_client.post(url_for("admin.bulk_create_osint_sources"), data=form_data)

        assert upstream_failure.status_code == 503
        assert "Core import failed." in upstream_failure.text
        assert transport_failure.status_code == 502
        assert "Failed to create OSINT sources." in transport_failure.text

    def test_import_post_view(self, authenticated_client, responses_mock):
        """
        Test that the import_post_view method correctly extracts the "sources" key
        from the uploaded JSON file.
        """
        # Create a dummy export file with a "sources" key
        dummy_export_data = {
            "version": 3,
            "sources": [{"name": "Test Source", "type": "rss", "url": "http://example.com/rss"}],
        }
        dummy_file_content = json.dumps(dummy_export_data).encode("utf-8")
        dummy_file = BytesIO(dummy_file_content)
        dummy_file.name = "test.json"

        responses_mock.post(
            f"{Config.TARANIS_CORE_URL}/config/import-osint-sources",
            json={"message": "Sources imported successfully"},
            status=200,
            content_type="application/json",
        )

        # Simulate the POST request
        resp = authenticated_client.post(
            SourceView.get_import_route(),
            data={"file": (dummy_file, "test.json")},
            content_type="multipart/form-data",
        )

        assert resp.status_code == 302, f"Expected redirect response, got {resp.status_code}"
        assert resp.headers["Location"] == SourceView.get_base_route()

        assert len(responses_mock.calls) == 1
        assert urlparse(responses_mock.calls[0].request.url).path.removeprefix("/api") == "/config/import-osint-sources"
        assert _json_request_body(responses_mock.calls[0]) == dummy_export_data

    def test_import_post_view_no_file(self, authenticated_client):
        """
        Test that the import_post_view method returns an error when no file is provided.
        """
        resp = authenticated_client.post(SourceView.get_import_route(), data={}, content_type="multipart/form-data")

        assert resp.status_code == 200, "Expected 200 OK response with error message in content"
        html = resp.get_data(as_text=True)
        assert "No file or organization provided" in html

    def test_import_post_view_api_failure(self, authenticated_client, responses_mock):
        """
        Test that the import_post_view method returns an error when the CoreApi call fails.
        """
        dummy_export_data = {
            "version": 3,
            "sources": [{"name": "Test Source", "type": "rss", "url": "http://example.com/rss"}],
        }
        dummy_file_content = json.dumps(dummy_export_data).encode("utf-8")
        dummy_file = BytesIO(dummy_file_content)
        dummy_file.name = "test.json"

        responses_mock.post(
            f"{Config.TARANIS_CORE_URL}/config/import-osint-sources",
            json={"error": "Failed to import sources"},
            status=500,
            content_type="application/json",
        )

        resp = authenticated_client.post(
            SourceView.get_import_route(),
            data={"file": (dummy_file, "test.json")},
            content_type="multipart/form-data",
        )

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "Failed to import sources" in html
        assert len(responses_mock.calls) == 1
        assert _json_request_body(responses_mock.calls[0]) == dummy_export_data

    def test_process_form_data_accepts_valid_png_icon(self, app):
        with (
            patch.object(SourceView, "store_form_data", return_value=({"stored": True}, None)) as mock_store,
            app.test_request_context(
                SourceView.get_base_route(),
                method="POST",
                data={"icon": (BytesIO(_VALID_PNG_BYTES), "icon.png", "image/png")},
                content_type="multipart/form-data",
            ),
        ):
            response, error = SourceView.process_form_data("0")

        assert error is None
        assert response == {"stored": True}
        mock_store.assert_called_once()
        processed_data = mock_store.call_args.args[0]
        assert processed_data["icon"] == base64.b64encode(_VALID_PNG_BYTES).decode("utf-8")

    def test_process_form_data_rejects_oversized_icon(self, app):
        max_bytes = Config.OSINT_SOURCE_ICON_MAX_BYTES
        oversized_icon = b"\x00" * (max_bytes + 1)

        with (
            patch.object(SourceView, "store_form_data") as mock_store,
            app.test_request_context(
                SourceView.get_base_route(),
                method="POST",
                data={"icon": (BytesIO(oversized_icon), "icon.png", "image/png")},
                content_type="multipart/form-data",
            ),
        ):
            response, error = SourceView.process_form_data("0")

        assert response is None
        assert error == f"Icon file exceeds maximum size of {max_bytes} bytes."
        mock_store.assert_not_called()

    def test_process_form_data_returns_core_error_message(self, app):
        with (
            patch.object(
                SourceView,
                "store_form_data",
                return_value=(
                    None,
                    {"error": "Icon payload is not a valid image file."},
                ),
            ),
            app.test_request_context(
                SourceView.get_base_route(),
                method="POST",
                data={"icon": (BytesIO(b"not-an-image"), "icon.png", "image/png")},
                content_type="multipart/form-data",
            ),
        ):
            response, error = SourceView.process_form_data("0")

        assert response is None
        assert error == "Icon payload is not a valid image file."

    def test_process_form_data_can_delete_icon_without_upload(self, app):
        with (
            patch.object(SourceView, "store_form_data", return_value=({"stored": True}, None)) as mock_store,
            app.test_request_context(
                SourceView.get_base_route(),
                method="POST",
                data={"delete_icon": "true"},
                content_type="multipart/form-data",
            ),
        ):
            response, error = SourceView.process_form_data("123")

        assert error is None
        assert response == {"stored": True}
        mock_store.assert_called_once()
        processed_data = mock_store.call_args.args[0]
        assert processed_data["icon"] == ""
        assert "delete_icon" not in processed_data

    def test_process_form_data_delete_icon_wins_over_file_upload(self, app):
        max_bytes = Config.OSINT_SOURCE_ICON_MAX_BYTES
        oversized_icon = b"\x00" * (max_bytes + 1)

        with (
            patch.object(SourceView, "store_form_data", return_value=({"stored": True}, None)) as mock_store,
            app.test_request_context(
                SourceView.get_base_route(),
                method="POST",
                data={
                    "delete_icon": "true",
                    "icon": (BytesIO(oversized_icon), "icon.png", "image/png"),
                },
                content_type="multipart/form-data",
            ),
        ):
            response, error = SourceView.process_form_data("123")

        assert error is None
        assert response == {"stored": True}
        mock_store.assert_called_once()
        processed_data = mock_store.call_args.args[0]
        assert processed_data["icon"] == ""

    def test_osint_source_preview_shows_failure_and_retrigger_action(self, app):
        task_result = Task(
            id="source_preview_42",
            status="FAILURE",
            result=TaskResult(
                message="Connection refused",
                reason="preview_failed",
                retryable=False,
                data=None,
            ),
        )

        with app.test_request_context("/"):
            rendered = render_template(
                "osint_source/osint_source_preview.html",
                task_result=task_result,
                osint_source_id="42",
            )

        assert "OSINT source preview failed." in rendered
        assert "Connection refused" in rendered
        assert "hx-post=" in rendered
        assert "source_preview/42" in rendered
        assert 'hx-target="#source_preview"' in rendered
        assert "Retrigger preview" in rendered

    def test_osint_source_preview_shows_started_task_without_result(self, authenticated_client, responses_mock):
        responses_mock.get(
            f"{Config.TARANIS_CORE_URL}/config/osint-sources/42/preview",
            json={"id": "source_preview_42", "status": "STARTED"},
            status=202,
        )

        response = authenticated_client.get("/admin/source_preview/42")

        assert response.status_code == 200
        assert "OSINT source preview is currently being processed." in response.text
        assert 'realtime:osint_source.preview.finished[detail.resource.id=="42"] from:document' in response.text
        assert "realtime:resync from:document" in response.text
        assert "every 20s" in response.text


class TestWordListView:
    def test_table_container_actions_replace_outer_html(self, app):
        with app.test_request_context("/admin/word_lists"):
            word_lists = CacheObject([])
            context = WordListView.get_view_context(word_lists)
            context["word_lists"] = word_lists
            tree = html.fromstring(render_template(WordListView.get_htmx_list_template(), **context))

        container_nodes = tree.xpath('//*[@id="word_list-table-container"]')
        assert container_nodes, "Expected #word_list-table-container in rendered template"

        load_default_buttons = tree.xpath('//*[@data-testid="load-default-word_list-button"]')
        assert load_default_buttons, "Expected load-default-word_list-button in rendered template"
        load_default_button = load_default_buttons[0]

        delete_buttons = tree.xpath('//*[@data-testid="delete-word_list-button"]')
        assert delete_buttons, "Expected delete-word_list-button in rendered template"
        delete_button = delete_buttons[0]

        assert load_default_button.get("hx-target") == "#word_list-table-container"
        assert load_default_button.get("hx-swap") == "outerHTML"
        assert delete_button.get("hx-target") == "#word_list-table-container"
        assert delete_button.get("hx-swap") == "outerHTML"

    def test_import_post_view_no_file_renders_inline_error(self, authenticated_client):
        resp = authenticated_client.post(WordListView.get_import_route(), data={}, content_type="multipart/form-data")

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "No file provided" in html
        assert 'hx-swap-oob="true"' not in html

    def test_import_post_view_api_failure_renders_inline_error(self, authenticated_client, responses_mock):
        dummy_export_data = {
            "version": 1,
            "data": [{"name": "Test wordlist", "entries": []}],
        }
        dummy_file_content = json.dumps(dummy_export_data).encode("utf-8")
        dummy_file = BytesIO(dummy_file_content)
        dummy_file.name = "test.json"

        responses_mock.post(
            f"{Config.TARANIS_CORE_URL}/config/import-word-lists",
            json={"error": "Failed to import word lists"},
            status=500,
            content_type="application/json",
        )

        resp = authenticated_client.post(
            WordListView.get_import_route(),
            data={"file": (dummy_file, "test.json")},
            content_type="multipart/form-data",
        )

        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "Failed to import word lists" in html
        assert 'hx-swap-oob="true"' not in html


def test_report_item_type_submitted_form_model_uses_shared_normalization(app):
    with app.test_request_context(
        "/admin/report-item-types/0",
        method="POST",
        data={
            "title": "Incident Report",
            "description": "Shared normalization",
            "attribute_groups[][index]": "0",
            "attribute_groups[][title]": "Indicators",
            "attribute_groups[][attribute_group_items][][index]": "0",
            "attribute_groups[][attribute_group_items][][title]": "Domain",
            "csrf_token": "secret",
        },
    ):
        model = cast(ReportItemType | None, ReportItemTypeView._submitted_form_model())

    assert model is not None
    attribute_groups = model.attribute_groups or []
    assert model.title == "Incident Report"
    assert len(attribute_groups) == 1
    assert attribute_groups[0].title == "Indicators"
    assert len(attribute_groups[0].attribute_group_items) == 1
    assert attribute_groups[0].attribute_group_items[0].title == "Domain"


def test_product_type_save_redirects_to_edit_page_with_template_compatibility_warnings(
    authenticated_client, responses_mock, mock_core_get_endpoints
):
    product_type_id = "product-type-1"
    core_base_url = f"{Config.TARANIS_CORE_URL}/config/product-types"
    core_url = f"{core_base_url}/{product_type_id}"
    warning = "The template uses a value that is not available for report type 'OSINT Report'."
    responses_mock.post(core_base_url, json={"message": "Product type created", "id": product_type_id, "warnings": [warning]}, status=201)
    saved = {"message": "Product type updated", "id": product_type_id}
    responses_mock.patch(core_url, json=saved | {"warnings": [warning]})
    responses_mock.patch(core_url, json=saved | {"warnings": []})
    responses_mock.get(
        core_url,
        json={
            "id": product_type_id,
            "title": "CERT Daily",
            "type": "html_presenter",
            "parameters": {"TEMPLATE_PATH": "cert_at_daily_report.html"},
            "report_types": ["report-type-1"],
        },
    )
    edit_route = ProductTypeView.get_edit_route(product_type_id=product_type_id)
    form = {
        "title": "CERT Daily",
        "type": "html_presenter",
        "report_types[]": "report-type-1",
        "parameters[TEMPLATE_PATH]": "cert_at_daily_report.html",
    }

    def warnings_on(page) -> list[str]:
        tree = html.fromstring(page.text)
        return [item.text_content().strip() for item in tree.xpath('//*[@data-test-id="product-type-template-warnings"]//li')]

    created = authenticated_client.post(ProductTypeView.get_base_route(), data=form, headers={"HX-Request": "true"})
    assert created.status_code == 204
    assert created.headers["HX-Redirect"] == edit_route
    assert warnings_on(authenticated_client.get(edit_route)) == [warning]

    incompatible = authenticated_client.post(edit_route, data=form)
    assert incompatible.status_code == 302
    assert incompatible.location == edit_route
    edit_page = authenticated_client.get(edit_route)
    assert edit_page.status_code == 200
    assert warnings_on(edit_page) == [warning]
    tree = html.fromstring(edit_page.text)
    assert tree.xpath('//form[@id="product_type-form"]/@action') == [edit_route]
    assert "Product type updated" in tree.xpath('//*[@id="notification-message"]/text()')
    assert tree.text_content().count(warning) == 1
    assert warning not in tree.xpath('//*[@id="notification-bar"]//@data-message')
    assert warnings_on(authenticated_client.get(edit_route)) == []

    compatible = authenticated_client.post(edit_route, data=form)
    assert compatible.status_code == 302
    assert compatible.location == ProductTypeView.get_base_route()


def test_product_type_save_caps_template_warnings(authenticated_client, responses_mock, mock_core_get_endpoints):
    product_type_id = "product-type-1"
    core_url = f"{Config.TARANIS_CORE_URL}/config/product-types/{product_type_id}"
    # Random titles: Flask compresses the session cookie, so repeated characters would not grow it.
    warnings = [f"The template uses a value that is not available for report type '{secrets.token_urlsafe(750)}'." for _ in range(8)]
    responses_mock.patch(core_url, json={"message": "Product type updated", "id": product_type_id, "warnings": warnings})
    responses_mock.get(
        core_url,
        json={"id": product_type_id, "title": "CERT Daily", "type": "html_presenter", "parameters": {}, "report_types": []},
    )
    edit_route = ProductTypeView.get_edit_route(product_type_id=product_type_id)
    form = {"title": "CERT Daily", "type": "html_presenter", "parameters[TEMPLATE_PATH]": "cert_at_daily_report.html"}

    saved = authenticated_client.post(edit_route, data=form)

    assert saved.status_code == 302
    session_cookies = [header for header in saved.headers.getlist("Set-Cookie") if header.startswith("session=")]
    assert session_cookies
    assert all(len(header) < 4000 for header in session_cookies)
    tree = html.fromstring(authenticated_client.get(edit_route).text)
    shown = [item.text_content().strip() for item in tree.xpath('//*[@data-test-id="product-type-template-warnings"]//li')]
    assert len(shown) == 6
    assert all(len(warning) <= 200 for warning in shown[:5])
    assert shown[-1] == "... and 3 more warnings."


def test_product_type_template_warnings_stay_with_their_product_type(authenticated_client, responses_mock, mock_core_get_endpoints):
    core_base_url = f"{Config.TARANIS_CORE_URL}/config/product-types"
    form = {"title": "CERT Daily", "type": "html_presenter", "parameters[TEMPLATE_PATH]": "cert_at_daily_report.html"}
    # Saves of A answer in this order; the last one repeats.
    for warnings in (["Warning for A."], ["Warning for A."], [], ["Warning for A."]):
        responses_mock.patch(
            f"{core_base_url}/product-type-a", json={"message": "Product type updated", "id": "product-type-a", "warnings": warnings}
        )
    responses_mock.patch(
        f"{core_base_url}/product-type-b", json={"message": "Product type updated", "id": "product-type-b", "warnings": ["Warning for B."]}
    )
    for product_type_id in ("product-type-a", "product-type-b"):
        responses_mock.get(
            f"{core_base_url}/{product_type_id}",
            json={"id": product_type_id, "title": "CERT Daily", "type": "html_presenter", "parameters": {}, "report_types": []},
        )

    def save(product_type_id: str) -> None:
        assert authenticated_client.post(ProductTypeView.get_edit_route(product_type_id=product_type_id), data=form).status_code == 302

    def warnings_on(product_type_id: str) -> list[str]:
        page = authenticated_client.get(ProductTypeView.get_edit_route(product_type_id=product_type_id))
        tree = html.fromstring(page.text)
        return [item.text_content().strip() for item in tree.xpath('//*[@data-test-id="product-type-template-warnings"]//li')]

    # Another tab opening B neither consumes nor shows A's warnings.
    save("product-type-a")
    assert warnings_on("product-type-b") == []
    assert warnings_on("product-type-a") == ["Warning for A."]
    assert warnings_on("product-type-a") == []

    # A compatible save drops A's unread warnings.
    save("product-type-a")
    save("product-type-a")
    assert warnings_on("product-type-a") == []

    # The session keeps only the last save's warnings, so unread entries cannot pile up.
    save("product-type-a")
    save("product-type-b")
    assert warnings_on("product-type-a") == []
    assert warnings_on("product-type-b") == ["Warning for B."]


def test_osint_source_form_shows_current_icon_and_delete_option(app):
    osint_source = OSINTSource.model_construct(
        id="source-with-icon",
        name="Test source",
        description="",
        rank=3,
        type=COLLECTOR_TYPES.RSS_COLLECTOR,
        parameters={},
        icon=_VALID_PNG_BASE64,
        enabled=True,
        news_items_count=7,
        status=None,
    )

    with app.test_request_context("/"):
        enable_url = url_for("admin.toggle_osint_source_state", osint_source_id=osint_source.id, new_state="enabled")
        disable_url = url_for("admin.toggle_osint_source_state", osint_source_id=osint_source.id, new_state="disabled")
        html = render_template(
            "osint_source/osint_source_form.html",
            model_name="osint_source",
            submit_text="Update OSINT Source",
            form_action="/frontend/admin/sources/source-with-icon",
            form_error={},
            osint_source=osint_source,
            icon_accept="image/png",
            collector_types=[],
            parameters=[],
            parameter_values={},
        )

    assert "Current icon" in html
    assert "An icon is currently uploaded." in html
    assert 'name="delete_icon"' in html
    assert 'data-testid="current-osint-icon"' in html
    assert 'data-testid="osint-source-rank"' in html
    assert 'value="3"' in html
    assert 'aria-label="3 stars"' in html
    assert "News items in database: 7" in html
    assert "source_preview/source-with-icon" in html
    assert "source_collect/source-with-icon" in html
    assert "Preview" in html
    assert "Collect" in html
    assert "checked" in html
    assert f'hx-post="{enable_url}"' in html
    assert f'hx-post="{disable_url}"' in html
    assert html.count('hx-swap="outerHTML"') >= 3


def test_osint_source_form_disables_rank_for_manual_source(app):
    osint_source = OSINTSource.model_construct(
        id="manual",
        name="Manual",
        description="",
        rank=0,
        type=COLLECTOR_TYPES.MANUAL_COLLECTOR,
        parameters={},
        icon=None,
        enabled=True,
        news_items_count=13,
        status=None,
    )

    with app.test_request_context("/"):
        html = render_template(
            "osint_source/osint_source_form.html",
            model_name="osint_source",
            submit_text="Update OSINT Source",
            form_action='hx-put="/frontend/admin/sources/manual"',
            form_error={},
            osint_source=osint_source,
            icon_accept="image/png",
            collector_types=[],
            parameters=[],
            parameter_values={},
        )

    assert 'data-testid="osint-source-rank"' in html
    assert 'name="rank" value="0"' in html
    assert 'aria-label="Unrated"' in html
    assert "News items in database: 13" in html
    assert html.count('name="rank"') == 7
    assert html.count("disabled") >= 6
    assert "source_preview/manual" not in html
    assert "source_collect/manual" not in html


@pytest.mark.parametrize(
    ("frontend_debug", "core_debug", "health_available", "badge_visible"),
    [
        (False, False, True, False),
        (False, True, True, True),
        (True, False, True, False),
        (True, True, True, True),
        (False, None, True, False),
        (False, None, False, False),
        (True, None, False, False),
    ],
)
def test_admin_dashboard_renders_health_card(
    authenticated_client, auth_user, responses_mock, monkeypatch, frontend_debug, core_debug, health_available, badge_visible
):
    cache.clear()
    add_user_to_cache(auth_user.model_dump(mode="json"))

    monkeypatch.setattr(Config, "DEBUG", frontend_debug)
    monkeypatch.setitem(authenticated_client.application.config, "DEBUG", not frontend_debug)
    monkeypatch.setattr(Config, "BUILD_DATE", datetime.fromisoformat("2025-01-16T08:45:00+00:00"))
    monkeypatch.setattr(Config, "GIT_INFO", {"tag": "1.3.5", "HEAD": "front456", "branch": "master"})

    health_status = {
        "healthy": False,
        "services": {"database": "up", "seed_data": "up", "broker": "down", "workers": "down"},
    }
    if core_debug is not None:
        health_status["core"] = {"debug": core_debug}

    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}{AdminDashboardView.model._core_endpoint}",
        json={
            "items": [
                {
                    "total_news_items": 10,
                    "total_story_items": 5,
                    "total_products": 2,
                    "report_items_completed": 3,
                    "report_items_in_progress": 1,
                    "latest_collected": "2025-01-14T21:16:42.699574+01:00",
                    "schedule_length": 4,
                    "conflict_count": 0,
                    "health_status": health_status if health_available else None,
                    "task_status_totals": {
                        "successes": 3,
                        "failures": 1,
                        "total": 4,
                        "success_pct": 75,
                    },
                }
            ]
        },
        status=200,
        content_type="application/json",
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}{AdminDashboardView.model._core_endpoint}/build-info",
        json={
            "build_date": "2025-01-15T09:30:00+00:00",
            "tag": "1.3.4",
            "HEAD": "core123",
            "branch": "master",
        },
        status=200,
        content_type="application/json",
    )

    response = authenticated_client.get(AdminDashboardView.get_base_route())

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Release Info" in html
    assert "Core" in html
    assert "Frontend" in html
    assert "1.3.4" in html
    assert "1.3.5" in html
    assert "Commit / Branch:" not in html
    assert "core123" not in html
    assert "front456" not in html
    assert "System Health" in html
    assert "Degraded" in html
    assert "Task Status" in html
    assert "Success rate: 75%" in html
    assert "Database" in html
    assert "Pre-seeded" in html
    assert "Redis" in html
    assert "Workers" in html
    assert html.count('data-test-id="debug-mode-badge"') == int(badge_visible)
    health_card = fromstring(html).xpath('//div[div/span[text()="System Health"]]')[0]
    assert len(health_card.xpath('.//div[span[text()="Core"]]/span[@data-test-id="debug-mode-badge"]')) == int(badge_visible)

    restored = authenticated_client.get(
        AdminDashboardView.get_base_route(), headers={"HX-Request": "true", "HX-History-Restore-Request": "true"}
    )
    assert restored.status_code == 200
    assert restored.text.count('data-test-id="debug-mode-badge"') == int(badge_visible)
    core_urls = [call.request.url.split("?")[0] for call in responses_mock.calls]
    assert core_urls.count(f"{Config.TARANIS_CORE_URL}/dashboard") == 1
    assert f"{Config.TARANIS_CORE_URL}/health" not in core_urls
    assert f"{Config.TARANIS_CORE_URL}/isalive" not in core_urls


def test_persistent_notification_has_no_timeout_animation(app):
    with app.test_request_context():
        persistent = render_template(
            "notification/index.html",
            notification={"message": "Persistent", "persistent": True},
            oob=False,
        )
        timed = render_template(
            "notification/index.html",
            notification={"message": "Timed"},
            oob=False,
        )

    assert "@animationend" not in persistent
    assert '@click="show = false"' in persistent
    assert "@animationend" in timed


def test_assess_page_shows_sidebar_toggle_when_sidebar_exists(authenticated_client, responses_mock):
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/filter-lists",
        json={"tags": [], "sources": [], "groups": [], "languages": []},
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories",
        json={"items": [], "total_count": 0},
    )

    response = authenticated_client.get("/assess")

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'aria-label="Toggle sidebar"' in html
    assert "<noscript>" in html
    assert "#sidebar {" in html
    assert "width: 16rem;" in html
    assert "#sidebar ~ main {" in html
    assert "margin-left: 16rem;" in html
    assert "max-width: calc(100vw - 16rem);" in html


def test_admin_dashboard_renders_frontend_release_info_when_core_build_info_fails(
    authenticated_client, auth_user, responses_mock, monkeypatch
):
    cache.clear()
    add_user_to_cache(auth_user.model_dump(mode="json"))

    monkeypatch.setattr(Config, "BUILD_DATE", datetime.fromisoformat("2025-01-16T08:45:00+00:00"))
    monkeypatch.setattr(Config, "GIT_INFO", {"HEAD": "front456", "branch": "master"})

    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}{AdminDashboardView.model._core_endpoint}",
        json={
            "items": [
                {
                    "total_news_items": 10,
                    "total_story_items": 5,
                    "total_products": 2,
                    "report_items_completed": 3,
                    "report_items_in_progress": 1,
                    "latest_collected": "2025-01-14T21:16:42.699574+01:00",
                    "schedule_length": 4,
                    "conflict_count": 0,
                    "health_status": {
                        "healthy": True,
                        "services": {
                            "database": "up",
                            "seed_data": "up",
                            "broker": "up",
                            "workers": "up",
                        },
                    },
                    "task_status_totals": {
                        "successes": 3,
                        "failures": 1,
                        "total": 4,
                        "success_pct": 75,
                    },
                }
            ]
        },
        status=200,
        content_type="application/json",
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}{AdminDashboardView.model._core_endpoint}/build-info",
        json={"message": "unavailable"},
        status=503,
        content_type="application/json",
    )

    response = authenticated_client.get(AdminDashboardView.get_base_route())

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Frontend" in html
    assert "Commit / Branch:" in html
    assert "front456" in html
    assert "master" in html
    assert "Unavailable" in html
    assert "Task Status" in html


def _dashboard_payload(**overrides: Any) -> dict[str, Any]:
    return {"items": [{"total_news_items": 4, "total_story_items": 2, **overrides}], "total_count": 1}


@pytest.mark.parametrize("show_charts", [True, False])
def test_dashboard_shows_top_sources_sorted_with_percentage_bars(
    authenticated_client, auth_user, responses_mock, mock_core_get_endpoints, show_charts
):
    _ = mock_core_get_endpoints
    saved_user = auth_user.model_copy(deep=True)
    saved_user.profile.dashboard.show_charts = show_charts
    add_user_to_cache(saved_user.model_dump(mode="json"))
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/dashboard/trending-clusters", json={"items": [], "total_count": 0})
    top_sources = [
        {"name": "CERT.at", "count": 3, "percentage": 75.0},
        {"name": "Security Blog", "count": 1, "percentage": 25.0},
    ]
    responses_mock.replace("GET", f"{Config.TARANIS_CORE_URL}/dashboard", json=_dashboard_payload(top_sources=top_sources))

    response = authenticated_client.get("/")

    assert response.status_code == 200
    tree = html.fromstring(response.text)
    if not show_charts:
        assert not tree.xpath('//*[@data-testid="dashboard-top-sources"]')
        return
    rows = tree.xpath('//*[@data-testid="dashboard-top-sources"]//*[@data-testid="dashboard-top-source"]')
    assert [" ".join(row.text_content().split()) for row in rows] == ["CERT.at 75.0%", "Security Blog 25.0%"]
    bar_widths = [bar.get("style") for bar in tree.xpath('//*[@data-testid="dashboard-top-source"]//div[contains(@class, "bg-primary")]')]
    assert bar_widths == ["width: 75.0%", "width: 25.0%"]


def test_dashboard_hides_top_sources_without_news_items(authenticated_client, responses_mock, mock_core_get_endpoints):
    _ = mock_core_get_endpoints
    responses_mock.replace("GET", f"{Config.TARANIS_CORE_URL}/dashboard", json=_dashboard_payload(total_news_items=0, top_sources=[]))

    response = authenticated_client.get("/")

    assert response.status_code == 200
    assert not html.fromstring(response.text).xpath('//*[@data-testid="dashboard-top-sources"]')
