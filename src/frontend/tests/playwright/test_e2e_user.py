import json
import re
import uuid
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from urllib.parse import parse_qs, urlparse

import pytest
from base_e2e_test import BaseE2ETest
from flask import url_for
from htmx_helpers import reset_htmx_state, wait_for_htmx_settled, with_htmx_wait
from playwright.sync_api import Error, Page, expect

from tests.external_e2e import allow_requests_passthru
from tests.playwright.notification_helpers import dismiss_notifications
from tests.playwright.story_seed_payloads import reviewed_stories


ASSESS_STORY_PAGE_SIZE = 20


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args):
    return {**browser_context_args, "no_viewport": False, "viewport": {"width": 2560, "height": 1440}}


@pytest.fixture
def enabled_default_llm_endpoint(core_request_client):
    allow_requests_passthru()
    settings = core_request_client.json_request("GET", "/settings/settings")["items"][0]["settings"]
    endpoint_id = settings["llm_default_endpoint"]
    if not endpoint_id:
        yield
        return
    enabled = settings["llm_endpoints"][endpoint_id]["enabled"]
    core_request_client.post(f"/settings/llm-endpoints/{endpoint_id}", json_data={"enabled": True})
    try:
        yield
    finally:
        core_request_client.post(f"/settings/llm-endpoints/{endpoint_id}", json_data={"enabled": enabled})


@pytest.mark.e2e_user
@pytest.mark.e2e_ci
@pytest.mark.usefixtures("e2e_ci", "ensure_basic_user_permissions")
class TestEndToEndUser(BaseE2ETest):
    """End-to-end tests for the Taranis AI user interface."""

    CERT_REPORT_TYPE_LABEL = "CERT Report"
    ALL_ATTRIBUTE_REPORT_TYPE_LABEL = "Zzz_All Attribute Types Report"
    ALL_ATTRIBUTE_REQUIRED_REPORT_TYPE_LABEL = f"{ALL_ATTRIBUTE_REPORT_TYPE_LABEL} REQUIRED"

    @staticmethod
    def _get_assess_story_counts(page: Page) -> tuple[int, int]:
        story_count = page.get_by_test_id("assess_story_count")
        count_pattern = re.compile(r"(\d+)\s*/\s*(\d+)")
        expect(story_count).to_contain_text(count_pattern)
        count_text = story_count.inner_text()
        match = count_pattern.search(count_text)
        assert match, f"Unable to parse assess story count from: {count_text!r}"
        return int(match.group(1)), int(match.group(2))

    @staticmethod
    def _get_assess_selection_count(page: Page) -> int:
        count_text = page.get_by_test_id("assess_story_selection_count").inner_text()
        match = re.search(r"(\d+)\s+stories selected", count_text)
        assert match, f"Unable to parse assess story selection count from: {count_text!r}"
        return int(match.group(1))

    @pytest.mark.e2e_fast
    def test_login(self, taranis_frontend: Page):
        page = taranis_frontend
        page.context.clear_cookies()
        self.add_keystroke_overlay(page)

        page.goto(url_for("base.login", _external=True))
        expect(page).to_have_title("Taranis AI", timeout=5000)

        self.highlight_element(page.get_by_placeholder("Username"))
        page.get_by_placeholder("Username").fill("user")
        self.highlight_element(page.get_by_placeholder("Password"))
        page.get_by_placeholder("Password").fill("test")
        self.capture_screenshot(page, "./tests/playwright/screenshots/screenshot_login.png")
        self.highlight_element(page.get_by_test_id("login-button")).click()
        expect(page.locator("#dashboard")).to_be_visible()

    def test_analyze_navigation_without_javascript(self, non_admin_logged_in_page: Page):
        browser = non_admin_logged_in_page.context.browser
        assert browser is not None
        context = browser.new_context(java_script_enabled=False)
        context.add_cookies(non_admin_logged_in_page.context.cookies())
        page = context.new_page()

        try:
            page.goto(url_for("analyze.analyze", _external=True))
            expect(page.get_by_test_id("analyze")).to_be_visible()

            search = page.get_by_test_id("report-search-input")
            search.fill("missing report")
            with page.expect_navigation():
                search.press("Enter")
            expect(page).to_have_url(re.compile(r"search=missing(?:\+|%20)report"))
            expect(page.get_by_test_id("analyze")).to_be_visible()

            with page.expect_navigation():
                page.get_by_role("link", name="Title").click()
            expect(page).to_have_url(re.compile(r"order=title_asc"))

            with page.expect_navigation():
                page.get_by_role("link", name="New Report").click()
            expect(page.get_by_role("heading", name="Create Report")).to_be_visible()
        finally:
            context.close()

    def test_story_discussion_without_javascript(self, browser, non_admin_logged_in_page, core_request_client):
        allow_requests_passthru()
        story = core_request_client.json_request(
            "POST", "/assess/news-items", json_data={"title": "Discussion test", "content": uuid.uuid4().hex, "osint_source_id": "manual"}
        )
        story_id = story["story_id"]
        try:
            with browser.new_context(java_script_enabled=False, storage_state=non_admin_logged_in_page.context.storage_state()) as context:
                editor = context.new_page()
                editor.goto(url_for("assess.story_edit", story_id=story_id, _external=True))
                title = editor.get_by_role("textbox", name="Title", exact=True)
                title.fill("Unsaved story title")
                editor.locator("#comments > summary").click()
                editor.get_by_role("textbox", name="Comment text").fill("First comment")
                with context.expect_page() as opened:
                    editor.get_by_role("button", name="Post comment").click()
                thread = opened.value
                expect(thread.locator("#comments li")).to_have_text(re.compile("First comment"))
                expect(title).to_have_value("Unsaved story title")

                for index in range(20):
                    core_request_client.post(f"/discussions/story/{story_id}", json_data={"body": f"Reply {index}"})
                thread.reload()
                thread.get_by_role("link", name="Older comments").click()
                stale_editor = context.new_page()
                stale_editor.goto(thread.url)
                stale_editor.locator("summary").filter(has_text="Edit comment").click()
                stale_editor.get_by_role("textbox", name="Edit comment").fill("Keep this unsent edit")

                thread.get_by_role("button", name="Delete comment").click()
                expect(thread.locator("#comments li")).to_have_text(re.compile("First comment"))
                thread.get_by_label("Confirm deletion").check()
                thread.get_by_role("button", name="Delete comment").click()
                expect(thread.locator("#comments li")).to_have_count(20)
                expect(thread.locator("#comments")).to_contain_text("Reply 19")

                stale_editor.get_by_role("button", name="Save comment").click()
                expect(stale_editor.get_by_text("That comment or discussion is no longer available.", exact=True)).to_be_visible()
                expect(stale_editor.get_by_role("textbox", name="Unsent comment")).to_have_value("Keep this unsent edit")
        finally:
            core_request_client.delete(f"/assess/stories/{story_id}")

    def _capture_dashboard(self, page: Page, filename: str):
        if not self.ci_run:
            page.screenshot(path=f"./tests/playwright/screenshots/{filename}", animations="disabled")

    def test_shared_dashboard(self, browser, non_admin_logged_in_page: Page, authenticated_page_factory, completed_admin_user):
        # The login factory switches cookies in its context. Give the reader an independent session.
        with browser.new_context(
            storage_state=non_admin_logged_in_page.context.storage_state(), viewport={"width": 1500, "height": 840}
        ) as reader_context:
            reader = reader_context.new_page()
            owner = authenticated_page_factory("admin")
            owner.goto(url_for("base.dashboard", _external=True))
            owner.get_by_role("link", name="New dashboard").click()
            owner.get_by_label("Name", exact=True).fill("Morning watch")
            for card in ("assess", "analyze"):
                owner.get_by_label("Available cards").select_option(card)
                owner.get_by_role("button", name="Add card", exact=True).click()
            owner.get_by_role("button", name="Move up Analyze").click()
            owner.get_by_label("Share this dashboard").check()
            owner.get_by_role("button", name="Save dashboard").click()
            expect(owner.get_by_role("heading", name="Morning watch")).to_be_visible()
            reader.goto(url_for("base.library.browse", _external=True))
            reader.get_by_label("Search by name or owner").fill("Morning watch")
            reader.get_by_role("button", name="Search", exact=True).click()
            reader.get_by_role("button", name="Pin", exact=True).click()
            reader.locator("#sidebar").get_by_role("link", name="Morning watch").click()
            expect(reader.locator("main [data-testid$='-card']").first).to_have_attribute("data-testid", "dashboard-analyze-card")
            expect(reader.get_by_role("link", name="Edit dashboard")).to_have_count(0)
            self._capture_dashboard(reader, "docs_dashboard-pinned.png")
            owner.get_by_role("link", name="Edit dashboard").click()
            owner.get_by_label("Share this dashboard").uncheck()
            owner.get_by_role("button", name="Save dashboard").click()
            expect(owner.get_by_role("heading", name="Morning watch")).to_be_visible()
            reader.goto(url_for("base.dashboard", _external=True))
            expect(reader.locator("#sidebar").get_by_role("link", name="Morning watch")).to_have_count(0)
            owner.get_by_role("link", name="Edit dashboard").click()
            owner.get_by_text("Delete dashboard", exact=True).click()
            owner.get_by_role("button", name="Confirm deletion").click()
            expect(owner.locator("#sidebar").get_by_role("link", name="Morning watch")).to_have_count(0)

    def test_pinned_assess_items(
        self, browser, non_admin_logged_in_page: Page, authenticated_page_factory, completed_admin_user, core_request_client
    ):
        with browser.new_context(
            storage_state=non_admin_logged_in_page.context.storage_state(), viewport={"width": 1500, "height": 840}
        ) as reader_context:
            reader = reader_context.new_page()
            owner = authenticated_page_factory("admin")
            owner.goto(url_for("assess.assess", search="morning-watch", _external=True))
            owner.get_by_test_id("assess-saved-filters-button").click()
            dialog = owner.get_by_test_id("assess-saved-filters-dialog")
            dialog.get_by_test_id("saved-filter-name-input").fill("Morning search")
            dialog.get_by_role("button", name="Save current search").click()
            dialog.get_by_test_id("saved-filters-list").locator(":scope > div").filter(has_text="Morning search").get_by_role(
                "link", name="Sharing"
            ).click()
            search_id = urlparse(owner.url).path.split("/")[-1]
            owner.get_by_label("Share this saved search").check()
            owner.get_by_role("button", name="Save sharing").click()
            expect(owner.get_by_label("Share this saved search")).to_be_checked()

            owner.goto(url_for("assess.bookmarks", _external=True))
            owner.get_by_label("New collection name").fill("Morning collection")
            owner.get_by_test_id("create-bookmark-button").click()
            owner.locator("[data-bookmark-card]").filter(has_text="Morning collection").get_by_role("link", name="Sharing").click()
            collection_id = urlparse(owner.url).path.split("/")[-1]
            owner.get_by_label("Share this bookmark collection").check()
            owner.get_by_role("button", name="Save sharing").click()
            expect(owner.get_by_label("Share this bookmark collection")).to_be_checked()

            reader.goto(url_for("base.library.browse", q="Morning", _external=True))
            for name in ("Morning search", "Morning collection"):
                row = reader.locator("main li").filter(has_text=name)
                row.get_by_role("button", name="Pin", exact=True).click()
                expect(reader.locator("#sidebar").get_by_role("link", name=name)).to_be_visible()

            self._capture_dashboard(reader, "docs_dashboard-directory.png")
            reader.locator("#sidebar").get_by_role("link", name="Morning search").click()
            expect(reader.get_by_role("searchbox", name="Search stories")).to_have_value("morning-watch")
            reader.get_by_test_id("assess-saved-filters-button").click()
            search_pins = reader.locator("#assess-pins")
            expect(search_pins.get_by_role("link", name="Morning search")).to_be_visible()
            search_pins.get_by_role("button", name="Unpin").click()
            expect(search_pins.get_by_role("link", name="Morning search")).to_have_count(0)
            reader.goto(url_for("assess.bookmarks", _external=True))
            reader.locator("#assess-pins").get_by_role("link", name="Morning collection").click()
            expect(reader.get_by_text("No visible stories in this collection.")).to_be_visible()
            expect(reader.locator("#sidebar").get_by_role("link", name="Morning search")).to_have_count(0)
            allow_requests_passthru(core_request_client.base_url)
            core_request_client.delete(f"/assess/bookmarks/{collection_id}")
            searches = core_request_client.get("/users/profile").json()["assess_saved_filters"]
            core_request_client.put("/users/profile", json_data={"assess_saved_filters": [s for s in searches if s["id"] != search_id]})

    def test_user_dashboard(self, non_admin_logged_in_page: Page, forward_console_and_page_errors_non_admin, stories_function_wrapper):
        page = non_admin_logged_in_page

        def test_dashboard_edit_settings(page: Page) -> None:
            expect(page.get_by_role("link", name="Taranis AI Logo")).to_be_visible()

            cards = page.get_by_test_id("dashboard-workflow-cards")
            expect(cards.locator(":scope > div")).to_have_count(4)
            assess = page.get_by_test_id("dashboard-assess-card")
            expect(assess).to_contain_text(re.compile(r"There are \d+ news items"))
            expect(assess).to_contain_text(re.compile(r"There are \d+ stories"))
            expect(assess).to_contain_text("This week")
            review = assess.get_by_role("link", name="Start analyst review")
            expect(review).to_have_attribute("title", "Review the current shift's unread Stories and continue through Report to Publish.")
            review.click()
            expect(page).to_have_url(re.compile(r"/analyst-review/start"))
            page.get_by_role("link", name="Dashboard", exact=True).click()

            page.locator("#dashboard").get_by_role("link", name="Assess").click()
            self.capture_screenshot(page, "./tests/playwright/screenshots/assess.png")
            expect(page.get_by_test_id("assess_story_count")).to_be_visible()
            visible_count, total_count = self._get_assess_story_counts(page)
            assert total_count >= visible_count > 0
            assert visible_count == min(ASSESS_STORY_PAGE_SIZE, total_count)
            page.get_by_role("link", name="Dashboard").click()
            expect(page.get_by_role("link", name="Taranis AI Logo")).to_be_visible()

            page.locator("#dashboard").get_by_role("link", name="Analyze").click()
            expect(page.get_by_test_id("new-report-button")).to_contain_text("New Report")
            page.get_by_role("link", name="Dashboard").click()
            expect(page.get_by_role("link", name="Taranis AI Logo")).to_be_visible()

            page.locator("#dashboard").get_by_role("link", name="Publish").click()
            expect(page.get_by_test_id("new-product-button")).to_contain_text("New Product")
            page.get_by_role("link", name="Dashboard").click()
            expect(page.get_by_role("link", name="Taranis AI Logo")).to_be_visible()

            page.get_by_role("link", name="Edit Dashboard").click()
            expect(page.get_by_role("group", name="Recent activity window")).to_be_visible()
            source_limit = page.get_by_role("spinbutton", name="Top Sources Limit")
            expect(source_limit).to_have_value("3")
            source_limit.fill("-1")
            page.get_by_role("button", name="Update Dashboard Settings").click()
            expect(page.locator("#edit_dashboard")).to_be_visible()
            source_limit.fill("0")
            expect(page.get_by_role("checkbox", name="dashboard[show_charts]")).to_be_checked()
            page.get_by_role("button", name="Update Dashboard Settings").click()
            expect(page.locator("#dashboard")).to_be_visible()
            expect(page.get_by_test_id("dashboard-top-sources")).to_have_count(0)
            page.get_by_role("link", name="Edit Dashboard").click()
            expect(source_limit).to_have_value("0")
            source_limit.fill("1")
            page.get_by_role("checkbox", name="dashboard[show_trending_clusters]").uncheck()
            page.get_by_role("checkbox", name="dashboard[show_charts]").uncheck()
            page.get_by_role("button", name="Update Dashboard Settings").click()
            expect(page.locator("#dashboard").get_by_text("Recently Active Tags")).not_to_be_visible()
            expect(page.get_by_test_id("dashboard-top-sources")).to_have_count(0)
            expect(page.get_by_role("main")).to_be_visible()
            page.get_by_role("link", name="Edit Dashboard").click()
            expect(page.get_by_role("group", name="Recent activity window")).to_be_visible()

            expect(source_limit).to_have_value("1")
            source_limit.fill("5")
            page.get_by_role("checkbox", name="dashboard[show_trending_clusters]").check()
            expect(page.get_by_role("checkbox", name="dashboard[show_trending_clusters]")).to_be_visible()
            page.get_by_role("checkbox", name="dashboard[show_charts]").check()
            page.get_by_role("button", name="Update Dashboard Settings").click()
            expect(page.locator("#dashboard")).to_contain_text("Recently Active Tags")
            expect(page.get_by_test_id("dashboard-top-sources")).to_be_visible()
            original_viewport = page.viewport_size
            try:
                page.set_viewport_size({"width": 1440, "height": 900})
                sources = page.get_by_test_id("dashboard-top-sources")
                counts = assess.get_by_text(re.compile(r"There are \d+ news items"))
                sources_box = sources.bounding_box()
                counts_box = counts.bounding_box()
                assert sources_box and counts_box
                assert sources_box["x"] > counts_box["x"] + counts_box["width"]

                page.set_viewport_size({"width": 600, "height": 900})
                sources_box = sources.bounding_box()
                counts_box = counts.bounding_box()
                assert sources_box and counts_box
                assert sources_box["y"] > counts_box["y"] + counts_box["height"]
            finally:
                if original_viewport:
                    page.set_viewport_size(original_viewport)
            expect(page.locator("#dashboard")).to_contain_text("counts show total matching stories")
            expect(page.locator("#dashboard")).to_contain_text("Location")

            expect(page.locator("#dashboard")).to_contain_text("Organization")
            expect(page.locator("#dashboard")).to_contain_text("Product")
            expect(page.locator("#dashboard")).to_contain_text("Person")

        def test_dashboard_entity_location_pagination(page: Page) -> None:
            page.get_by_role("link", name="Location").click()
            cluster_table = page.get_by_test_id("cluster-table")

            def click_pagination(label: str) -> None:
                with_htmx_wait(page, lambda: cluster_table.get_by_text(label).dispatch_event("click"))

            expect(page.get_by_test_id("country-chart")).to_be_visible()
            all_rows = cluster_table.locator("tbody tr")
            expect(all_rows.first).to_be_visible()
            expect(all_rows.first).to_contain_text("USA")
            expect(all_rows.first).to_contain_text("6")
            expect(all_rows).to_have_count(20)
            expect(all_rows.nth(19)).to_contain_text("Ambulanz")
            expect(all_rows.nth(19)).to_contain_text("1")
            footer = cluster_table.locator("tfoot")
            expect(footer).to_contain_text("Page 1 of 7")
            click_pagination("›")
            expect(cluster_table.get_by_role("row", name="Page 2")).to_be_visible()
            click_pagination("›")
            expect(cluster_table.get_by_role("row", name="Page 3")).to_be_visible()
            expect(footer).to_contain_text("Page 3 of 7")
            click_pagination("›")
            expect(cluster_table.get_by_role("row", name="Page 4")).to_be_visible()
            click_pagination("›")
            expect(cluster_table.get_by_role("row", name="Page 5")).to_be_visible()
            click_pagination("›")
            expect(cluster_table.get_by_role("row", name="Page 6")).to_be_visible()
            click_pagination("›")
            expect(footer).to_contain_text("Page 7 of 7")
            expect(all_rows).to_have_count(10)
            expect(all_rows.nth(9)).to_contain_text("zu Hause")
            expect(all_rows.nth(9)).to_contain_text("1")
            click_pagination("«")
            expect(footer).to_contain_text("Page 1 of 7")
            expect(cluster_table.locator("tbody")).to_contain_text("USA")
            cluster_table.get_by_role("combobox").click()
            with_htmx_wait(page, lambda: cluster_table.get_by_role("combobox").select_option("5"))
            expect(all_rows).to_have_count(5)
            expect(footer).to_contain_text("Page 1 of 26")

        page.goto(url_for("base.dashboard", _external=True))
        expect(page.locator("#dashboard")).to_be_visible()
        test_dashboard_edit_settings(page)
        test_dashboard_entity_location_pagination(page)

    @pytest.mark.e2e_fast
    def test_non_admin_direct_admin_attributes_shows_denied_state(
        self,
        non_admin_logged_in_page: Page,
        forward_console_and_page_errors_non_admin,
    ):
        page = non_admin_logged_in_page

        page.goto(url_for("admin.attributes", _external=True))

        expect(page.get_by_text("403 - Access denied")).to_be_visible()

        assert page.get_by_role("link", name="Administration").count() == 0
        assert page.get_by_test_id("attribute-table").count() == 0

    def test_user_profile(self, non_admin_logged_in_page: Page, forward_console_and_page_errors_non_admin, pre_seed_stories):
        page = non_admin_logged_in_page

        def go_to_user_profile():
            page.goto(url_for("user.settings", _external=True))
            expect(page.get_by_text("User", exact=True)).to_be_visible()
            self.capture_screenshot(page, "./tests/playwright/screenshots/user_profile.png")

        def check_profile():
            expect(page.locator("#user-settings-form")).to_contain_text("Split view")
            expect(page.locator("#user-settings-form")).to_contain_text("Show charts")
            expect(page.locator("#user-settings-form")).to_contain_text("Infinite scroll")
            expect(page.locator("#user-settings-form")).to_contain_text("Compact view")
            expect(page.locator("#user-settings-form")).to_contain_text("Dark theme")
            expect(page.locator("#user-settings-form")).to_contain_text("Language")
            expect(page.locator("#user-settings-form")).to_contain_text("End of shift")
            page.locator(".collapse > input").check()
            expect(page.locator("#user-password-form")).to_contain_text("Current password")
            expect(page.locator("#user-password-form")).to_contain_text("New password")
            expect(page.locator("#user-password-form")).to_contain_text("Confirm new password")
            expect(page.get_by_role("button", name="Update password")).to_be_visible()

        def change_password_fail():
            # Wrong current password
            page.get_by_role("textbox", name="Current password").fill("wrong-password")
            page.get_by_role("textbox", name="New password", exact=True).fill("test")
            page.get_by_role("textbox", name="Confirm new password").fill("test")
            page.get_by_role("button", name="Update password").click()
            expect(page.locator("#notification-bar")).to_contain_text("Old password is incorrect")

            # Mismatching new passwords
            page.get_by_role("textbox", name="Current password").fill("test")
            page.get_by_role("textbox", name="New password", exact=True).fill("test1")
            page.get_by_role("textbox", name="Confirm new password").fill("test")
            page.get_by_role("button", name="Update password").click()
            expect(page.locator("#notification-bar")).to_contain_text("New password and confirm password do not match")

        def change_password():
            page.get_by_role("textbox", name="Current password").fill("test")
            page.get_by_role("textbox", name="New password", exact=True).fill("test1")
            page.get_by_role("textbox", name="Confirm new password").fill("test1")
            page.get_by_role("button", name="Update password").click()
            expect(page.locator("#notification-bar")).to_contain_text("Password changed successfully")

        def test_user_profile_settings_adjustments():
            user_settings_url = url_for("user.settings", _external=True)

            page.get_by_role("checkbox", name="Infinite scroll Automatically").uncheck()
            page.get_by_role("checkbox", name="Compact view Use condensed").check()
            with page.expect_response(lambda response: response.request.method == "POST" and response.url == user_settings_url):
                page.get_by_role("button", name="Save changes").click()
            page.get_by_role("link", name="Assess").click()

            with_htmx_wait(page, lambda: page.get_by_role("link", name="Next").click())
            expect(page.locator("#assess-top-bar")).to_be_visible()
            expect(page.get_by_test_id("assess_story_count")).to_be_visible()
            expect(page.locator("#story-pagination")).to_contain_text("Page 2 of")
            page.wait_for_function("() => window.scrollY === 0")
            second_page_url = page.url
            page.get_by_test_id("open-detail-view").first.click()
            back_url = page.locator('[data-test-id="back-to-assess"]').get_attribute("href")
            assert back_url
            assert parse_qs(urlparse(back_url).query) == parse_qs(urlparse(second_page_url).query)
            page.go_back()
            expect(page.locator("#story-pagination")).to_contain_text("Page 2 of")

            with_htmx_wait(page, page.go_back)
            expect(page.locator("#story-pagination")).to_contain_text("Page 1 of")

            page.get_by_text("View", exact=True).click()
            with_htmx_wait(page, page.get_by_role("checkbox", name="Compact view", exact=True).uncheck)
            expect(page.get_by_test_id("assess")).to_be_visible()
            expect(page.get_by_test_id("user-menu-button")).to_have_count(1)

            page.get_by_test_id("user-menu-button").click()
            expect(page.get_by_role("link", name="Profile")).to_be_visible()

            page.get_by_role("link", name="User Settings").click()
            page.get_by_role("checkbox", name="Infinite scroll Automatically").check()
            page.get_by_role("checkbox", name="Compact view Use condensed").uncheck()
            with page.expect_response(lambda response: response.request.method == "POST" and response.url == user_settings_url):
                page.get_by_role("button", name="Save changes").click()

        def relog_in():
            page.get_by_test_id("user-menu-button").click()
            expect(page.get_by_role("link", name="Profile")).to_be_visible()

            page.get_by_role("link", name="Logout").click()
            expect(page.get_by_role("img", name="Taranis Logo")).to_be_visible()

            page.get_by_role("textbox", name="Username").fill("user")
            page.get_by_role("textbox", name="Username").press("Tab")
            page.get_by_role("textbox", name="Password").fill("test1")
            page.get_by_test_id("login-button").click()
            expect(page.get_by_role("link", name="Taranis AI Logo")).to_be_visible()

        def change_password_back():
            page.get_by_test_id("user-menu-button").click()
            expect(page.get_by_role("link", name="Profile")).to_be_visible()

            page.get_by_role("link", name="User Settings").click()
            expect(page.get_by_role("link", name="Taranis AI Logo")).to_be_visible()

            page.locator(".collapse > input").check()
            page.get_by_role("textbox", name="Current password").fill("test1")
            page.get_by_role("textbox", name="New password", exact=True).fill("test")
            page.get_by_role("textbox", name="New password", exact=True).press("Tab")
            page.get_by_role("textbox", name="Confirm new password").fill("test")
            page.get_by_role("button", name="Update password").click()
            expect(page.locator("#notification-bar")).to_contain_text("Password changed successfully")

        go_to_user_profile()
        check_profile()
        change_password_fail()
        change_password()
        test_user_profile_settings_adjustments()
        relog_in()
        change_password_back()

    def test_user_assess(
        self,
        non_admin_logged_in_page: Page,
        forward_console_and_page_errors_non_admin,
        pre_seed_stories,
        core_request_client,
        enabled_default_llm_endpoint,
    ):
        page = non_admin_logged_in_page
        allow_requests_passthru()
        seeded_story = core_request_client.get(f"/assess/stories/{pre_seed_stories[0]['story_id']}").json()
        assess_url = url_for("assess.assess", source=seeded_story["news_items"][0]["osint_source_id"], _external=True)

        def go_to_assess():
            page.goto(assess_url)
            expect(page.get_by_test_id("assess")).to_be_visible()
            expect(page.get_by_test_id("assess_story_count")).to_be_visible(timeout=30000)
            visible_count, total_count = self._get_assess_story_counts(page)
            assert total_count >= visible_count > 0
            self.capture_screenshot(page, "./tests/playwright/screenshots/user_assess.png")
            return total_count

        def access_story():
            target_title = pre_seed_stories[0]["title"]
            page.goto(
                url_for(
                    "assess.assess",
                    source=seeded_story["news_items"][0]["osint_source_id"],
                    timefrom="2026-01-01T00:00",
                    timeto="2026-02-01T00:00",
                    _external=True,
                )
            )
            filtered_url = page.url
            page.route(
                "**/assess?*",
                lambda route: route.fulfill(
                    status=503,
                    content_type="text/html",
                    body='<section id="notification-bar"><div role="alert">Unable to load stories.</div></section>',
                ),
                times=1,
            )
            with page.expect_response(lambda response: urlparse(response.url).path.endswith("/assess") and response.status == 503):
                page.get_by_role("combobox", name="Time period", exact=True).select_option(label="Any time")
            with pytest.raises(AssertionError, match=r"HTMX response error .* for GET .*/assess.* returned 503"):
                wait_for_htmx_settled(page)
            reset_htmx_state(page)
            expect(page.get_by_role("alert")).to_contain_text("Unable to load stories.")
            assert page.url == filtered_url
            expect(page.get_by_role("textbox", name="From", exact=True)).to_have_value("2026-01-01T00:00")
            expect(page.get_by_role("textbox", name="To", exact=True)).to_have_value("2026-02-01T00:00")
            with_htmx_wait(page, lambda: page.get_by_role("combobox", name="Time period", exact=True).select_option(label="Any time"))
            remaining_filters = parse_qs(urlparse(page.url).query)
            assert not {"range", "timefrom", "timeto"}.intersection(remaining_filters)
            assert remaining_filters["source"] == [seeded_story["news_items"][0]["osint_source_id"]]
            expect(page.get_by_role("textbox", name="From", exact=True)).to_have_value("")
            expect(page.get_by_role("textbox", name="To", exact=True)).to_have_value("")
            search = page.get_by_placeholder("Search stories")
            with_htmx_wait(page, lambda: search.fill("no-matching-assess-story-7cc87"))
            expect(page.get_by_text("No stories found.", exact=True)).to_be_visible()
            requests = []

            def record_assess_request(request):
                if urlparse(request.url).path.endswith("/assess"):
                    requests.append(request.url)

            page.on("request", record_assess_request)
            with_htmx_wait(page, lambda: search.fill(target_title))
            expect(page.locator("#story-list article[data-story-id]")).to_have_count(1)
            search.blur()
            assert len(requests) == 1
            page.remove_listener("request", record_assess_request)

            story = page.locator("article", has=page.get_by_test_id("story-title").filter(has_text=target_title)).first
            expect(story).to_be_visible()
            story_id = story.get_attribute("data-story-id")
            assert story_id, "Expected story card to expose a story id"

            def story_card():
                return page.locator(f'article[data-story-id="{story_id}"]')

            source_icon = story_card().locator('[data-test-id="story-source-icons"] [tabindex="0"]').first
            expect(source_icon).to_be_visible()
            page.mouse.move(0, 0)
            source_icon.focus()
            page.keyboard.press("Shift+Tab")
            page.wait_for_function(
                "icon => getComputedStyle(icon.parentElement, '::before').opacity === '0'", arg=source_icon.element_handle()
            )
            page.keyboard.press("Tab")
            expect(source_icon).to_be_focused()
            page.wait_for_function(
                "icon => getComputedStyle(icon.parentElement, '::before').opacity === '1'", arg=source_icon.element_handle()
            )
            page.keyboard.press("Tab")

            page.goto(url_for("assess.assess", search=target_title, _external=True))
            source_icon.press("Enter")
            page.wait_for_url(lambda url: "source=" in url)
            assert parse_qs(urlparse(page.url).query) == {
                "search": [target_title],
                "source": [seeded_story["news_items"][0]["osint_source_id"]],
            }

            menu = story_card().get_by_test_id("story-actions-menu")
            expect(menu).to_be_attached()
            expect(menu).to_be_visible()
            expect(menu).to_be_enabled()
            title = story_card().locator("h2[data-testid='story-title']").inner_text()
            edited_title = f"{title} edited title"

            story_card().get_by_test_id("toggle-summary").click()
            with_htmx_wait(page, story_card().get_by_test_id("toggle-read").click)
            with_htmx_wait(page, story_card().get_by_test_id("toggle-important").click)
            story_card().get_by_test_id("story-actions-menu").click()
            share_story = story_card().get_by_test_id("share-story")
            assess_url = page.url
            with_htmx_wait(page, share_story.click)
            dialog = page.locator("#share_story_to_connector_dialog")
            expect(dialog).to_be_visible()
            expect(page).to_have_url(assess_url)
            dialog.get_by_role("button", name="✕").click()
            story_card().get_by_test_id("open-detail-view").click()
            expect(page.get_by_test_id("story-title")).to_contain_text(title)
            back_to_assess = page.locator('[data-test-id="back-to-assess"]')
            return_url = back_to_assess.get_attribute("href")
            assert return_url
            assert parse_qs(urlparse(return_url).query) == parse_qs(urlparse(assess_url).query)
            page.go_back()
            expect(page.get_by_placeholder("Search stories")).to_have_value(target_title)
            for use_shortcut in (True, False):
                story_card().locator('input[name="story_ids"]').check()
                expect(page.get_by_test_id("assess_story_selection_count")).to_have_text("1 stories selected")
                if use_shortcut:
                    story_card().locator('input[name="story_ids"]').blur()
                    page.keyboard.press("e")
                    expect(page).to_have_url(assess_url)
                    page.keyboard.press("Shift+E")
                else:
                    page.locator("#assess-top-bar").get_by_role("button", name="Edit").click()
                expect(page).to_have_url(re.compile(rf"/story/{story_id}/edit\?"))
                expect(page.get_by_role("textbox", name="Title", exact=True)).to_have_value(title)
                expect(back_to_assess).to_have_attribute("href", return_url)
                back_to_assess.click()
                expect(page.get_by_placeholder("Search stories")).to_have_value(target_title)
            story_card().get_by_test_id("open-detail-view").click()
            expect(back_to_assess).to_have_attribute("href", return_url)
            page.get_by_role("link", name=re.compile(r"^Edit [Ss]tory$")).click()
            expect(back_to_assess).to_have_attribute("href", return_url)
            page.get_by_role("textbox", name="Title").fill(edited_title)
            page.get_by_role("textbox", name="Summary").fill("Test summary")
            page.locator("#comments > summary").click()
            page.get_by_role("textbox", name="Comment text").fill("Test analyst comment")
            with_htmx_wait(page, page.get_by_role("button", name="Post comment").click)
            comment = page.locator("#comments li").filter(has_text="Test analyst comment")
            edit = comment.get_by_role("button", name="Edit comment")
            editor = comment.get_by_role("textbox", name="Edit comment")
            expect(comment.get_by_role("button", name="Delete comment")).to_be_visible()
            edit.click()
            expect(editor).to_be_focused()
            expect(comment.locator("p").filter(has_text="Test analyst comment")).not_to_be_visible()
            editor.fill("Discarded edit")
            page.once("dialog", lambda dialog: dialog.dismiss())
            with page.expect_event("dialog"):
                page.get_by_role("button", name="Save changes").click()
            expect(editor).to_have_value("Discarded edit")
            comment.get_by_role("button", name="Cancel").click()
            edit.click()
            expect(editor).to_have_value("Test analyst comment")
            page.get_by_text("Add a comment", exact=True).click()
            reply = page.get_by_role("textbox", name="Comment text")
            reply.fill("Another reply")
            editor.fill("Updated analyst comment")
            with_htmx_wait(page, comment.get_by_role("button", name="Save comment").click)
            expect(page.locator("#comments p").filter(has_text="Updated analyst comment")).to_be_visible()
            expect(reply).to_have_value("Another reply")
            with_htmx_wait(page, page.get_by_role("button", name="Post comment").click)
            posted_reply = page.locator("#comments li").filter(has_text="Another reply")
            posted_reply.get_by_role("button", name="Delete comment").click()
            with_htmx_wait(page, page.locator(".swal2-confirm").click)
            expect(posted_reply).to_have_count(0)
            expect(page.get_by_role("textbox", name="Title")).to_have_value(edited_title)
            expect(page.get_by_role("textbox", name="Summary")).to_have_value("Test summary")
            news_item_card = page.locator("article[id^='news-item-card-']").first
            news_item_card.get_by_test_id("edit-newsitem-tags").click()
            expect(news_item_card.get_by_role("heading", name="News item tags")).to_be_in_viewport()
            news_item_card.get_by_test_id("news-item-tag-name-input").fill("tag name")
            news_item_card.get_by_test_id("news-item-tag-value-input").fill("tag value")
            news_item_card.get_by_role("button", name="Add tag").click()
            news_item_card.get_by_test_id("news-item-tag-name-input").nth(1).fill("tag 2")
            news_item_card.get_by_test_id("news-item-tag-value-input").nth(1).fill("value2")
            with_htmx_wait(page, page.get_by_role("button", name="Save tags").click)
            # Saving tags advanced the Story revision while the main form had unsaved text.
            with page.expect_response(lambda response: response.status == 409 and f"/story/{story_id}/edit" in response.url):
                page.get_by_role("button", name="Save changes", exact=True).click()
            expect(page.get_by_role("link", name="Open latest Story in a new tab")).to_be_visible()
            expect(page.get_by_role("textbox", name="Title")).to_have_value(edited_title)
            expect(page.get_by_role("textbox", name="Summary")).to_have_value("Test summary")
            page.reload()
            expect(page.get_by_role("textbox", name="Title")).to_have_value(title)
            page.get_by_role("textbox", name="Title").fill(edited_title)
            page.get_by_role("textbox", name="Summary").fill("Test summary")
            page.get_by_role("button", name="Add attribute").click()
            attribute_key = page.get_by_test_id("attribute-key-input").nth(1)
            for reserved_key in ("TLP", "tlp_override"):
                attribute_key.fill(reserved_key)
                assert attribute_key.evaluate("element => element.validity.patternMismatch")
            attribute_key.fill("CUSTOM_")
            attribute_key.press_sequentially("BOT_NOTE")
            expect(attribute_key).to_have_value("CUSTOM_BOT_NOTE")
            assert attribute_key.evaluate("element => element.checkValidity()")
            page.get_by_test_id("attribute-value-input").nth(1).fill("value attr")
            page.get_by_role("button", name="Add attribute").click()
            page.get_by_test_id("attribute-key-input").last.fill("UI_TEST_BOT")
            bot_attribute = page.get_by_test_id("attribute-value-input").last
            bot_attribute.fill("preserved bot marker")
            page.get_by_role("heading", name="Attributes", exact=True).click()
            expect(bot_attribute).not_to_be_visible()
            with_htmx_wait(page, lambda: page.get_by_role("button", name="Save changes").click())
            expect(page.get_by_role("heading", name=edited_title, exact=True)).to_be_visible()
            bot_attribute = page.get_by_test_id("attribute-value-input").last
            expect(bot_attribute).not_to_be_visible()
            page.get_by_role("checkbox", name="Show bot attributes").check()
            expect(bot_attribute).to_have_value("preserved bot marker")
            expect(back_to_assess).to_have_attribute("href", return_url)
            expect(page.get_by_role("complementary")).to_contain_text("Story status")
            page.get_by_text("Classification · Not Classified").click()
            expect(page.get_by_role("complementary")).to_contain_text("Classification · Not Classified")
            expect(page.get_by_role("complementary")).to_contain_text("AI assisted actions")
            expect(page.get_by_role("complementary")).to_contain_text("Generate summary & title")
            expect(page.get_by_role("complementary")).to_contain_text("Run sentiment analysis")
            expect(page.get_by_role("complementary")).to_contain_text("Topic classification")
            page.get_by_text("Add a comment", exact=True).click()
            page.get_by_role("textbox", name="Comment text").fill("Unsaved analyst comment")
            for action in ("Generate summary & title", "Generate Tags", "Run sentiment analysis", "Topic classification"):
                with_htmx_wait(page, page.get_by_role("button", name=action, exact=True).click)
                expect(page.locator("#notification-bar")).to_have_count(1)
                expect(page.locator("#notification-message")).to_contain_text(
                    "Tag generation scheduled" if action == "Generate Tags" else "Executing Bot scheduled"
                )
                expect(page.get_by_role("textbox", name="Title", exact=True)).to_have_value(edited_title)
                expect(page.get_by_role("textbox", name="Comment text")).to_have_value("Unsaved analyst comment")
            story_id = seeded_story["id"]
            news_item_id = seeded_story["news_items"][0]["id"]
            response = core_request_client.put(
                f"/assess/news-items/{news_item_id}/tags", json_data=[{"name": "Generated tag", "tag_type": "misc"}]
            )
            assert response.ok
            attributes = core_request_client.json_request("GET", f"/assess/stories/{story_id}")["attributes"]
            attributes = [attribute for attribute in attributes if attribute["key"] != "classification"]
            attributes.append({"key": "classification", "value": "vulnerability"})
            core_request_client.patch(f"/assess/stories/{story_id}", json_data={"summary": "Completed AI summary", "attributes": attributes})
            page.evaluate("document.querySelector('#story-ai-summary').dataset.beforeCompletion = 'true'")
            page.evaluate(
                """storyId => document.dispatchEvent(new CustomEvent('realtime:story.bot.finished', {
                    detail: {data: {stories: {[storyId]: ['SUMMARY_BOT']}}}
                }))""",
                "unrelated-story",
            )
            expect(page.locator("#story-ai-summary")).to_have_attribute("data-before-completion", "true")
            page.locator("#story-ai-summary").fill("Private summary draft " * 600)
            page.get_by_test_id("attribute-value-input").nth(1).fill("Unsaved custom attribute")
            news_card = page.locator(f"#news-item-card-{news_item_id}")
            news_card.get_by_test_id("edit-newsitem-tags").click()
            tag_draft = news_card.get_by_test_id("news-item-tag-name-input").first
            tag_draft.fill("Unsaved tag draft")
            refresh_requests = []

            def record_refresh(request):
                if urlparse(request.url).path == urlparse(page.url).path and request.headers.get("hx-request"):
                    refresh_requests.append(request.url)

            page.on("request", record_refresh)
            for bot_type, selector in (
                ("SENTIMENT_ANALYSIS_BOT", "#story-ai-sentiment"),
                ("CYBERSEC_CLASSIFIER_BOT", "#story-ai-classification"),
                ("NLP_BOT", f"#news-item-tags-{news_item_id}"),
                ("SUMMARY_BOT", "#story-ai-summary"),
            ):
                refresh_requests.clear()
                page.locator(selector).evaluate("element => element.dataset.beforeCompletion = 'true'")
                page.evaluate(
                    """({storyId, botType}) => document.dispatchEvent(new CustomEvent('realtime:story.bot.finished', {
                        detail: {data: {stories: {[storyId]: [botType]}}}
                    }))""",
                    {"storyId": story_id, "botType": bot_type},
                )
                expect(page.locator(selector)).not_to_have_attribute("data-before-completion", "true")
                wait_for_htmx_settled(page)
                assert len(refresh_requests) == 1
                assert parse_qs(urlparse(refresh_requests[0]).query) == {"bot_types": [bot_type]}
                expect(page.get_by_role("textbox", name="Comment text")).to_have_value("Unsaved analyst comment")
                expect(page.get_by_test_id("attribute-value-input").nth(1)).to_have_value("Unsaved custom attribute")
                if bot_type != "SUMMARY_BOT":
                    expect(page.locator("#story-ai-summary")).to_have_value("Private summary draft " * 600)
            page.remove_listener("request", record_refresh)
            expect(tag_draft).to_have_value("Unsaved tag draft")
            expect(news_card.get_by_test_id("news-item-tags")).to_contain_text("Generated tag")
            news_card.get_by_role("button", name="Cancel", exact=True).click()
            news_card.get_by_test_id("edit-newsitem-tags").click()
            expect(tag_draft).to_have_value("Generated tag")
            news_card.get_by_role("button", name="Cancel", exact=True).click()
            expect(page.locator("#story-ai-summary")).to_have_value("Completed AI summary")
            expect(page.locator("#story-ai-classification")).to_contain_text("Vulnerability")
            page.wait_for_function("""() => {
                const key = Array.from(document.querySelectorAll('[data-testid="attribute-key-input"]'))
                    .find(input => input.value === 'classification');
                return key?.parentElement.querySelector('[data-testid="attribute-value-input"]').value === 'vulnerability';
            }""")
            page.get_by_role("link", name="View story", exact=True).click()
            expect(page.get_by_test_id("story-title")).to_contain_text(edited_title)
            comments = page.locator("#comments")
            expect(comments).to_contain_text("Updated analyst comment")
            comments.get_by_role("link", name="View discussion").click()
            expect(page.get_by_role("heading", name=edited_title, exact=True)).to_be_visible()
            page.get_by_role("link", name="← Discussion").click()
            expect(page.get_by_role("link", name="Stories", exact=True)).to_have_attribute("aria-current", "page")
            expect(page.get_by_role("link", name=re.compile(re.escape(edited_title)))).to_contain_text("Updated analyst comment")
            page.go_back()
            page.go_back()
            back_to_assess.click()
            expect(page.get_by_placeholder("Search stories")).to_have_value(target_title)
            expect(story_card()).to_be_visible()
            page.get_by_role("link", name="Dashboard", exact=True).click()
            page.locator("#navbar").get_by_role("link", name="Assess", exact=True).click()
            restore = page.locator('[data-test-id="restore-assess-search"]')
            expect(restore).to_be_visible()
            restore.get_by_role("link", name="Restore last search").click()
            expect(page.get_by_placeholder("Search stories")).to_have_value(target_title)
            expect(story_card()).to_be_visible()
            expect(restore).not_to_be_visible()
            page.get_by_role("link", name="Dashboard", exact=True).click()
            page.locator("#navbar").get_by_role("link", name="Assess", exact=True).click()
            restore.get_by_role("button", name="Dismiss").click()
            page.reload()
            expect(restore).not_to_be_visible()

        def check_story_tags():
            story_id = seeded_story["id"]
            news_item_id = seeded_story["news_items"][0]["id"]
            tags = [{"name": f"assess-tag-{index:02}", "tag_type": "misc"} for index in range(24)]
            tags[0]["name"] = "https://example.invalid/assess-long-tag-" + "url-" * 45
            tags[1]["name"] = "assess-long-tag-" + "long " * 40
            tags[-1]["tag_type"] = "actor"
            response = core_request_client.put(f"/assess/news-items/{news_item_id}/tags", json_data=tags)
            assert response.ok
            page.goto(assess_url)
            tag_search = page.get_by_role("searchbox", name="Search tags", exact=True)
            tag_search.fill("assess-long-tag")
            tag_search.press("ArrowRight")
            suggestions = page.locator("#tag-filter-suggestion-list button")
            expect(suggestions).to_have_count(2)
            for button in suggestions.all():
                expect(button.locator('[data-test-id="tag-suggestion-count"]')).to_have_text("1")
                label = button.locator('[data-test-id="tag-suggestion-name"]')
                assert button.get_attribute("title") == label.inner_text()
                assert label.evaluate("el => el.scrollWidth > el.clientWidth && getComputedStyle(el).textOverflow === 'ellipsis'")
                assert button.evaluate("el => el.scrollWidth <= el.clientWidth")
            first_box, second_box = [button.bounding_box() for button in suggestions.all()]
            assert first_box and second_box and second_box["y"] >= first_box["y"] + first_box["height"]
            tag_search.fill(tags[-2]["name"].upper())
            tag_search.press("ArrowRight")
            suggestion = page.locator("#tag-filter-suggestion-list button").first
            expect(suggestion.locator('[data-test-id="tag-suggestion-name"]')).to_have_text(tags[-2]["name"])
            expect(suggestion.locator('[data-test-id="tag-suggestion-count"]')).to_have_text("1")
            with_htmx_wait(page, suggestion.click)
            expect(page.locator('#selected-tags input[name="tags"]')).to_have_value(tags[-2]["name"])
            page.goto(url_for("assess.assess", tags=[tags[-2]["name"], "actor"], _external=True))
            card = page.locator(f'article[data-story-id="{story_id}"]')
            matches = card.locator("a.badge-primary")
            expect(matches).to_have_text([tags[-2]["name"], tags[-1]["name"]])
            for match in matches.all():
                expect(match).to_be_visible()
            hidden_tag = card.locator("a.badge").filter(has_text=tags[20]["name"])
            expect(hidden_tag).not_to_be_visible()
            toggle_tags = card.get_by_test_id("toggle-story-tags")
            expect(toggle_tags).to_have_text("+12", use_inner_text=True)
            selection_count = self._get_assess_selection_count(page)
            toggle_tags.click()
            expect(hidden_tag).to_be_visible()
            expect(toggle_tags).to_have_attribute("aria-expanded", "true")
            expect(card.get_by_test_id("toggle-summary")).to_have_attribute("aria-expanded", "false")
            assert self._get_assess_selection_count(page) == selection_count
            toggle_tags.click()
            expect(hidden_tag).not_to_be_visible()
            card.get_by_test_id("toggle-summary").click()
            expect(hidden_tag).to_be_visible()
            expect(toggle_tags).not_to_be_visible()
            card.get_by_test_id("toggle-summary").click()
            expect(hidden_tag).not_to_be_visible()
            for match in matches.all():
                expect(match).to_be_visible()

            with_htmx_wait(page, card.get_by_test_id("toggle-important").click)
            expect(matches).to_have_count(2)
            for match in matches.all():
                expect(match).to_be_visible()

            compact = page.get_by_role("checkbox", name="Compact view", exact=True)
            if not compact.is_visible():
                page.get_by_text("View", exact=True).click()
            card.locator('input[name="story_ids"]').check()
            display_url = url_for("assess.display_preferences", _external=True)

            def reject_display(route):
                route.fulfill(
                    status=400,
                    content_type="text/html",
                    body='<section id="notification-bar"><div class="alert alert-error" role="alert">Unable to save display preferences.</div></section>',
                )

            page.route(display_url, reject_display)
            original_compact = compact.is_checked()
            try:
                with page.expect_response(lambda response: response.url == display_url and response.status == 400):
                    compact.set_checked(not original_compact)
                with pytest.raises(AssertionError, match=r"HTMX response error .* for POST .*/assess/display returned 400"):
                    wait_for_htmx_settled(page)
                reset_htmx_state(page)
                expect(card).to_be_visible()
                expect(card.locator('input[name="story_ids"]')).to_be_checked()
                assert compact.is_checked() == original_compact
                assert self._get_assess_selection_count(page) == 1
            finally:
                page.unroute(display_url, reject_display)
            card.locator('input[name="story_ids"]').uncheck()
            with_htmx_wait(page, compact.check)
            for match in matches.all():
                expect(match).to_be_visible()
            if not compact.is_visible():
                page.get_by_text("View", exact=True).click()
            with_htmx_wait(page, compact.uncheck)
            core_request_client.put(f"/assess/news-items/{news_item_id}/tags", json_data=seeded_story["news_items"][0]["tags"])
            page.goto(assess_url)

        def infinite_scroll_all_items(expected_total: int):
            assert expected_total > ASSESS_STORY_PAGE_SIZE
            last_page = (expected_total - 1) // ASSESS_STORY_PAGE_SIZE
            page.goto(url_for("assess.assess", source=seeded_story["news_items"][0]["osint_source_id"], page=last_page, _external=True))
            page.get_by_role("link", name="Dashboard", exact=True).click()
            page.locator("#navbar").get_by_role("link", name="Assess", exact=True).click()
            page.get_by_role("link", name="Restore last search", exact=True).click()

            notice = page.locator('[data-test-id="assess-resume-position"]')
            expect(notice).to_contain_text(f"Starting at result {last_page * ASSESS_STORY_PAGE_SIZE + 1} of {expected_total}.")
            expect(notice).to_contain_text("Earlier results are not loaded.")
            resumed_count, resumed_total = self._get_assess_story_counts(page)
            assert resumed_count == expected_total - last_page * ASSESS_STORY_PAGE_SIZE
            assert resumed_total == expected_total
            expect(page.get_by_test_id("assess_story_count")).to_contain_text("Stories loaded")
            expect(page.get_by_text("End of results.", exact=True)).to_be_visible()
            expect(page.locator("#infinite-scroll-trigger")).to_have_count(0)

            notice.get_by_role("link", name="Start from beginning", exact=True).click()
            expect(notice).to_have_count(0)
            assert parse_qs(urlparse(page.url).query) == parse_qs(urlparse(assess_url).query)

            expect(page.get_by_test_id("assess")).to_be_visible()
            initial_visible_count, initial_total = self._get_assess_story_counts(page)
            assert initial_total == expected_total
            assert initial_visible_count > 0
            final_visible_count = initial_visible_count
            for _ in range(6):
                load_more_button = page.locator("#infinite-scroll-trigger")
                if load_more_button.count() == 0:
                    break
                previous_card_count = page.locator("#story-list article[data-story-id]").count()
                load_more_button.dispatch_event("click")
                page.wait_for_function(
                    "previous => document.querySelectorAll('#story-list article[data-story-id]').length > previous",
                    arg=previous_card_count,
                )
                self.wait_for_htmx_settled(page)
                final_visible_count, final_total = self._get_assess_story_counts(page)
                assert final_total == expected_total
                assert final_visible_count >= initial_visible_count
                if final_visible_count >= expected_total:
                    break

            final_visible_count, final_total = self._get_assess_story_counts(page)
            assert final_total == expected_total
            assert final_visible_count >= expected_total

            expect(page.get_by_text("End of results.", exact=True)).to_be_visible()
            expect(page.locator("#story-pagination")).to_contain_text(re.compile(rf"Showing\s+1\s*-\s*{expected_total}\s+of"))

            last_card = page.locator("#story-list article[data-story-id]").last
            detail_url = last_card.get_by_test_id("open-detail-view").get_attribute("href")
            assert detail_url
            return_url = parse_qs(urlparse(detail_url).query)["assess_url"][0]
            assert parse_qs(urlparse(return_url).query)["page"] == [str(last_page)]
            for action in ("toggle-read", "toggle-important"):
                with_htmx_wait(page, last_card.get_by_test_id(action).click)
                with_htmx_wait(page, last_card.get_by_test_id("story-actions-menu").click)
                for link in ("open-detail-view", "edit-story"):
                    link_url = last_card.get_by_test_id(link).get_attribute("href")
                    assert link_url
                    assert parse_qs(urlparse(link_url).query)["assess_url"] == [return_url]

            expect(page.get_by_test_id("assess_story_selection_count")).to_be_hidden()
            page.get_by_role("button", name="Select loaded stories").click()
            expect(page.get_by_test_id("assess_story_selection_count")).to_contain_text("stories selected")
            selected_count = self._get_assess_selection_count(page)
            assert expected_total <= selected_count <= final_visible_count
            page.get_by_role("button", name="Clear selection Esc").click()
            expect(page.get_by_test_id("assess_story_selection_count")).to_be_hidden()

        total_count = go_to_assess()
        check_story_tags()
        access_story()
        infinite_scroll_all_items(total_count)

        # Keep the primary selection and reuse it in the next clustering action.
        cards = page.locator("#story-list article[data-story-id]")
        primary_id, second_id, third_id = [cards.nth(i).get_attribute("data-story-id") for i in range(3)]
        page.get_by_test_id(f"story-card-{primary_id}").click()
        for secondary_id in (second_id, third_id):
            if secondary_id == third_id:
                page.get_by_test_id(f"story-card-{primary_id}").click()
            page.get_by_test_id(f"story-card-{secondary_id}").click()
            if secondary_id == third_id:
                page.get_by_test_id(f"story-card-{primary_id}").click()
            page.get_by_role("button", name="Cluster").click()
            expect(page.get_by_test_id("story-to-merge")).to_have_count(2)
            expect(page.get_by_test_id("story-to-merge").first).to_have_attribute("data-story-id", primary_id)
            page.get_by_test_id("dialog-story-cluster-submit").click()
            expect(page.get_by_test_id("story-to-merge")).to_have_count(0)
            expect(page.get_by_test_id("assess_story_selection_count")).to_have_text("1 stories selected")
            expect(page.get_by_test_id(f"story-card-{primary_id}")).to_have_attribute("aria-selected", "true")
            expect(page.get_by_test_id(f"story-card-{secondary_id}")).to_have_count(0)

    @pytest.mark.e2e_fast
    def test_collected_article_updates_and_grouping(
        self, non_admin_logged_in_page, forward_console_and_page_errors_non_admin, core_request_client, api_header, fake_source
    ):
        page = non_admin_logged_in_page
        allow_requests_passthru()
        core = core_request_client
        marker = uuid.uuid4().hex
        body = (Path(__file__).parents[3] / "core/tests/test_data/fuzzy_article.txt").read_text()
        caption = f"Diagram {marker}"
        png = (Path(__file__).parent / "testdata/icon.png").read_bytes()
        image = {"source_url": "https://example.invalid/image.png", "data": b64encode(png).decode(), "alt_text": "Original caption"}

        def collect(payload):
            return core.json_request("POST", "/worker/news-items", json_data=[payload], headers=api_header, authenticated=False)

        article = {
            "captured_images": [image],
            "osint_source_id": fake_source,
            "title": f"Collection update {marker}",
            "link": f"https://example.invalid/{marker}",
            "content": body,
        }
        result = collect(article)
        story_id = result["story_ids"][0]
        item_id = result["news_item_ids"][0]
        bot_id = None
        try:
            core.patch(f"/assess/stories/{story_id}", json_data={"read": True})
            corrected = article | {"content": body + " Correction: 100 affected systems."}
            result = collect(corrected)
            assert result["counts"]["updated"] == 1
            assert result["news_item_ids"] == [item_id]
            story = core.json_request("GET", f"/assess/stories/{story_id}")
            assert story["read"] is False
            assert len(story["news_items"]) == 1
            revision = story["revision_count"]
            page.goto(url_for("assess.story_diff", story_id=story_id, from_rev=revision - 1, to_rev=revision, _external=True))
            expect(page.get_by_text(f"News item {item_id}: Content", exact=True)).to_be_visible()
            expect(page.locator("body")).to_contain_text("100 affected systems")

            result = collect(corrected)
            assert result["counts"]["unchanged"] == 1
            assert core.json_request("GET", f"/assess/stories/{story_id}")["revision_count"] == revision
            related = corrected | {"title": "Related coverage", "link": article["link"] + "/related"}
            related["captured_images"] = [image | {"alt_text": "Second caption"}]
            result = collect(related)
            assert result["counts"]["grouped"] == 1
            assert result["story_ids"] == [story_id]
            story = core.json_request("GET", f"/assess/stories/{story_id}")
            image_id = story["news_items"][0]["attachments"][0]["id"]
            page.goto(url_for("assess.story", story_id=story_id, _external=True))
            page.get_by_text("Open image 1", exact=True).first.click()
            expect(page.get_by_alt_text("Original caption")).to_have_js_property("naturalWidth", 16)
            page.get_by_role("button", name="Open all images").click()
            expect(page.get_by_alt_text("Second caption")).to_be_visible()
            page.get_by_role("button", name="Close all images").click()
            expect(page.get_by_alt_text("Original caption")).to_be_hidden()
            expect(page.get_by_alt_text("Second caption")).to_be_hidden()
            page.goto(url_for("assess.story_edit", story_id=story_id, _external=True))
            page.get_by_role("button", name="Open all images").click()
            expect(page.locator("#news-item-order [data-order-item]")).to_have_count(2)
            expect(page.get_by_text("Original caption", exact=True)).to_be_visible()
            expect(page.get_by_text("Second caption", exact=True)).to_be_visible()
            page.get_by_role("textbox", name="Summary").fill("Unsaved draft")
            expect(page.get_by_role("button", name="Regenerate image descriptions")).to_be_enabled()
            bot_id = core.json_request(
                "POST",
                "/config/bots",
                json_data={
                    "name": f"Image caption test {uuid.uuid4()}",
                    "type": "image2text_bot",
                    "enabled": False,
                },
            )["id"]
            stage = {
                "bot_id": bot_id,
                "bot_type": "IMAGE2TEXT_BOT",
                "story_ids": [story_id],
                "result": {"changes": {"image_descriptions": {image_id: caption}}},
            }
            core.json_request(
                "POST",
                "/tasks",
                headers=api_header,
                authenticated=False,
                json_data={
                    "id": str(uuid.uuid4()),
                    "task": f"bot_{bot_id}",
                    "worker_type": "IMAGE2TEXT_BOT",
                    "worker_id": bot_id,
                    "status": "SUCCESS",
                    "result": {
                        "message": "Described one image",
                        "data": {
                            "story_revisions": {story_id: story["revision"]},
                            "bot_stages": [stage],
                            "filter": {"story_id": story_id, "missing_image_description": False},
                            "trigger_dependents": False,
                        },
                    },
                },
            )
            page.evaluate(
                """id => document.dispatchEvent(new CustomEvent('realtime:story.bot.finished', {
                    detail: {data: {stories: {[id]: ['IMAGE2TEXT_BOT']}}}
                }))""",
                story_id,
            )
            expect(page.get_by_text(caption, exact=True)).to_be_visible()
            expect(page.get_by_alt_text(caption)).to_be_visible()
            expect(page.get_by_role("textbox", name="Summary")).to_have_value("Unsaved draft")
            page.goto(url_for("assess.assess", search=caption, _external=True))
            card = page.get_by_test_id(f"story-card-{story_id}")
            expect(card.get_by_text("Images: 2", exact=True)).to_be_visible()
            card.get_by_test_id("toggle-summary").click()
            expect(card.get_by_test_id(f"news-item-title-{story['news_items'][0]['id']}")).to_be_visible()
            expect(card.get_by_role("region", name="Images")).to_have_count(0)
            page.goto(url_for("assess.story_edit", story_id=story_id, _external=True))
            page.get_by_text("Open image 1", exact=True).first.click()
            expect(page.get_by_alt_text(caption)).to_have_js_property("naturalWidth", 16)
        finally:
            if bot_id:
                core.delete(f"/config/bots/{bot_id}", raise_for_status=False)
            core.delete(f"/assess/stories/{story_id}", raise_for_status=False)

    def test_concurrent_grouping(self, core_request_client):
        allow_requests_passthru()
        client = core_request_client
        stories = []
        term = uuid.uuid4().hex
        try:
            for index in range(3):
                result = client.json_request(
                    "POST",
                    "/assess/news-items",
                    json_data={
                        "title": f"Concurrent grouping {index} {uuid.uuid4()}",
                        "content": term if index == 2 else uuid.uuid4().hex,
                        "source": "manual",
                        "osint_source_id": "manual",
                        "link": f"https://example.invalid/{uuid.uuid4()}",
                    },
                )
                stories.append(client.json_request("GET", f"/assess/stories/{result['story_id']}"))
            source = stories[2]
            start = Barrier(2)

            def group(target):
                selection = [{key: s[key] for key in ("id", "revision", "revision_id")} for s in (target, source)]
                start.wait(timeout=10)
                return client.post("/assess/stories/group", json_data={"stories": selection}, raise_for_status=False).status_code

            with ThreadPoolExecutor(max_workers=2) as pool:
                statuses = list(pool.map(group, stories[:2]))
            assert sorted(statuses) == [200, 409]
            winner = stories[statuses.index(200)]
            for target in stories[:2]:
                path = f"/assess/stories/{target['id']}"
                current = client.json_request("GET", path)
                expected = target["news_items"] + (source["news_items"] if target is winner else [])
                assert [item["id"] for item in current["news_items"]] == [item["id"] for item in expected]
                assert current["revision"] == target["revision"] + int(target is winner)
            snapshot = client.json_request("GET", f"/assess/stories/{winner['id']}/revisions/{winner['revision'] + 1}")
            assert snapshot["note"] == "group_stories"
            results = client.json_request("GET", "/assess/stories", params={"search": term})
            assert [story["id"] for story in results["items"]] == [winner["id"]]
        finally:
            for story in stories:
                for item in story["news_items"]:
                    client.delete(f"/assess/news-items/{item['id']}", raise_for_status=False)

    def test_news_item_order(self, non_admin_logged_in_page, forward_console_and_page_errors_non_admin, core_request_client):
        page = non_admin_logged_in_page
        allow_requests_passthru()
        created_ids = []
        try:
            for index in range(2):
                suffix = str(uuid.uuid4())
                result = core_request_client.json_request(
                    "POST",
                    "/assess/news-items",
                    json_data={
                        "title": f"Ordered item {index}",
                        "content": f"Ordering test {suffix}",
                        "source": "manual",
                        "osint_source_id": "manual",
                        "link": f"https://example.invalid/{suffix}",
                    },
                )
                created_ids.append(result["story_id"])
            story_id = created_ids[0]
            page.goto(url_for("assess.cluster_story", story_ids=created_ids, _external=True))
            core_request_client.patch(f"/assess/stories/{created_ids[1]}", json_data={"title": "Changed before grouping"})
            cluster = page.get_by_test_id("dialog-story-cluster-open")
            cluster.click()
            expect(page.locator("#notification-bar")).to_contain_text("Selected stories changed")
            expect(page.get_by_test_id("story-to-merge").last).to_contain_text("Changed before grouping")
            cluster.click()
            expect(page).to_have_url(url_for("assess.story", story_id=story_id, _external=True))
            page.goto(url_for("assess.story_edit", story_id=story_id, _external=True))
            order_panel = page.locator("#news-item-order")
            rows = order_panel.locator("[data-order-item]")
            expect(rows).to_have_count(2)
            original_order = rows.evaluate_all("rows => rows.map(row => row.dataset.orderItem)")
            revision = page.locator("#story-edit-form [name=revision]")
            initial_revision = int(revision.input_value())
            page.get_by_role("textbox", name="Summary").fill("Unsaved analyst draft")
            rows.nth(1).locator("[data-order-handle]").drag_to(rows.nth(0).locator("[data-order-handle]"))
            expect(rows.first).to_have_attribute("data-order-item", original_order[1])
            rows.first.get_by_test_id("edit-newsitem-tags").click()
            rows.first.get_by_test_id("news-item-tag-name-input").fill("ordering")
            with_htmx_wait(page, rows.first.get_by_role("button", name="Save tags").click)
            expect(rows.first.get_by_test_id("news-item-tags")).to_contain_text("ordering")
            order_panel.get_by_test_id("save-news-item-order").click()
            expect(page.locator("#news-item-order-status")).to_have_text("News item order saved")
            expect(page.get_by_role("textbox", name="Summary")).to_have_value("Unsaved analyst draft")
            # Saving tags advanced only the panel. Keep the older story draft on its original revision.
            expect(revision).to_have_value(str(initial_revision))
            page.reload()
            expect(rows.first).to_have_attribute("data-order-item", original_order[1])

            rows.first.get_by_role("button", name="down", exact=False).focus()
            page.keyboard.press("Enter")
            expect(rows.first).to_have_attribute("data-order-item", original_order[0])
            order_panel.get_by_test_id("save-news-item-order").click()
            expect(page.locator("#news-item-order-status")).to_have_text("News item order saved")

            allow_requests_passthru()
            core_request_client.put(
                f"/assess/stories/{story_id}/news-item-order",
                json_data={
                    "news_item_ids": list(reversed(original_order)),
                    "expected_news_item_ids": original_order,
                    "revision": core_request_client.json_request("GET", f"/assess/stories/{story_id}")["revision"],
                },
            )
            rows.first.get_by_role("button", name="down", exact=False).click()
            with page.expect_response(lambda response: response.url.endswith("/news-item-order") and response.status == 409):
                order_panel.get_by_test_id("save-news-item-order").click()
            expect(page.locator("#news-item-order-status")).to_contain_text("News items changed")
            with pytest.raises(AssertionError, match=r"HTMX response error .* for POST .*/news-item-order returned 409"):
                wait_for_htmx_settled(page)
            reset_htmx_state(page)
            order_panel.get_by_role("button", name="Reload news items").click()
            expect(order_panel.get_by_test_id("save-news-item-order")).to_be_disabled()
            expect(rows.first).to_have_attribute("data-order-item", original_order[1])

            expect(revision).to_have_value(str(initial_revision + 3))
            page.reload()
            tlp_override = page.locator('[data-test-id="tlp-select"]')
            expect(tlp_override).to_have_value("")
            for value in ("clear", ""):
                tlp_override.select_option(value)
                with_htmx_wait(page, page.get_by_role("button", name="Save changes", exact=True).click)
                page.reload()
                expect(tlp_override).to_have_value(value)
                saved = core_request_client.json_request("GET", f"/assess/stories/{story_id}")
                assert next(a["value"] for a in saved["attributes"] if a["key"] == "tlp_override") == value

            core_request_client.patch(
                f"/assess/stories/{story_id}",
                json_data={"attributes": [{"key": "rt_id", "value": "123"}]},
            )
            page.reload()
            expect(page.get_by_text("This story is read-only.", exact=True)).to_be_visible()
            expect(page.get_by_role("textbox", name="Summary")).to_be_disabled()
            expect(page.get_by_role("button", name="Save changes", exact=True)).to_be_disabled()
            expect(order_panel.get_by_test_id("save-news-item-order")).to_have_count(0)
            expect(order_panel.get_by_test_id("edit-newsitem-tags")).to_have_count(0)
        finally:
            allow_requests_passthru()
            for created_id in created_ids:
                core_request_client.delete(f"/assess/stories/{created_id}", raise_for_status=False)

    def test_ungroup_last_news_item_of_report_story_requires_confirmation(
        self, non_admin_logged_in_page, forward_console_and_page_errors_non_admin, core_request_client
    ):
        page = non_admin_logged_in_page
        allow_requests_passthru()
        marker = uuid.uuid4().hex
        news_item_ids = []
        report_id = None
        try:
            story_ids = []
            for index in range(2):
                result = core_request_client.json_request(
                    "POST",
                    "/assess/news-items",
                    json_data={
                        "title": f"Ungroup item {index} {marker}",
                        "content": f"Ungroup test {marker}",
                        "source": "manual",
                        "osint_source_id": "manual",
                        "link": f"https://example.invalid/{marker}/{index}",
                    },
                )
                story_ids.append(result["story_id"])
            core_request_client.post("/assess/stories/group", json_data={"stories": reviewed_stories(core_request_client, story_ids)})
            story_id = story_ids[0]
            news_item_ids = [item["id"] for item in core_request_client.json_request("GET", f"/assess/stories/{story_id}")["news_items"]]
            report_title = f"Ungroup report {marker}"
            report_type_id = core_request_client.json_request("GET", "/analyze/report-types")["items"][0]["id"]
            report_id = core_request_client.json_request(
                "POST",
                "/analyze/report-items",
                json_data={"title": report_title, "report_item_type_id": report_type_id, "stories": [story_id]},
            )["id"]

            page.goto(url_for("assess.story", story_id=story_id, _external=True))
            expect(page.get_by_test_id(f"ungroup-newsitem-{news_item_ids[1]}")).to_be_visible()
            selection = reviewed_stories(core_request_client, [story_id])
            core_request_client.put(
                "/assess/news-items/ungroup", json_data={"stories": selection, "expected_owners": {news_item_ids[0]: story_id}}
            )
            with page.expect_response(lambda response: "/ungroup/" in response.url and response.status == 409):
                page.get_by_test_id(f"ungroup-newsitem-{news_item_ids[1]}").click()
            with pytest.raises(AssertionError, match=r"HTMX response error .* returned 409"):
                wait_for_htmx_settled(page)
            reset_htmx_state(page)
            expect(page.locator("#ungroup_confirm_dialog")).to_have_count(0)
            page.reload()

            ungroup_posts = []
            page.on(
                "request",
                lambda request: ungroup_posts.append(request.url) if request.method == "POST" and "/ungroup/" in request.url else None,
            )
            dialog = page.locator("#ungroup_confirm_dialog")
            for confirm in (False, True):
                ungroup_button = page.get_by_test_id(f"ungroup-newsitem-{news_item_ids[1]}")
                if confirm:
                    with_htmx_wait(page, ungroup_button.click)
                else:
                    # A double click must send one request and open one confirmation dialog.
                    with_htmx_wait(page, ungroup_button.dblclick)
                    assert len(ungroup_posts) == 1, ungroup_posts
                    expect(dialog).to_have_count(1)
                expect(dialog.locator('[data-test-id="affected-reports"]')).to_have_text(report_title)
                if not confirm:
                    dialog.locator('[data-test-id="ungroup-cancel"]').click()
                    expect(dialog).to_have_count(0)
                    report = core_request_client.json_request("GET", f"/analyze/report-items/{report_id}")
                    assert report["stories"] == [story_id]
            ungroup_url = url_for("assess.ungroup", story_id=story_id, _external=True)
            page.route(
                ungroup_url,
                lambda route: route.fulfill(
                    status=403,
                    content_type="text/html",
                    body='<section id="notification-bar"><div role="alert">User is not allowed to update report</div></section>',
                ),
                times=1,
            )
            confirm_button = dialog.locator('[data-test-id="ungroup-confirm"]')
            with page.expect_response(lambda response: response.url == ungroup_url and response.status == 403):
                confirm_button.click()
            with pytest.raises(AssertionError, match=r"HTMX response error .* for POST .*/ungroup/.* returned 403"):
                wait_for_htmx_settled(page)
            reset_htmx_state(page)
            expect(dialog).to_be_visible()
            expect(confirm_button).to_be_enabled()
            report = core_request_client.json_request("GET", f"/analyze/report-items/{report_id}")
            assert report["stories"] == [story_id]
            ungroup_posts.clear()
            with page.expect_navigation(url=re.compile(r"/assess(\?|$)")):
                dialog.locator('[data-test-id="ungroup-confirm"]').dblclick()
            assert len(ungroup_posts) == 1, ungroup_posts
            expect(page.locator("#notification-message")).to_contain_text("Successfully ungrouped")

            report = core_request_client.json_request("GET", f"/analyze/report-items/{report_id}")
            assert report["stories"] == []
            assert core_request_client.get(f"/assess/stories/{story_id}", raise_for_status=False).status_code == 404
        finally:
            allow_requests_passthru()
            if report_id:
                core_request_client.delete(f"/analyze/report-items/{report_id}", raise_for_status=False)
            for news_item_id in news_item_ids:
                core_request_client.delete(f"/assess/news-items/{news_item_id}", raise_for_status=False)

    def test_delete_news_item_is_disabled_while_request_is_pending(
        self, non_admin_logged_in_page, forward_console_and_page_errors_non_admin, core_request_client
    ):
        page = non_admin_logged_in_page
        allow_requests_passthru()
        marker = uuid.uuid4().hex
        news_item_ids = []
        try:
            story_ids = [
                core_request_client.json_request(
                    "POST",
                    "/assess/news-items",
                    json_data={
                        "title": f"Delete item {index} {marker}",
                        "content": f"Delete test {marker}",
                        "source": "manual",
                        "osint_source_id": "manual",
                        "link": f"https://example.invalid/{marker}/{index}",
                    },
                )["story_id"]
                for index in range(2)
            ]
            core_request_client.post("/assess/stories/group", json_data={"stories": reviewed_stories(core_request_client, story_ids)})
            story_id = story_ids[0]
            news_item_ids = [item["id"] for item in core_request_client.json_request("GET", f"/assess/stories/{story_id}")["news_items"]]
            page.goto(url_for("assess.story", story_id=story_id, _external=True))
            delete_button = page.get_by_test_id(f"delete-newsitem-{news_item_ids[1]}")

            delete_button.click()
            page.locator(".swal2-cancel").click()
            expect(page.locator(".swal2-container")).to_have_count(0)
            expect(delete_button).to_be_enabled()

            # Hold the first DELETE so the second click lands while it is pending; answer any later DELETE without a swap.
            delete_requests = []
            held_routes = []

            def hold_first_delete(route):
                delete_requests.append(route.request.url)
                if len(delete_requests) == 1:
                    held_routes.append(route)
                else:
                    route.fulfill(status=204)

            delete_url = url_for("assess.delete_news_item", news_item_id=news_item_ids[1], _external=True)
            page.route(re.compile(rf"^{re.escape(delete_url)}(\?.*)?$"), hold_first_delete)
            # Without protection the queued click falls back to the native confirm, which Playwright would otherwise dismiss.
            native_dialogs = []
            page.on("dialog", lambda dialog: (native_dialogs.append(dialog.message), dialog.accept()))
            delete_button.click()
            with page.expect_request(lambda request: request.method == "DELETE"):
                page.locator(".swal2-confirm").click()
            expect(page.locator(".swal2-container")).to_have_count(0)
            delete_button.click(force=True)
            assert held_routes, delete_requests
            held_routes[0].continue_()
            wait_for_htmx_settled(page)

            assert len(delete_requests) == 1, delete_requests
            assert native_dialogs == []
            expect(delete_button).to_have_count(0)
            assert [item["id"] for item in core_request_client.json_request("GET", f"/assess/stories/{story_id}")["news_items"]] == [
                news_item_ids[0]
            ]
        finally:
            allow_requests_passthru()
            for news_item_id in news_item_ids:
                core_request_client.delete(f"/assess/news-items/{news_item_id}", raise_for_status=False)

    def test_story_detail_truncates_long_news_item_content(
        self, non_admin_logged_in_page, forward_console_and_page_errors_non_admin, core_request_client
    ):
        page = non_admin_logged_in_page
        allow_requests_passthru()
        marker = uuid.uuid4().hex
        prefix = "word " * 1000
        assert len(prefix) == 5000
        suffix = f"distinctive suffix {marker}"
        titles = [f"Preview cap item {index} {marker}" for index in range(2)]
        story_ids = []
        try:
            for index, (title, content) in enumerate(zip(titles, (prefix, prefix + suffix), strict=True)):
                result = core_request_client.json_request(
                    "POST",
                    "/assess/news-items",
                    json_data={
                        "title": title,
                        "content": content,
                        "source": "manual",
                        "osint_source_id": "manual",
                        "link": f"https://example.invalid/{marker}/{index}",
                    },
                )
                story_ids.append(result["story_id"])
            core_request_client.post("/assess/stories/group", json_data={"stories": reviewed_stories(core_request_client, story_ids)})
            story_id = story_ids[0]
            story = core_request_client.json_request("GET", f"/assess/stories/{story_id}")
            item_ids = {item["title"]: item["id"] for item in story["news_items"]}

            page.goto(url_for("assess.story", story_id=story_id, _external=True))
            cap_card = page.locator(f"#news-item-card-{item_ids[titles[0]]}")
            long_card = page.locator(f"#news-item-card-{item_ids[titles[1]]}")
            cap_paragraph = cap_card.locator("p.highlight")
            long_paragraph = long_card.locator("p.highlight")
            toggle = long_card.get_by_test_id("news-item-content-toggle")

            expect(cap_paragraph).to_have_text(prefix)
            expect(cap_card.get_by_role("button", name=re.compile(r"Show (?:more|less)"))).to_have_count(0)
            expect(long_paragraph).to_have_text(prefix + "…", use_inner_text=True)
            assert long_paragraph.inner_text() == prefix + "…"
            expect(toggle).to_have_attribute("aria-expanded", "false")

            toggle.click()
            expect(toggle).to_have_text("Show less")
            expect(toggle).to_have_attribute("aria-expanded", "true")
            expect(long_paragraph).to_have_text(prefix + suffix, use_inner_text=True)
            assert long_paragraph.inner_text() == prefix + suffix

            toggle.click()
            expect(toggle).to_have_text("Show more")
            expect(toggle).to_have_attribute("aria-expanded", "false")
            expect(long_paragraph).to_have_text(prefix + "…", use_inner_text=True)
            assert long_paragraph.inner_text() == prefix + "…"
        finally:
            for story_id in story_ids:
                core_request_client.delete(f"/assess/stories/{story_id}", raise_for_status=False)

    @pytest.mark.e2e_fast
    def test_story_export(
        self,
        non_admin_logged_in_page: Page,
        forward_console_and_page_errors_non_admin,
        pre_seed_stories,
        news_items_list: list[dict],
    ):
        page = non_admin_logged_in_page
        expected_story = news_items_list[0]
        expected_title = expected_story["title"]
        possible_story_titles = {expected_title, f"{expected_title} edited title"}
        expected_news_item_title = expected_story["title"]

        page.goto(url_for("assess.assess", search=expected_title, _external=True))
        expect(page.get_by_test_id("assess")).to_be_visible()

        story = page.locator("article", has=page.get_by_test_id("story-title").filter(has_text=expected_title)).first
        expect(story).to_be_visible()
        story_title = story.get_by_test_id("story-title").inner_text()
        assert story_title in possible_story_titles
        story_id = story.get_attribute("data-story-id")
        assert story_id, "Expected story card to expose a story id"

        story = page.locator(f'article[data-story-id="{story_id}"]')

        actions_menu = story.get_by_test_id("story-actions-menu")
        share_story = story.get_by_test_id("share-story")
        actions_menu.focus()
        expect(actions_menu).to_be_focused()
        with_htmx_wait(page, lambda: actions_menu.press("Enter"))
        expect(share_story).to_be_visible()
        with_htmx_wait(page, share_story.click)

        dialog = page.locator("#share_story_to_connector_dialog")
        expect(dialog).to_be_visible()
        expect(dialog.get_by_role("link", name="Export to JSON")).to_be_visible()

        with page.expect_download() as download_info:
            dialog.get_by_role("link", name="Export to JSON").click()

        download = download_info.value
        assert download.suggested_filename.startswith("stories_export_")
        assert download.suggested_filename.endswith(".json")

        download_path = download.path()
        with open(download_path, "r", encoding="utf-8") as f:
            downloaded_content = json.load(f)

        assert downloaded_content["total_count"] == 1
        assert len(downloaded_content["items"]) == 1
        exported_story = downloaded_content["items"][0]
        assert exported_story["title"] in possible_story_titles
        assert len(exported_story["news_items"]) >= 1
        assert exported_story["news_items"][0]["title"] == expected_news_item_title
        assert "attributes" in exported_story
        assert any(attribute["key"] == "TLP" for attribute in exported_story["attributes"])
        assert not {"detail_view", "in_reports_count", "news_item_order", "can_edit"} & exported_story.keys()

    def test_user_analyze(
        self,
        non_admin_logged_in_page: Page,
        forward_console_and_page_errors_non_admin,
        pre_seed_report_stories,
        pre_seed_report_type_all_attribute_types_optional,
        pre_seed_report_type_all_attribute_types_required,
    ):
        page = non_admin_logged_in_page
        report_story_one, report_story_two = pre_seed_report_stories
        story_search_term = " ".join(report_story_one["title"].split()[:2])
        story_search_term_lower = story_search_term.lower()
        report_story_two_primary_link = report_story_two["news_items"][0]["link"]
        report_uuid = ""

        def go_to_analyze():
            page.goto(url_for("analyze.analyze", _external=True))
            expect(page.get_by_test_id("analyze")).to_be_visible()
            self.capture_screenshot(page, "./tests/playwright/screenshots/user_analyze.png")

        def open_assess_filtered(search_term: str):
            page.goto(url_for("assess.assess", _external=True, search=search_term))
            expect(page.get_by_test_id("assess")).to_be_visible(timeout=30000)
            expect(page.get_by_test_id("assess_story_count")).to_be_visible(timeout=30000)
            expect(page.get_by_placeholder("Search stories")).to_have_value(search_term, timeout=30000)

        def select_report_stories_from_assess(search_term: str):
            open_assess_filtered(search_term)

            first_story = page.get_by_test_id(f"story-card-{report_story_one['id']}")
            second_story = page.get_by_test_id(f"story-card-{report_story_two['id']}")
            expect(first_story).to_be_visible()
            expect(second_story).to_be_visible()

            first_story.click()
            expect(page.get_by_test_id("assess_story_selection_count")).to_contain_text("stories selected")
            assert self._get_assess_selection_count(page) == 1

            second_story.click()
            expect(page.get_by_test_id("assess_story_selection_count")).to_contain_text("stories selected")
            assert self._get_assess_selection_count(page) == 2
            expect(page.get_by_role("button", name="Cluster")).to_be_visible()

        def check_report_type_required():
            report_type = page.get_by_test_id("report-type-select")
            expect(report_type).to_have_attribute("required", "")
            page.get_by_test_id("save-report").click()
            expect(report_type).to_be_focused()
            assert report_type.evaluate("select => select.validity.valueMissing")
            expect(page.get_by_role("heading", name="Create Report")).to_be_visible()

        def check_report_panels():
            page.get_by_test_id("new-report-button").click()
            expect(page.get_by_role("heading", name="Create Report")).to_be_visible()
            page.get_by_role("textbox", name="Title").fill("test title")
            check_report_type_required()
            page.get_by_test_id("report-type-select").select_option(label=self.CERT_REPORT_TYPE_LABEL)
            page.get_by_test_id("save-report").click()
            expect(page.get_by_label("Report status")).to_have_value("false")
            expect(page.get_by_role("region", name="news")).to_be_visible()
            expect(page.get_by_role("region", name="vulnerabilities")).to_be_visible()
            page.get_by_placeholder("Date").fill("today")
            page.get_by_placeholder("Timeframe").fill("last week")
            page.get_by_placeholder("Handler", exact=True).fill("me")
            page.get_by_placeholder("CO-Handler").fill("you")
            page.get_by_test_id("save-report").click()
            dismiss_notifications(page)
            revision = page.locator('#report_form [name="revision"]').input_value()
            page.get_by_placeholder("Date").fill("yesterday")
            page.get_by_label("Report status").select_option("true")
            page.get_by_role("button", name="Stories", exact=True).click()
            page.get_by_role("button", name="Product & Preview", exact=True).click()
            expect(page.get_by_role("complementary", name="Product preview")).to_be_visible()
            page.get_by_role("button", name="Close preview").click()
            expect(page.get_by_placeholder("Date")).to_have_value("yesterday")
            expect(page.get_by_label("Report status")).to_have_value("true")
            expect(page.locator('#report_form [name="revision"]')).to_have_value(revision)
            expect(page.get_by_text("Unsaved changes", exact=True)).to_be_visible()
            page.once("dialog", lambda dialog: dialog.accept())
            page.reload()
            expect(page.get_by_placeholder("Date")).to_have_value("today")
            expect(page.get_by_label("Report status")).to_have_value("false")

        def delete_test_report():
            page.get_by_role("link", name="Analyze", exact=True).click()
            item_id = self.get_table_row_id_by_link_text(page, "report-table", "test title")
            delete_button_test_id = f"action-delete-{item_id}"
            self.delete_table_row(page, delete_button_test_id)

        def create_report():
            select_report_stories_from_assess(story_search_term)
            page.get_by_role("button", name="Add to Report").click()
            page.get_by_test_id("new-report-button-dialog").click()
            page.get_by_role("textbox", name="Title").fill("Unsaved report from Assess")
            selected_stories = page.locator('#report_form input[name="stories[]"]')
            story_ids = selected_stories.evaluate_all("inputs => inputs.map(input => input.value)")
            assert set(story_ids) == {report_story_one["id"], report_story_two["id"]}
            check_report_type_required()
            expect(page.get_by_role("textbox", name="Title")).to_have_value("Unsaved report from Assess")
            assert selected_stories.evaluate_all("inputs => inputs.map(input => input.value)") == story_ids
            page.get_by_test_id("report-type-select").select_option(label=self.CERT_REPORT_TYPE_LABEL)
            page.get_by_role("button", name="Close stories").click()
            assert selected_stories.evaluate_all("inputs => inputs.map(input => input.value)") == story_ids
            page.get_by_test_id("save-report").click()
            expect(page.get_by_label("Report status")).to_be_visible()
            page.reload()
            assert set(selected_stories.evaluate_all("inputs => inputs.map(input => input.value)")) == set(story_ids)
            page.get_by_test_id("remove-all-stories").click()
            expect(selected_stories).to_have_count(2)
            page.get_by_role("dialog").get_by_role("button", name="Remove all").click()
            expect(selected_stories).to_have_count(1)
            expect(selected_stories).to_have_value("")
            expect(page.get_by_text("Unsaved changes", exact=True)).to_be_visible()
            page.once("dialog", lambda dialog: dialog.accept())
            page.reload()
            expect(selected_stories).to_have_count(2)
            page.get_by_role("link", name="Analyze", exact=True).click()
            item_id = self.get_table_row_id_by_link_text(page, "report-table", "Unsaved report from Assess")
            self.delete_table_row(page, f"action-delete-{item_id}")
            new_report_button = page.get_by_role("link", name="New Report")
            expect(new_report_button).to_be_visible()
            new_report_button.click()
            page.get_by_role("textbox", name="Title").fill("Test report")
            page.get_by_test_id("report-type-select").select_option(label=self.CERT_REPORT_TYPE_LABEL)
            expect(page.locator("#report_form")).to_contain_text("Attributes will be generated after the report item has been created.")
            page.get_by_test_id("save-report").click()
            expect(page.get_by_label("Report status")).to_be_visible()
            dismiss_notifications(page)
            page.get_by_placeholder("Date").fill("1.1.2000")
            page.get_by_placeholder("Timeframe").fill("January")
            page.get_by_placeholder("Handler", exact=True).fill("Kluger")
            page.get_by_placeholder("CO-Handler").fill("Mensch")
            page.get_by_test_id("save-report").click()
            report_uuid = urlparse(page.url).path.split("/")[-1]
            dismiss_notifications(page)
            return report_uuid

        def check_report_list_filters():
            filter_prefix = f"filter-report-{uuid.uuid4().hex[:8]}"
            completed_title = f"{filter_prefix}-complete"
            incomplete_title = f"{filter_prefix}-incomplete"

            def delete_filtered_report(title: str):
                item_id = self.get_table_row_id_by_link_text(page, "report-table", title)
                self.delete_table_row(page, f"action-delete-{item_id}")
                dismiss_notifications(page)

                page.get_by_role("link", name="Analyze", exact=True).click()
                refreshed_search = page.get_by_test_id("report-search-input")
                refreshed_search.fill(filter_prefix)
                expect(page).to_have_url(re.compile(rf"search={filter_prefix}"))
                expect(page.get_by_test_id("report-table").get_by_role("link", name=title, exact=True)).not_to_be_visible()

            def create_filter_report(title: str, report_type_label: str, completed: bool = False):
                page.get_by_role("link", name="Analyze", exact=True).click()
                page.get_by_test_id("new-report-button").click()
                expect(page.get_by_role("heading", name="Create Report")).to_be_visible()
                page.get_by_role("textbox", name="Title").fill(title)
                page.get_by_test_id("report-type-select").select_option(label=report_type_label)
                page.get_by_test_id("save-report").click()
                dismiss_notifications(page)
                if completed:
                    page.get_by_label("Report status").select_option("true")
                    page.get_by_test_id("save-report").click()
                    expect(page.get_by_label("Report status")).to_have_value("true")
                    dismiss_notifications(page)

            create_filter_report(completed_title, self.CERT_REPORT_TYPE_LABEL, completed=True)
            create_filter_report(incomplete_title, self.ALL_ATTRIBUTE_REPORT_TYPE_LABEL)

            page.get_by_role("link", name="Analyze", exact=True).click()
            search_input = page.get_by_test_id("report-search-input")
            completed_filter = page.get_by_test_id("report-completed-filter")
            report_type_filter = page.get_by_test_id("report-type-filter")
            reset_button = page.get_by_test_id("reset-report-filters")

            search_input.fill(filter_prefix)
            self.wait_for_htmx_settled(page)
            expect(page).to_have_url(re.compile(rf"search={filter_prefix}"))
            expect(page.get_by_test_id("report-table").get_by_role("link", name=completed_title, exact=True)).to_be_visible()
            expect(page.get_by_test_id("report-table").get_by_role("link", name=incomplete_title, exact=True)).to_be_visible()

            with_htmx_wait(page, lambda: completed_filter.select_option("false"))
            expect(page).to_have_url(
                re.compile(rf"/analyze.*search={filter_prefix}.*completed=false|/analyze.*completed=false.*search={filter_prefix}")
            )
            expect(page.get_by_test_id("report-table").get_by_role("link", name=incomplete_title, exact=True)).to_be_visible()
            expect(page.get_by_test_id("report-table").get_by_role("link", name=completed_title, exact=True)).not_to_be_visible()

            with_htmx_wait(page, lambda: completed_filter.select_option("true"))
            expect(page.get_by_test_id("report-table").get_by_role("link", name=completed_title, exact=True)).to_be_visible()
            expect(page.get_by_test_id("report-table").get_by_role("link", name=incomplete_title, exact=True)).not_to_be_visible()

            with_htmx_wait(page, lambda: completed_filter.select_option(""))
            expect(page).to_have_url(re.compile(r"completed="))
            expect(page).to_have_url(re.compile(r"report_item_type_id="))
            report_type_filter = page.get_by_test_id("report-type-filter")
            expect(report_type_filter).to_have_value("")
            all_attribute_report_type_value = report_type_filter.evaluate(
                """(select, label) => {
                    const option = Array.from(select.options).find((item) => item.text.trim() === label);
                    return option ? option.value : null;
                }""",
                self.ALL_ATTRIBUTE_REPORT_TYPE_LABEL,
            )
            assert all_attribute_report_type_value is not None
            with_htmx_wait(page, lambda: report_type_filter.select_option(label=self.ALL_ATTRIBUTE_REPORT_TYPE_LABEL))
            expect(page).to_have_url(re.compile(rf"report_item_type_id={all_attribute_report_type_value}"))
            expect(page.get_by_test_id("report-table").get_by_role("link", name=incomplete_title, exact=True)).to_be_visible()
            expect(page.get_by_test_id("report-table").get_by_role("link", name=completed_title, exact=True)).not_to_be_visible()

            with_htmx_wait(page, lambda: reset_button.click())
            expect(search_input).to_have_value("")
            expect(completed_filter).to_have_value("")
            expect(report_type_filter).to_have_value("")
            expect(page).not_to_have_url(re.compile(r"(search=|completed=|report_item_type_id=)"))

            search_input.fill(filter_prefix)
            self.wait_for_htmx_settled(page)
            expect(page).to_have_url(re.compile(rf"search={filter_prefix}"))
            expect(page.get_by_test_id("report-table").get_by_role("link", name=completed_title, exact=True)).to_be_visible()
            expect(page.get_by_test_id("report-table").get_by_role("link", name=incomplete_title, exact=True)).to_be_visible()
            delete_filtered_report(completed_title)
            delete_filtered_report(incomplete_title)

        def add_stories_to_report():
            select_report_stories_from_assess(story_search_term)
            page.get_by_role("button", name="Add to Report").click()
            search = page.get_by_role("searchbox", name="Search reports")
            search.fill("no matching report")
            expect(page.get_by_text("No reports found.")).to_be_visible()
            search.fill("Test report")
            picker = page.get_by_test_id("select-report-input")
            expect(picker).to_have_value("")
            picker.select_option(value=report_uuid)
            page.locator("#share_story_to_report_dialog").get_by_role("button", name="Add to report").click()
            expect(page.get_by_text("In Reports").nth(1)).to_be_visible()
            expect(page.get_by_text("In Reports").nth(2)).to_be_visible()

        def verify_report_actions(report_uuid: str):
            def test_report_item_view():
                page.get_by_role("link", name="Analyze", exact=True).click()
                page.get_by_role("link", name="Test report").click()
                expect(page.get_by_test_id("report-stories").get_by_text("test summary", exact=True)).to_be_visible()

            def organize_stories():
                news = page.get_by_role("region", name="news")
                vulns = page.get_by_role("region", name="vulnerabilities")
                first, second = report_story_one["title"], report_story_two["title"]
                actions = page.get_by_role("dialog")
                pool = page.get_by_test_id("report-stories")
                revision = page.locator('#report_form [name="revision"]').input_value()
                pool.get_by_role("article").filter(has_text=first).locator("[data-handle]").drag_to(news.locator("[data-drop]"))
                expect(news.get_by_role("link", name=first)).to_be_visible()
                news.get_by_role("button", name="Add").click()
                actions.get_by_role("button", name="Add", exact=True).click()
                news.get_by_role("button", name=f"Actions for {second}").click()
                actions.get_by_role("button", name="Move up").click()
                expect(news.locator("[data-title]")).to_have_text([second, first])
                news.get_by_role("button", name=f"Actions for {first}").click()
                actions.get_by_role("button", name="Move to field").click()
                expect(news.get_by_role("article")).to_have_count(1)
                vulns.get_by_role("button", name=f"Actions for {first}").click()
                actions.get_by_role("button", name="Also add to…").click()
                expect(news.locator("[data-title]")).to_have_text([second, first])
                expect(news.get_by_role("button", name="Add")).to_be_disabled()
                expect(page.locator('#report_form [name="revision"]')).to_have_value(revision)
                page.get_by_test_id("save-report").click()
                page.reload()
                expect(news.locator("[data-title]")).to_have_text([second, first])
                expect(vulns.locator("[data-title]")).to_have_text([first])
                news.get_by_role("button", name=f"Actions for {second}").click()
                actions.get_by_role("button", name="Remove from field").click()
                expect(news.locator("[data-title]")).to_have_text([first])
                expect(pool.get_by_role("link", name=second)).to_be_visible()
                news.get_by_role("button", name=f"Actions for {first}").click()
                actions.get_by_role("button", name="Remove from report").click()
                expect(page.locator("[data-drop] article")).to_have_count(0)
                expect(page.get_by_text("Unsaved changes", exact=True)).to_be_visible()
                page.get_by_test_id("save-report").click()
                expect(page.locator("[data-drop] article")).to_have_count(0)

            def test_story_in_report_assess_view():
                page.get_by_role("link", name="Assess").click()
                page.get_by_placeholder("Search stories").fill(story_search_term_lower)
                page.get_by_placeholder("Search stories").press("Enter")
                expect(page.get_by_test_id("assess").get_by_text("In Reports")).to_be_visible()  # only one should be in a report now

            def test_create_product_from_report():
                page.get_by_role("link", name="Analyze", exact=True).click()
                page.get_by_test_id(f"action-edit-{report_uuid}").click()
                page.get_by_test_id("report-publish-button").click()
                expect(page.get_by_role("complementary", name="Product preview")).to_be_visible()
                page.get_by_test_id("report-new-product-button").click()
                expect(page.get_by_role("heading", name="Create Product")).to_be_visible()
                expect(page.get_by_text("Create Product").first).to_be_visible()

            def test_clone_and_delete_report():
                page.get_by_role("link", name="Analyze", exact=True).click()
                report_links = page.get_by_test_id("report-table").get_by_role("link", name=re.compile(r"^Test report"))
                existing_report_count = report_links.count()
                existing_report_hrefs = {
                    href for href in report_links.evaluate_all("(links) => links.map((link) => link.getAttribute('href')).filter(Boolean)")
                }
                page.get_by_test_id(f"action-clone-report-{report_uuid}").click()
                expect(report_links).to_have_count(existing_report_count + 1)
                expect(page.locator("#report")).to_have_count(1)
                expect(page.locator("#report-table-container")).to_have_count(1)
                current_hrefs = report_links.evaluate_all("(links) => links.map((link) => link.getAttribute('href')).filter(Boolean)")
                new_hrefs = [href for href in current_hrefs if href not in existing_report_hrefs]
                assert len(new_hrefs) == 1
                clone_report_href = new_hrefs[0]
                cloned_report_uuid = clone_report_href.split("/")[-1]
                assert self.is_uuid7(cloned_report_uuid), f"Expected a valid UUIDv7, got {cloned_report_uuid}"
                cloned_report = page.get_by_test_id("report-table").locator(f'a[href="{clone_report_href}"]').first
                cloned_report_title = cloned_report.inner_text().strip()
                item_id = self.get_table_row_id_by_link_text(page, "report-table", cloned_report_title)
                delete_button_test_id = f"action-delete-{item_id}"
                self.delete_table_row(page, delete_button_test_id)
                expect(page.locator("#report")).to_have_count(1)
                expect(page.locator("#report-table-container")).to_have_count(1)
                page.get_by_role("link", name="Test report").click()
                expect(page.get_by_test_id("report-stories").get_by_role("link", name=report_story_two["title"])).to_be_visible()
                expect(page.get_by_test_id(f"story-link-{report_story_two['id']}")).to_contain_text(report_story_two_primary_link)
                report_uuid_2 = urlparse(page.url).path.split("/")[-1]
                return report_uuid_2

            def cleanup_reports(report_uuid_2: str):
                page.get_by_role("link", name="Analyze", exact=True).click()
                report_row = (
                    page.get_by_test_id("report-table")
                    .locator("tbody tr")
                    .filter(has=page.get_by_role("link", name="Test report", exact=True))
                )
                report_row.get_by_role("checkbox").check()
                page.get_by_test_id("delete-report-button").click()
                with_htmx_wait(page, lambda: page.locator(".swal2-confirm").click())
                expect(report_row).to_have_count(0)
                expect(page.locator("#report")).to_have_count(1)
                expect(page.locator("#report-table-container")).to_have_count(1)

            test_report_item_view()
            organize_stories()
            test_story_in_report_assess_view()
            test_create_product_from_report()
            report_uuid_2 = test_clone_and_delete_report()
            cleanup_reports(report_uuid_2)

        def check_various_report_type_fields():
            def create_new_report():
                page.get_by_test_id("new-report-button").click()
                expect(page.get_by_role("heading", name="Create Report")).to_be_visible()
                page.get_by_role("textbox", name="Title").fill("all attr report")
                page.get_by_test_id("report-type-select").select_option(label=self.ALL_ATTRIBUTE_REPORT_TYPE_LABEL)
                page.get_by_test_id("save-report").click()
                expect(page.get_by_label("Report status")).to_be_visible()
                dismiss_notifications(page)

                expect(page.get_by_role("region", name="Related Story")).to_be_visible()
                expect(page.get_by_placeholder("STRING field")).to_be_visible()
                expect(page.get_by_placeholder("NUMBER field")).to_be_visible()
                expect(page.get_by_role("group", name="Boolean")).to_be_visible()
                expect(page.get_by_role("group", name="Confidentiality (Radio)")).to_be_visible()
                expect(page.get_by_text("Impact (Enum)")).to_be_visible()
                expect(page.get_by_role("heading", name="Narrative and Timing")).to_be_visible()
                expect(page.get_by_placeholder("TEXT field", exact=True)).to_be_visible()
                expect(page.get_by_placeholder("RICH_TEXT field")).to_be_visible()
                expect(page.get_by_role("textbox", name="Date", exact=True)).to_be_visible()
                expect(page.get_by_role("textbox", name="Time", exact=True)).to_be_visible()
                expect(page.get_by_role("textbox", name="Date Time")).to_be_visible()
                expect(page.get_by_role("textbox", name="Date", exact=True)).to_have_attribute("type", "date")
                expect(page.get_by_role("textbox", name="Time", exact=True)).to_have_attribute("type", "time")
                expect(page.get_by_role("textbox", name="Date Time")).to_have_attribute("type", "datetime-local")
                expect(page.get_by_label("TLP Level")).to_be_visible()
                expect(page.get_by_role("heading", name="Technical References and")).to_be_visible()
                expect(page.get_by_text('Unsupported attribute type "')).to_be_visible()
                expect(page.get_by_text("Attachment editing is not yet")).to_be_visible()
                expect(page.get_by_label("CPE Select an option")).to_be_visible()
                expect(page.get_by_placeholder("CVE field")).to_be_visible()
                expect(page.get_by_placeholder("CVSS field")).to_be_visible()
                page.get_by_test_id("save-report").click()
                expect(page.get_by_test_id("save-report")).to_be_visible()
                dismiss_notifications(page)

            def add_stories_to_new_report():
                select_report_stories_from_assess(story_search_term)
                page.get_by_role("button", name="Add to Report").click()
                page.get_by_test_id("select-report-input").select_option(label=f"all attr report — {self.ALL_ATTRIBUTE_REPORT_TYPE_LABEL}")
                page.locator("#share_story_to_report_dialog").get_by_role("button", name="Add to report").click()

            def set_report_fields():
                boolean_attribute = page.get_by_test_id("report-boolean-attribute-checkbox")
                page.get_by_role("link", name="Analyze", exact=True).click()
                expect(page.get_by_role("row", name="all attr report")).to_be_visible()

                page.get_by_role("link", name="all attr report").click()
                related = page.get_by_role("region", name="Related Story")
                for story in pre_seed_report_stories:
                    related.get_by_role("button", name="Add").click()
                    page.get_by_role("dialog").get_by_role("combobox").select_option(value=story["id"])
                    page.get_by_role("dialog").get_by_role("button", name="Add", exact=True).click()
                    expect(related.get_by_role("link", name=story["title"], exact=True)).to_be_visible()

                page.get_by_placeholder("STRING field").click()
                page.get_by_placeholder("STRING field").fill("string")
                page.get_by_placeholder("NUMBER field").click()
                page.get_by_placeholder("NUMBER field").fill("111")
                expect(boolean_attribute).to_be_visible()
                boolean_attribute.check()
                page.get_by_role("radio", name="UNRESTRICTED").check()
                page.get_by_label("Impact (Enum) Select an").select_option("Malicious code execution affecting CIA of the system")
                page.get_by_placeholder("TEXT field", exact=True).click()
                page.get_by_placeholder("TEXT field", exact=True).fill("text")
                page.get_by_placeholder("RICH_TEXT field").click()
                page.get_by_placeholder("RICH_TEXT field").fill("rich text")
                page.get_by_role("textbox", name="Date", exact=True).fill("2026-02-05")
                page.get_by_role("textbox", name="Time", exact=True).fill("11:11")
                page.get_by_role("textbox", name="Date Time").fill("2026-02-05T11:11")
                # page.get_by_label("TLP Level").select_option("red")
                page.get_by_placeholder("CVE field").fill("CVE-2026-24888")
                page.get_by_placeholder("CVSS field").fill("1")
                page.get_by_test_id("save-report").click()
                expect(related.get_by_role("article")).to_have_count(2)
                dismiss_notifications(page)

            def empty_report_fields():
                boolean_attribute = page.get_by_test_id("report-boolean-attribute-checkbox")
                for story in pre_seed_report_stories:
                    page.get_by_role("region", name="Related Story").get_by_role("button", name=f"Actions for {story['title']}").click()
                    page.get_by_role("button", name="Remove from field").click()
                page.get_by_placeholder("STRING field").fill("")
                page.get_by_placeholder("NUMBER field").fill("")
                expect(boolean_attribute).to_be_visible()
                boolean_attribute.uncheck()
                page.get_by_role("radio", name="CLASSIFIED").check()
                page.get_by_label("Impact (Enum) Malicious code").select_option("Privilege escalation")
                page.get_by_placeholder("TEXT field", exact=True).fill("")
                page.get_by_placeholder("RICH_TEXT field").fill("")
                page.get_by_role("textbox", name="Date", exact=True).fill("")
                page.get_by_role("textbox", name="Time", exact=True).fill("")
                page.get_by_role("textbox", name="Date Time").fill("")
                page.get_by_label("TLP Level").select_option("clear")
                page.get_by_placeholder("CVE field").fill("")
                page.get_by_placeholder("CVSS field").fill("")
                page.get_by_test_id("save-report").click()
                expect(page.get_by_test_id("save-report")).to_be_visible()
                dismiss_notifications(page)

            def check_report_fields():
                boolean_attribute = page.get_by_test_id("report-boolean-attribute-checkbox")
                page.get_by_role("link", name="Analyze", exact=True).click()
                expect(page.get_by_role("row", name="all attr report")).to_be_visible()

                page.get_by_role("link", name="all attr report").click()
                expect(page.get_by_role("textbox", name="Title")).to_have_value("all attr report")
                expect(page.get_by_role("region", name="Related Story").get_by_role("article")).to_have_count(0)
                expect(page.get_by_placeholder("STRING field")).to_be_empty()
                expect(page.get_by_placeholder("NUMBER field")).to_be_empty()
                expect(boolean_attribute).not_to_be_checked()
                expect(page.get_by_role("radio", name="CLASSIFIED")).to_be_checked()
                expect(page.get_by_role("radio", name="UNRESTRICTED")).not_to_be_checked()
                expect(page.get_by_label("Impact (Enum) Malicious code")).to_have_value("Privilege escalation")
                expect(page.get_by_placeholder("TEXT field", exact=True)).to_be_empty()
                expect(page.get_by_placeholder("RICH_TEXT field")).to_be_empty()
                expect(page.get_by_role("textbox", name="Date", exact=True)).to_be_empty()
                expect(page.get_by_role("textbox", name="Time", exact=True)).to_be_empty()
                expect(page.get_by_role("textbox", name="Date Time")).to_be_empty()
                expect(page.get_by_label("TLP Level")).to_have_value("clear")
                expect(page.get_by_placeholder("CVE field")).to_be_empty()
                expect(page.get_by_placeholder("CVSS field")).to_be_empty()
                expect(page.locator("#report_form")).to_contain_text("Use the NVD CVSS calculator to determine the score.")
                page.get_by_test_id("save-report").click()
                expect(page.get_by_test_id("save-report")).to_be_visible()
                dismiss_notifications(page)

            def check_invalid_states():
                with pytest.raises(Error, match=r"Cannot type text"):
                    page.get_by_placeholder("NUMBER field").fill("aaa")
                page.get_by_placeholder("CVE field").fill("111")

                page.get_by_test_id("save-report").click()
                expect(page.get_by_text("Report item updated")).not_to_be_visible()
                page.get_by_placeholder("CVE field").fill("")

                page.get_by_placeholder("CVSS field").fill("a")
                page.get_by_test_id("save-report").click()
                expect(page.get_by_text("Report item updated")).not_to_be_visible()
                page.get_by_placeholder("CVSS field").fill("")
                page.once("dialog", lambda dialog: dialog.accept())

            def delete_new_report():
                page.get_by_role("link", name="Analyze", exact=True).click()
                item_id = self.get_table_row_id_by_link_text(page, "report-table", "all attr report")
                delete_button_test_id = f"action-delete-{item_id}"
                self.delete_table_row(page, delete_button_test_id)
                dismiss_notifications(page)

            def create_new_report_required():
                page.get_by_test_id("new-report-button").click()
                expect(page.get_by_role("heading", name="Create Report")).to_be_visible()
                page.get_by_role("textbox", name="Title").fill("all attr report REQUIRED")
                page.get_by_test_id("report-type-select").select_option(label=self.ALL_ATTRIBUTE_REQUIRED_REPORT_TYPE_LABEL)
                page.get_by_test_id("save-report").click()
                expect(page.get_by_label("Report status")).to_be_visible()
                dismiss_notifications(page)
                expect(page.get_by_role("region", name="Related Story")).to_be_visible()
                expect(page.get_by_placeholder("STRING field*")).to_be_visible()
                expect(page.get_by_placeholder("NUMBER field*")).to_be_visible()
                expect(page.get_by_text("Boolean *")).to_be_visible()
                expect(page.get_by_text("Confidentiality (Radio) *")).to_be_visible()
                expect(page.get_by_text("Impact (Enum) *")).to_be_visible()
                expect(page.get_by_role("heading", name="Narrative and Timing")).to_be_visible()
                expect(page.get_by_placeholder("TEXT field*", exact=True)).to_be_visible()
                expect(page.get_by_placeholder("RICH_TEXT field*")).to_be_visible()
                expect(page.get_by_text("Date*")).to_be_visible()
                expect(page.get_by_text("Time*", exact=True)).to_be_visible()
                expect(page.get_by_text("Date Time*")).to_be_visible()
                expect(page.get_by_text("TLP Level *")).to_be_visible()
                expect(page.get_by_role("heading", name="Technical References and Artifacts")).to_be_visible()
                expect(page.get_by_text('Unsupported attribute type "LINK" is kept as read-only')).to_be_visible()
                expect(
                    page.get_by_text("Attachment editing is not yet available in this view. Existing data will be preserved on save.")
                ).to_be_visible()
                expect(page.get_by_role("textbox", name="CVE")).to_be_visible()
                expect(page.get_by_role("textbox", name="CVSS")).to_be_visible()

            def add_stories_to_new_report_required():
                select_report_stories_from_assess(story_search_term)
                page.get_by_role("button", name="Add to Report").click()
                page.get_by_test_id("select-report-input").select_option(
                    label=f"all attr report REQUIRED — {self.ALL_ATTRIBUTE_REQUIRED_REPORT_TYPE_LABEL}"
                )
                page.locator("#share_story_to_report_dialog").get_by_role("button", name="Add to report").click()

            def set_report_fields_required():
                boolean_attribute = page.get_by_test_id("report-boolean-attribute-checkbox")
                page.get_by_role("link", name="Analyze", exact=True).click()
                expect(page.get_by_role("row", name="all attr report REQUIRED")).to_be_visible()

                page.get_by_role("link", name="all attr report REQUIRED").click()
                related = page.get_by_role("region", name="Related Story")
                related.get_by_role("button", name="Add").click()
                page.get_by_role("dialog").get_by_role("combobox").select_option(value=report_story_one["id"])
                page.get_by_role("dialog").get_by_role("button", name="Add", exact=True).click()

                page.get_by_placeholder("STRING field*").click()
                page.get_by_placeholder("STRING field*").fill("string")
                page.get_by_placeholder("NUMBER field*").click()
                page.get_by_placeholder("NUMBER field*").fill("111")
                expect(boolean_attribute).to_be_visible()
                boolean_attribute.check()
                page.get_by_role("radio", name="UNRESTRICTED").check()
                page.get_by_label("Impact (Enum) * Select an").select_option("Malicious code execution affecting CIA of the system")
                page.get_by_placeholder("TEXT field*", exact=True).fill("text")
                page.get_by_placeholder("RICH_TEXT field*").fill("rich text")
                page.get_by_role("textbox", name="Date *", exact=True).fill("2026-02-05")
                page.get_by_role("textbox", name="Time *", exact=True).fill("11:11")
                page.get_by_role("textbox", name="Date Time *").fill("2026-02-05T11:11")
                page.get_by_label("TLP Level").select_option("clear")
                page.get_by_placeholder("CVE field*").fill("CVE-2026-24888")
                page.get_by_placeholder("CVSS field*").fill("1")
                dismiss_notifications(page)
                page.get_by_test_id("save-report").click()
                expect(page.get_by_test_id("save-report")).to_be_visible()
                dismiss_notifications(page)

            def check_invalid_states_required():
                with pytest.raises(Error, match=r"Cannot type text"):
                    page.get_by_placeholder("NUMBER field").fill("aaa")
                page.get_by_placeholder("CVE field").fill("111")

                page.get_by_test_id("save-report").click()
                expect(page.get_by_text("Report item updated")).not_to_be_visible()
                page.get_by_placeholder("CVE field*").fill("")

                page.get_by_placeholder("CVSS field*").fill("a")
                page.get_by_test_id("save-report").click()
                expect(page.get_by_text("Report item updated")).not_to_be_visible()
                page.get_by_placeholder("CVSS field*").fill("")
                page.once("dialog", lambda dialog: dialog.accept())

            def delete_new_report_required():
                page.get_by_role("link", name="Analyze", exact=True).click()
                item_id = self.get_table_row_id_by_link_text(page, "report-table", "all attr report REQUIRED")
                delete_button_test_id = f"action-delete-{item_id}"
                self.delete_table_row(page, delete_button_test_id)
                dismiss_notifications(page)

            create_new_report()
            add_stories_to_new_report()
            set_report_fields()
            empty_report_fields()
            check_report_fields()
            check_invalid_states()
            delete_new_report()
            ####
            create_new_report_required()
            add_stories_to_new_report_required()
            set_report_fields_required()
            check_invalid_states_required()
            delete_new_report_required()

        go_to_analyze()
        check_report_panels()
        delete_test_report()
        go_to_analyze()
        report_uuid = create_report()
        add_stories_to_report()
        check_report_list_filters()
        go_to_analyze()
        verify_report_actions(report_uuid)
        go_to_analyze()
        check_various_report_type_fields()

    def test_user_report_tlp_choices_match_clearance(
        self,
        non_admin_logged_in_page: Page,
        forward_console_and_page_errors_non_admin,
        pre_seed_report_type_all_attribute_types_optional,
    ):
        page = non_admin_logged_in_page

        page.goto(url_for("analyze.analyze", _external=True))
        expect(page.get_by_test_id("analyze")).to_be_visible()

        page.get_by_test_id("new-report-button").click()
        expect(page.get_by_role("heading", name="Create Report")).to_be_visible()
        page.get_by_role("textbox", name="Title").fill(f"tlp_clear_report_{uuid.uuid4().hex[:8]}")
        page.get_by_test_id("report-type-select").select_option(label=self.ALL_ATTRIBUTE_REPORT_TYPE_LABEL)
        page.get_by_test_id("save-report").click()
        dismiss_notifications(page)

        tlp_select = page.get_by_label("TLP Level")
        expect(tlp_select).to_have_value("clear")
        expect(tlp_select.locator("option")).to_have_text(["Clear"])

    def test_publish(
        self,
        non_admin_logged_in_page: Page,
        forward_console_and_page_errors_non_admin,
        stories_session_wrapper,
        core_request_client,
        api_header,
    ):
        """Create, render, publish, and copy a product, checking its Report Items table along the way."""
        page = non_admin_logged_in_page
        product_title = f"test_product_{str(uuid.uuid4())[:8]}"

        def load_product_list():
            page.goto(url_for("publish.publish", _external=True))
            expect(page.get_by_test_id("product-table")).to_be_visible()
            self.capture_screenshot(page, "./tests/playwright/screenshots/docs_products.png")

        def add_product():
            self.highlight_element(page.get_by_test_id("new-product-button")).click()
            expect(page.get_by_test_id("product-form")).to_be_visible()
            product_type_select = page.get_by_label("Product Type * Select an item")
            self.highlight_element(product_type_select).select_option(label="Default html tailwindcss Presenter")

            self.highlight_element(page.get_by_placeholder("Title")).fill(product_title)
            page.get_by_placeholder("Description").fill("This is a test product.")
            self.highlight_element(page.get_by_test_id("save-product")).click()

        def create_report_with_stories() -> tuple[str, str, int]:
            """Create an OSINT Report with two stories through Core and return its ID, title, and story count."""
            report_types = core_request_client.json_request("GET", "/analyze/report-types")["items"]
            report_type_id = next(report_type["id"] for report_type in report_types if report_type["title"] == "OSINT Report")
            story_ids = [story["id"] for story in core_request_client.json_request("GET", "/assess/stories")["items"][:2]]
            title = f"{product_title} report"
            response = core_request_client.post(
                "/analyze/report-items", json_data={"title": title, "report_item_type_id": report_type_id, "stories": story_ids}
            )
            response.raise_for_status()
            return response.json()["id"], title, len(story_ids)

        def check_report_items_table(report_title: str, story_count: int):
            """Assert the product's Report Items row shows the seconds-only timestamp and the story count."""
            report_items = page.locator("[data-product-report-items-enhanced]")
            expect(report_items.locator("thead")).to_contain_text("Stories")
            report_items.get_by_placeholder("Search...").fill(report_title)
            cells = report_items.locator("tbody tr", has_text=report_title).locator("td")
            expect(cells.nth(3)).to_have_text(re.compile(r"^\s*\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\s*$"))
            expect(cells.nth(4)).to_have_text(str(story_count))
            report_items.get_by_placeholder("Search...").fill("")

        report_id, report_title, report_story_count = create_report_with_stories()
        try:
            load_product_list()
            add_product()
            expect(page.get_by_test_id("copy-product")).to_be_visible()
            expect(page.locator("[data-product-report-items-enhanced]")).to_be_visible()
            check_report_items_table(report_title, report_story_count)
        finally:
            core_request_client.delete(f"/analyze/report-items/{report_id}")
        source_url = page.url
        product_type = page.locator("#product_type_id").input_value()

        product_id = source_url.rstrip("/").rsplit("/", 1)[-1]
        rendered_html = b64encode(b"<p>Product preview content</p>").decode()

        def complete_render():
            render_data = core_request_client.json_request("GET", f"/worker/products/{product_id}", headers=api_header, authenticated=False)
            core_request_client.post(
                "/tasks",
                headers=api_header,
                authenticated=False,
                json_data={
                    "id": f"preview-{uuid.uuid4()}",
                    "task": "presenter_task",
                    "status": "SUCCESS",
                    "result": {
                        "message": "ok",
                        "retryable": False,
                        "data": {
                            "product_id": product_id,
                            "render_result": rendered_html,
                            "render_revision": render_data["render_revision"],
                        },
                    },
                },
            )

        complete_render()
        page.reload()
        preview = page.get_by_test_id("html-render")
        expect(page.get_by_test_id("load-product-preview")).to_be_visible()
        expect(preview).to_have_count(0)
        page.get_by_test_id("load-product-preview").click()
        expect(preview).to_be_visible()
        expect(preview).to_have_attribute("sandbox", "")
        expect(preview).to_have_attribute("src", re.compile(r"^data:text/html;charset=utf-8;base64,"))
        expect(page.frame_locator('[data-testid="html-render"]').locator("body")).not_to_be_empty()

        render_requests = []
        page.on("request", lambda request: render_requests.append(request.url) if request.method == "POST" else None)
        page.locator("#comments > summary").click()
        page.get_by_role("textbox", name="Comment text").fill("Unfinished product comment")
        page.get_by_placeholder("Description").fill("Updated before rendering")
        page.locator("#render_button").click()
        dirty_dialog = page.locator("#dirty_dialog")
        expect(dirty_dialog).to_be_visible()
        page.once("dialog", lambda dialog: dialog.accept())
        with page.expect_event("dialog"):
            with_htmx_wait(page, lambda: dirty_dialog.get_by_role("button", name="Save and Continue").click())
        expect(dirty_dialog).not_to_be_visible()
        expect(page.get_by_placeholder("Description")).to_have_value("Updated before rendering")
        assert not any(url.endswith("/render") for url in render_requests)
        expect(preview).to_have_count(0)

        complete_render()
        page.reload()
        page.get_by_test_id("load-product-preview").click()
        expect(preview).to_have_count(1)
        expect(preview).to_have_attribute("sandbox", "")

        page.get_by_placeholder("Description").fill("This is a test product.")
        page.get_by_role("button", name="Publish (manually)").click()
        dirty_dialog.get_by_role("button", name="Close", exact=True).click()
        expect(page.locator("#publish_dialog")).not_to_be_visible()
        page.get_by_role("button", name="Publish (manually)").click()
        with_htmx_wait(page, lambda: dirty_dialog.get_by_role("button", name="Save and Continue").click())
        publish_dialog = page.locator("#publish_dialog")
        expect(publish_dialog).to_be_visible()
        expect(page.get_by_placeholder("Description")).to_have_value("This is a test product.")
        page.locator("#publisher_select").select_option(index=1)
        complete_render()
        with_htmx_wait(page, lambda: publish_dialog.get_by_role("button", name="Publish", exact=True).click())
        expect(page.locator("#notification-bar")).to_contain_text("Publishing Product scheduled")
        assert not any(url.endswith("/render") for url in render_requests)
        publish_dialog.get_by_role("button", name="Close", exact=True).click()

        page.get_by_test_id("copy-product").click()
        expect(page.get_by_role("heading", name="Create Product")).to_be_visible()
        expect(page.get_by_placeholder("Title")).to_have_value(f"{product_title} Copy")
        expect(page.get_by_placeholder("Description")).to_have_value("This is a test product.")
        expect(page.locator("#product_type_id")).to_have_value(product_type)
        expect(page.get_by_test_id("product-render")).to_have_count(0)
        load_product_list()
        expect(page.get_by_role("link", name=f"{product_title} Copy", exact=True)).to_have_count(0)

        page.goto(source_url)
        page.get_by_placeholder("Title").fill(f"{product_title} unsaved")
        page.once("dialog", lambda dialog: dialog.dismiss())
        page.get_by_test_id("copy-product").click()
        expect(page.get_by_placeholder("Title")).to_have_value(f"{product_title} unsaved")
        assert page.url == source_url
        page.once("dialog", lambda dialog: dialog.accept())
        page.get_by_test_id("copy-product").click()
        expect(page.get_by_placeholder("Title")).to_have_value(f"{product_title} Copy")
        page.get_by_placeholder("Title").fill(f"{product_title} reviewed")
        page.get_by_test_id("save-product").click()
        expect(page.get_by_role("heading", name=f"Update Product - {product_title} reviewed")).to_be_visible()
        expect(page.get_by_test_id("last-published-product-empty")).to_be_visible()
        assert page.url != source_url
        copy_id = urlparse(page.url).path.split("/")[-1]
        page.reload()
        expect(page.get_by_placeholder("Title")).to_have_value(f"{product_title} reviewed")
        page.goto(source_url)
        expect(page.get_by_placeholder("Title")).to_have_value(product_title)

        report_id, _, _ = create_report_with_stories()
        try:
            page.goto(url_for("analyze.report", report_id=report_id, _external=True))
            page.locator("#report-title").fill("Unsaved report title")
            page.get_by_role("button", name="Product & Preview", exact=True).click()
            chooser = page.get_by_label("Existing Product")
            render_requests.clear()
            with_htmx_wait(page, lambda: chooser.select_option(value=copy_id))
            expect(page.get_by_text("No Report selected")).to_be_visible()
            with_htmx_wait(page, lambda: chooser.select_option(value=product_id))
            expect(page.get_by_text("This Product does not include this Report.")).to_be_visible()
            expect(page.get_by_text("Unsaved edits are not included.", exact=False)).to_be_visible()
            expect(page.get_by_role("link", name="Open Product")).to_have_attribute("href", f"/publish/{product_id}?report_id={report_id}")
            expect(preview).to_have_count(0)
            page.get_by_test_id("load-product-preview").click()
            expect(preview).to_have_attribute("sandbox", "")
            expect(preview).to_have_attribute("src", f"data:text/html;charset=utf-8;base64,{rendered_html}")
            assert not render_requests
            with_htmx_wait(page, lambda: page.get_by_role("button", name="Render", exact=True).click())
            assert len(render_requests) == 1 and render_requests[0].endswith(f"/product/{product_id}/render")
            rendered_html = b64encode(b"<p>Refreshed preview</p>").decode()
            complete_render()
            product_event = "id => document.dispatchEvent(new CustomEvent('realtime:product.rendered', {detail: {resource: {id}}}))"
            page.evaluate(product_event, copy_id)
            expect(preview).to_be_visible()
            with_htmx_wait(page, lambda: page.evaluate(product_event, product_id))
            page.get_by_test_id("load-product-preview").click()
            expect(preview).to_have_attribute("src", f"data:text/html;charset=utf-8;base64,{rendered_html}")
            expect(page.locator("#report-title")).to_have_value("Unsaved report title")
            page.once("dialog", lambda dialog: dialog.accept())
            page.reload()
            expect(chooser).to_have_value(product_id)
            expect(page.get_by_test_id("load-product-preview")).to_be_visible()
        finally:
            core_request_client.delete(f"/analyze/report-items/{report_id}")
