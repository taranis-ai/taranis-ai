"""Import and replace a real inventory through the worker and the asset UI."""

import json
import re
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import pytest
from flask import url_for
from playwright.sync_api import Page, expect

from tests.external_e2e import allow_requests_passthru
from tests.playwright.htmx_helpers import with_htmx_wait


pytest_plugins = ("tests.playwright.rq_e2e_fixtures",)
FIXTURE = Path(__file__).resolve().parents[3] / "core/tests/test_data/sbom/software.cdx.json"


@pytest.mark.e2e_ci
@pytest.mark.e2e_full_stack
@pytest.mark.usefixtures("worker_process", "forward_console_and_page_errors")
def test_import_and_replace_asset_inventory(logged_in_page: Page, core_request_client):
    page = logged_in_page
    host = f"portal-{uuid4().hex[:8]}"
    page.goto(url_for("assets.assets", _external=True))
    page.get_by_role("link", name="Import SBOM").click()
    page.get_by_label("CycloneDX file").set_input_files(FIXTURE)
    page.get_by_role("button", name="Preview SBOM").click()
    expect(page.get_by_role("heading", name="Review SBOM import")).to_be_visible(timeout=60_000)
    page.get_by_label("Asset name", exact=True).fill(host)
    page.get_by_label("Tags", exact=True).fill("Production\n production ")
    page.get_by_label("Destination group").select_option(label="Default")
    allow_requests_passthru(core_request_client.base_url)
    story_id = str(uuid4())
    title = f"OpenSSL advisory for {host}"
    core_request_client.post(
        "/assess/import",
        json_data={
            "id": story_id,
            "title": title,
            "news_items": [{"title": title, "content": "Software update", "osint_source_id": "manual"}],
        },
    )
    asset_id = None
    try:
        page.get_by_role("button", name="Create asset").click()
        expect(page).to_have_url(re.compile(r"/assets/[^/]+/sbom$"))
        asset_id = urlparse(page.url).path.split("/")[-2]
        expect(page.get_by_text("pkg:gem/openssl@3.0.2")).to_be_visible()
        page.get_by_role("link", name="Matching rules").click()
        expect(page.locator("#asset-scan-status")).to_contain_text("COMPLETED", timeout=60_000)
        rule = page.locator('[data-test-id="asset-trigger"]').filter(has_text="internal-module")
        rule.get_by_text("Edit rule", exact=True).click()
        rule.get_by_label("Enabled on this asset").first.uncheck()
        rule.get_by_role("button", name="Save rule").click()
        expect(rule.get_by_text("Disabled", exact=True)).to_be_visible()
        page.get_by_role("link", name="Matching stories").click()
        card = page.locator(f"#story-{story_id}")
        card.get_by_role("link", name="Why this matched").click()
        expect(page.get_by_text("pkg:gem/openssl@3.0.2")).to_be_visible()
        expect(page.get_by_text("pkg:generic/openssl@3.0.2")).to_be_visible()
        page.goto(url_for("assets.asset_sbom", asset_id=asset_id, _external=True))
        page.get_by_role("link", name="Update SBOM").click()
        replacement = json.loads(FIXTURE.read_bytes())
        replacement["components"] = replacement["components"][:2]
        page.get_by_label("CycloneDX file").set_input_files(
            {"name": "updated.json", "mimeType": "application/json", "buffer": json.dumps(replacement).encode()}
        )
        page.get_by_role("button", name="Preview SBOM").click()
        expect(page.get_by_role("heading", name=f"Update {host}")).to_be_visible(timeout=60_000)
        page.get_by_role("button", name="Update asset").click()
        expect(page.get_by_role("heading", name="Software inventory")).to_be_visible()
        expect(page.get_by_text("pkg:gem/openssl@3.0.2")).to_have_count(0)
        page.get_by_role("link", name="Asset details").click()
        expect(page.locator("#asset-tags")).to_have_value("production")
        page.locator("#asset-tags").fill("Production\nBranch")
        with_htmx_wait(page, page.locator("#asset_form input[type=submit]").click)
        page.locator("#asset-tag-filter").select_option("branch")
        with_htmx_wait(page, page.get_by_role("button", name="Filter assets").click)
        expect(page.get_by_role("row").filter(has_text=host)).to_contain_text("production")
    finally:
        core_request_client.delete(f"/assess/stories/{story_id}", raise_for_status=False)
        if asset_id:
            core_request_client.delete(f"/assets/{asset_id}", raise_for_status=False)
