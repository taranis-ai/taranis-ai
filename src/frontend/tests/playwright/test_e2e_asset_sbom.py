"""Exercise and record the three-host PHP SBOM showcase."""

import json
import re
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
from base_e2e_test import BaseE2ETest
from flask import url_for
from htmx_helpers import with_htmx_wait
from playwright.sync_api import Page, expect

from tests.external_e2e import allow_requests_passthru


SHOWCASE_DIR = Path(__file__).with_name("testdata") / "sbom"
SHOWCASE_ASSETS = json.loads((SHOWCASE_DIR / "scenario.json").read_text())


@pytest.fixture
def sbom_news_items(core_request_client, api_header, fake_source, worker_process):
    allow_requests_passthru()
    fixture = Path(__file__).with_name("testdata") / "sbom-news-items.json"
    articles = [article | {"osint_source_id": fake_source} for article in json.loads(fixture.read_text())]
    created = core_request_client.json_request("POST", "/worker/news-items", json_data=articles, headers=api_header, authenticated=False)
    try:
        yield articles
    finally:
        for story_id in created["story_ids"]:
            core_request_client.delete(f"/assess/stories/{story_id}", raise_for_status=False)


@pytest.fixture
def created_sbom_assets(core_request_client):
    asset_ids = {}
    try:
        yield asset_ids
    finally:
        for asset_id in asset_ids.values():
            core_request_client.delete(f"/assets/{asset_id}", raise_for_status=False)


@pytest.fixture
def sbom_recording(logged_in_page, request):
    if not request.config.getoption("--record-video"):
        yield None
        return
    artifacts = Path("tests/playwright/videos") / f"sbom-showcase-{uuid4().hex[:8]}"
    artifacts.mkdir(parents=True, exist_ok=True)
    try:
        yield artifacts
    finally:
        video = logged_in_page.video
        logged_in_page.close()
        video.save_as(artifacts / "sbom-showcase.webm")
        print(f"SBOM showcase recording: {artifacts / 'sbom-showcase.webm'}")


@pytest.mark.e2e_ci
@pytest.mark.e2e_user_workflow
@pytest.mark.e2e_full_stack
@pytest.mark.usefixtures("e2e_ci")
class TestAssetSbomWorkflow(BaseE2ETest):
    def preview_asset(self, page: Page, asset: dict):
        page.goto(url_for("assets.sbom_upload", _external=True))
        self.highlight_element(page.locator('[data-test-id="sbom-file"]')).set_input_files(str(SHOWCASE_DIR / asset["file"]))
        self.highlight_element(page.get_by_role("button", name="Preview SBOM")).click()
        expect(page.get_by_role("heading", name="Review SBOM import")).to_be_visible(timeout=60_000)

    def confirm_asset(self, page: Page, asset: dict, created_sbom_assets: dict):
        self.highlight_element(page.get_by_label("Asset name", exact=True)).fill(asset["name"])
        self.highlight_element(page.get_by_label("Tags", exact=True)).fill(asset["tag"])
        self.highlight_element(page.get_by_label("Destination group")).select_option(label="Default")
        self.highlight_element(page.get_by_role("button", name="Create asset")).click()
        expect(page).to_have_url(re.compile(r"/assess\?asset_id="))
        created_sbom_assets[asset["name"]] = parse_qs(urlparse(page.url).query)["asset_id"][0]
        expect(page.locator('[data-test-id="asset-scan-status"]')).to_contain_text("COMPLETED", timeout=45_000)
        return created_sbom_assets[asset["name"]]

    def import_asset(self, page: Page, asset: dict, created_sbom_assets: dict):
        self.preview_asset(page, asset)
        return self.confirm_asset(page, asset, created_sbom_assets)

    def test_import_listener_ownership_and_findings_together(self, logged_in_page: Page, worker_process, created_sbom_assets):
        allow_requests_passthru()
        page = logged_in_page
        host = f"web-{uuid4().hex[:8]}"
        document = json.loads((SHOWCASE_DIR / "portal-prod.cdx.json").read_bytes())
        services = []
        for pid, (reference, name) in enumerate((("php84-fpm", "php-fpm"), ("nginx", "nginx")), 20):
            component = next(c for c in document["components"] if c["bom-ref"] == reference)
            version = component["version"]
            component.update(name=name, purl=f"pkg:deb/debian/{name}@{version}?arch=amd64&distro=debian-12")
            package = {
                "name": name,
                "version": version,
                "ecosystem": "deb",
                "architecture": "amd64",
                "distribution": {"id": "debian", "version_id": "12"},
            }
            process = {"id": f"boot:{pid}:100", "pid": pid, "started_ticks": 100, "name": name, "package_details": [package]}
            listener = {"kind": "listener", "protocol": "tcp", "port": 8000 + pid, "processes": [process]}
            services.append(
                {
                    "bom-ref": reference,
                    "name": name,
                    "properties": [{"name": "sbomprober:services:evidence", "value": json.dumps([listener])}],
                }
            )
        raw = json.dumps(document).encode()
        sidecar = {
            "schema_version": 1,
            "host_key": host,
            "asset_name": host,
            "inventory_hostname": "ssh-alias",
            "inventory_source": host,
            "asset_type": "host",
            "observed_at": "2026-11-13T10:00:00Z",
            "source_sha256": sha256(raw).hexdigest(),
            "complete": True,
            "services": services,
        }
        page.goto(url_for("assets.sbom_upload", _external=True))
        page.locator("#sbom-file").set_input_files(
            [
                {"name": "services.json", "mimeType": "application/json", "buffer": json.dumps(sidecar).encode()},
                {"name": "inventory.cdx.json", "mimeType": "application/json", "buffer": raw},
            ]
        )
        page.get_by_role("button", name="Import", exact=True).click()
        link = page.get_by_role("link", name="Services & running software")
        group = page.get_by_label("Destination group")
        expect(link.or_(group)).to_be_visible(timeout=60_000)
        if group.is_visible():
            group.select_option(label="Default")
            page.get_by_role("button", name="Apply decision").click()
        link.click()
        created_sbom_assets[host] = urlparse(page.url).path.split("/")[-2]
        php = page.locator("article").filter(has=page.get_by_role("heading", name="php-fpm", exact=True))
        expect(php).to_contain_text("2 active CVEs linked to verified software")
        expect(php).to_contain_text("boot:20:100")
        expect(page.locator("article").filter(has=page.get_by_role("heading", name="nginx", exact=True))).to_contain_text(
            "0 active CVEs linked to verified software"
        )

    def test_import_sbom_review_triggers_and_match_intelligence(
        self,
        logged_in_page: Page,
        forward_console_and_page_errors,
        core_request_client,
        api_header,
        sbom_news_items,
        created_sbom_assets,
        sbom_recording,
    ):
        page = logged_in_page
        page.set_viewport_size({"width": 1920, "height": 1080})
        production, staging, control = SHOWCASE_ASSETS
        self.preview_asset(page, production)
        inventory = page.locator('[data-test-id="sbom-inventory"]')
        expect(inventory).to_contain_text("6 software records grouped into 5 components")
        expect(inventory).to_contain_text("1 individual file records excluded")
        expect(inventory).to_contain_text("4 components have valid CPEs; 1 have none")
        php_component = page.get_by_role("row").filter(has_text="php@8.4.26")
        self.highlight_element(php_component.get_by_text("2 occurrences", exact=True), scroll=True).click()
        expect(php_component).to_contain_text("usr/sbin/php-fpm8.4")
        expect(php_component).to_contain_text("usr/bin/php8.4")
        expect(page.get_by_label("Asset name", exact=True)).to_have_value("portal-prod")
        expect(page.get_by_text("Source name: Demo / portal-prod", exact=True)).to_be_visible()
        if sbom_recording:
            self.capture_screenshot(page, str(sbom_recording / "01-inventory-preview.png"))

        prod_id = self.confirm_asset(page, production, created_sbom_assets)
        self.import_asset(page, staging, created_sbom_assets)
        self.import_asset(page, control, created_sbom_assets)
        assert len(created_sbom_assets) == 3

        page.goto(url_for("assess.assess", asset_id=prod_id, _external=True))
        matched_stories = page.locator("article[data-story-id]")
        expect(matched_stories).to_have_count(6)
        advisory = matched_stories.filter(has=page.get_by_role("heading", name=sbom_news_items[1]["title"], exact=True))
        body_match = matched_stories.filter(has=page.get_by_role("heading", name=sbom_news_items[6]["title"], exact=True))
        cve_only = matched_stories.filter(has=page.get_by_role("heading", name=sbom_news_items[2]["title"], exact=True))
        with_htmx_wait(page, lambda: advisory.get_by_role("link", name="Why this matches", exact=True).click())
        expect(advisory.locator('[data-test-id="asset-cve-match-count"]')).to_have_text("2 CVE matches")
        expect(advisory.locator('[data-test-id="asset-matched-software"]')).to_contain_text("2 installed versions")
        with_htmx_wait(page, lambda: cve_only.get_by_role("link", name="Why this matches", exact=True).click())
        expect(cve_only.locator('[data-test-id="asset-cve-match-count"]')).to_have_text("1 CVE match")
        expect(cve_only.locator('[data-test-id="asset-match-evidence"]')).to_have_count(0)
        self.highlight_element(body_match.get_by_text("Why this matches", exact=True), scroll=True).click()
        expect(body_match).to_contain_text("Installed versions: 8.3.35, 8.4.26")
        expect(body_match).to_contain_text("Matched “PHP” in article content")
        if sbom_recording:
            self.capture_screenshot(page, str(sbom_recording / "02-automatic-intelligence.png"))

        article_link = advisory.locator('[data-test-id="asset-supporting-article"]')
        article_anchor = article_link.get_attribute("href").split("#")[-1]
        self.highlight_element(article_link, scroll=True).click()
        expect(page.locator(f"#{article_anchor}")).to_contain_text("CVE-2026-109618")
        page.go_back()
        expect(matched_stories).to_have_count(6)

        self.highlight_element(page.get_by_role("link", name="Matching rules and scans", exact=True)).click()
        selections = page.locator('input[name="trigger_ids"]')
        assert selections.count() > 1
        self.highlight_element(page.get_by_role("button", name="Select all on this page", exact=True)).click()
        expect(page.locator('input[name="trigger_ids"]:checked')).to_have_count(selections.count())
        self.highlight_element(page.get_by_role("button", name="Clear selection", exact=True)).click()
        page.get_by_role("textbox", name="Phrase", exact=True).fill("php")
        self.highlight_element(page.get_by_role("button", name="Filter rules")).click()
        php_rule = page.locator('[data-test-id="asset-trigger"]').filter(
            has=page.get_by_role("heading", name=re.compile(r"^php$", re.IGNORECASE))
        )
        expect(php_rule).to_have_count(1)
        expect(php_rule).to_contain_text("Versions: 8.3.35, 8.4.26")
        self.highlight_element(php_rule.get_by_text("Edit rule", exact=True), scroll=True).click()
        edit_form = php_rule.locator('form:has(input[value="edit"])')
        self.highlight_element(edit_form.get_by_label("Context phrases"), scroll=True).fill("security\ncritical")
        self.highlight_element(edit_form.get_by_role("button", name="Save rule"), scroll=True).click()
        expect(php_rule).to_contain_text("Requires any context: security, critical")
        page.goto(url_for("assets.asset_triggers", asset_id=created_sbom_assets["portal-staging"], search="php", _external=True))
        expect(php_rule).to_contain_text("Requires any context: security, critical")
        page.goto(url_for("assets.asset_triggers", asset_id=prod_id, _external=True))
        page.get_by_role("textbox", name="Phrase", exact=True).fill("nginx")
        page.get_by_role("button", name="Filter rules").click()
        nginx_rule = page.locator('[data-test-id="asset-trigger"]').filter(has=page.get_by_role("heading", name="nginx", exact=True))
        expect(nginx_rule).to_have_count(1)
        page.get_by_role("button", name="Select all on this page", exact=True).click()
        self.highlight_element(page.get_by_role("button", name="Disable selected", exact=True), scroll=True).click()
        expect(nginx_rule.locator("span.badge")).to_have_text("Disabled")
        page.get_by_role("button", name="Scan existing articles").click()
        expect(page.locator('[data-test-id="asset-scan-status"]')).to_contain_text("COMPLETED", timeout=45_000)
        page.get_by_role("link", name="Relevant intelligence", exact=True).click()
        expect(matched_stories).to_have_count(4)
        if sbom_recording:
            self.capture_screenshot(page, str(sbom_recording / "03-refined-intelligence.png"))

        corrected = sbom_news_items[0] | {"title": "Unrelated maintenance", "content": "Routine maintenance is complete."}
        core_request_client.post("/worker/news-items", json_data=[corrected], headers=api_header, authenticated=False)
        with_htmx_wait(page, lambda: page.get_by_role("link", name="Refresh results").click())
        expect(matched_stories).to_have_count(3)
        core_request_client.post("/worker/news-items", json_data=[sbom_news_items[0]], headers=api_header, authenticated=False)
        with_htmx_wait(page, lambda: page.get_by_role("link", name="Refresh results").click())
        expect(matched_stories).to_have_count(4)

        stories = core_request_client.json_request("GET", f"/assess/stories?asset_id={prod_id}")["items"]
        core_request_client.post("/assess/stories/group", json_data=[story["id"] for story in stories])
        with_htmx_wait(page, lambda: page.get_by_role("link", name="Refresh results").click())
        expect(matched_stories).to_have_count(1)
        with_htmx_wait(page, lambda: matched_stories.get_by_role("link", name="Why this matches").click())
        expect(matched_stories.locator('[data-test-id="asset-matched-article"]')).to_have_count(4)

        page.goto(url_for("assets.assets", _external=True))
        for tag, names in (("production", ("portal-prod", "monitoring-prod")), ("staging", ("portal-staging",))):
            page.get_by_label("Tag", exact=True).select_option(tag)
            with_htmx_wait(page, lambda: page.get_by_role("button", name="Filter assets", exact=True).click())
            rows = page.locator('[data-test-id="asset-cve-summary"]')
            expect(rows).to_have_count(len(names))
            for name in names:
                expect(rows.filter(has_text=name)).to_have_count(1)
            page.goto(url_for("assets.assets", _external=True))
        page.goto(url_for("assets.asset", asset_id=prod_id, _external=True))
        expect(page.get_by_label("Tags", exact=True)).to_have_text("production")

        page.goto(url_for("assess.assess", asset_id=prod_id, _external=True))
        page.get_by_role("link", name="Matching rules and scans", exact=True).click()
        page.get_by_role("textbox", name="Phrase", exact=True).fill("php")
        page.get_by_role("button", name="Filter rules").click()
        page.get_by_role("button", name="Select all on this page", exact=True).click()
        page.get_by_role("button", name="Disable selected", exact=True).click()
        page.get_by_role("link", name="Relevant intelligence", exact=True).click()
        with_htmx_wait(page, lambda: matched_stories.get_by_role("link", name="Why this matches").click())
        expect(page.locator('[data-test-id="asset-matched-article"]')).to_have_count(2)

    def test_findings_cti_controls_and_sbom_replacement(
        self,
        logged_in_page: Page,
        forward_console_and_page_errors,
        core_request_client,
        sbom_news_items,
        created_sbom_assets,
        sbom_recording,
    ):
        page = logged_in_page
        page.set_viewport_size({"width": 1920, "height": 1080})
        for asset in SHOWCASE_ASSETS:
            self.import_asset(page, asset, created_sbom_assets)
        prod_id = created_sbom_assets["portal-prod"]
        staging_id = created_sbom_assets["portal-staging"]
        control_id = created_sbom_assets["monitoring-prod"]

        page.goto(url_for("assets.assets", _external=True))
        prod_row = page.locator(f'[data-test-id="asset-cve-summary"][data-asset-id="{prod_id}"]')
        prod_row.get_by_role("link", name="portal-prod", exact=True).click()
        expect(page.get_by_role("heading", name="Operating system")).to_be_visible()
        page.get_by_role("link", name="Software inventory", exact=True).click()
        library = page.get_by_role("row").filter(has_text="php@8.4.26")
        expect(library).to_contain_text("CVE-2026-109618")
        library.get_by_role("link", name="Matching news items").click()
        article = page.get_by_role("link", name=sbom_news_items[1]["title"], exact=True)
        expect(article).to_have_attribute("href", re.compile("#news-item-card-"))
        page.goto(url_for("assets.assets", _external=True))
        prod_row.get_by_role("link", name="portal-prod: 2 critical CVEs", exact=True).click()
        expect(page.locator('[data-test-id="asset-cve-row"]')).to_have_count(2)
        expect(page.get_by_label("Severity", exact=True)).to_have_value("critical")
        page.get_by_label("CVE ID", exact=True).fill("109618")
        with_htmx_wait(page, lambda: page.get_by_role("button", name="Filter CVEs", exact=True).click())
        expect(page.locator('[data-test-id="asset-cve-row"]')).to_have_count(1)
        expect(page.locator('[data-test-id="asset-cve-row"]')).to_contain_text("9.2")
        page.get_by_role("link", name="CVE overview", exact=True).click()
        page.get_by_label("Asset name", exact=True).fill("portal-")
        page.get_by_label("Tag", exact=True).select_option("production")
        with_htmx_wait(page, lambda: page.get_by_role("button", name="Filter assets", exact=True).click())
        expect(page.locator('[data-test-id="asset-cve-summary"]')).to_have_count(1)
        expect(prod_row).to_be_visible()
        page.get_by_role("link", name="Clear filters", exact=True).click()
        expect(page.get_by_role("link", name="monitoring-prod", exact=True)).to_have_attribute(
            "href", url_for("assets.asset", asset_id=control_id, _external=False)
        )
        page.get_by_role("link", name="monitoring-prod: 0 CVEs", exact=True).click()
        expect(page.locator('[data-test-id="asset-cve-row"]')).to_have_count(0)
        expect(page.locator('[data-test-id="asset-cve-count"]')).to_have_text("0 CVEs")

        page.goto(url_for("assess.assess", asset_id=prod_id, _external=True))
        advisory = page.locator("article[data-story-id]").filter(has_text=sbom_news_items[1]["title"])
        with_htmx_wait(page, lambda: advisory.get_by_role("link", name="Why this matches", exact=True).click())
        expect(advisory.locator('[data-test-id="asset-cve-match-count"]')).to_have_text("2 CVE matches")
        with_htmx_wait(page, lambda: page.get_by_label("CVE match", exact=True).select_option("yes"))
        expect(page.locator("article[data-story-id]")).to_have_count(2)
        page.goto(url_for("assets.asset_cti", asset_id=prod_id, _external=True))
        expect(page.locator('[data-testid="cti-ioc-row"]')).to_have_count(2)
        page.get_by_label("CVE or component").fill("PHP")
        page.get_by_role("button", name="Search findings & indicators").click()
        expect(page.locator('[data-testid="cti-ioc-row"]')).to_have_count(2)
        finding_row = page.locator('[data-testid="cti-ioc-row"]').filter(has=page.get_by_role("heading", name="CVE-2026-109618", exact=True))
        finding = finding_row.locator('[data-test-id="cti-imported-finding"]')
        self.highlight_element(finding.get_by_text("Finding details and installed components", exact=True), scroll=True).click()
        expect(finding).to_contain_text("2 installed components")
        expect(finding).to_contain_text("CERT-EU")
        expect(finding).to_contain_text("PHP security team")
        expect(finding).to_contain_text("in_triage")
        expect(finding).to_contain_text("9.2")
        if sbom_recording:
            self.capture_screenshot(page, str(sbom_recording / "01-imported-findings.png"))
        self.highlight_element(finding.get_by_role("button", name="Disable CVE matching"), scroll=True).click()
        expect(page.get_by_role("button", name="Enable CVE matching")).to_be_visible()
        page.get_by_role("link", name="Relevant intelligence", exact=True).click()
        with_htmx_wait(page, lambda: page.get_by_label("CVE match", exact=True).select_option("yes"))
        expect(page.locator("article[data-story-id]")).to_have_count(1)
        with_htmx_wait(page, lambda: advisory.get_by_role("link", name="Why this matches").click())
        expect(advisory.locator('[data-test-id="asset-cve-match-count"]')).to_have_text("1 CVE match")

        page.goto(url_for("assets.asset_sbom", asset_id=prod_id, _external=True))
        page.get_by_role("link", name="Update SBOM", exact=True).click()
        document = json.loads((SHOWCASE_DIR / SHOWCASE_ASSETS[0]["file"]).read_text())
        document["version"] = 2
        document["components"] = [component for component in document["components"] if component["bom-ref"] != "php83-legacy"]
        for vulnerability in document["vulnerabilities"]:
            vulnerability["affects"] = [affected for affected in vulnerability["affects"] if affected["ref"] != "php83-legacy"]
        self.highlight_element(page.locator('[data-test-id="sbom-file"]')).set_input_files(
            {"name": "portal-prod-retired-legacy.cdx.json", "mimeType": "application/json", "buffer": json.dumps(document).encode()}
        )
        page.get_by_role("button", name="Preview SBOM").click()
        comparison = page.locator('[data-test-id="sbom-comparison"]')
        expect(comparison).to_be_visible(timeout=60_000)
        expect(comparison).to_contain_text("1 removed")
        self.highlight_element(page.get_by_role("button", name="Update asset"), scroll=True).click()
        expect(page).to_have_url(re.compile(f"/assess\\?asset_id={prod_id}"))
        page.goto(url_for("assets.asset_cti", asset_id=prod_id, _external=True))
        expect(page.locator('[data-testid="cti-ioc-row"]')).to_have_count(2)
        expect(page.get_by_role("button", name="Enable CVE matching")).to_be_visible()
        page.goto(url_for("assets.asset", asset_id=prod_id, _external=True))
        expect(page.get_by_label("Tags", exact=True)).to_have_text("production")
        page.get_by_role("link", name="Software inventory", exact=True).click()
        expect(page.locator('[data-test-id="sbom-inventory"]')).not_to_contain_text("8.3.35")
        if sbom_recording:
            self.capture_screenshot(page, str(sbom_recording / "02-updated-inventory.png"))

        page.goto(url_for("assess.assess", asset_match="true", _external=True))
        page.get_by_text("Advanced asset filters", exact=True).click()
        with_htmx_wait(page, lambda: page.get_by_label("CVE match", exact=True).select_option("yes"))
        with_htmx_wait(page, lambda: page.get_by_label("Minimum CVSS").fill("9"))
        with_htmx_wait(page, lambda: page.get_by_label("Maximum CVSS").fill("9.5"))
        with_htmx_wait(page, lambda: page.get_by_label("Maximum CVSS").blur())
        overview = page.locator("article[data-story-id]")
        advisory = overview.filter(has_text=sbom_news_items[1]["title"])
        expect(advisory.locator('[data-test-id="story-matched-assets"]')).to_contain_text("2 matched assets")
        with_htmx_wait(page, lambda: advisory.get_by_role("link", name="Why this matches").click())
        expect(advisory.locator('[data-test-id="asset-matched-host"]')).to_have_count(2)
        expect(advisory.locator('[data-test-id="asset-highest-cvss"]')).to_have_text(["Highest reported CVSS 9.2"] * 2)
        expect(advisory).to_contain_text("portal-prod")
        expect(advisory).to_contain_text("portal-staging")
        expect(advisory).not_to_contain_text("monitoring-prod")
        expect(advisory).to_contain_text("PHP security team")
        if sbom_recording:
            self.capture_screenshot(page, str(sbom_recording / "03-assess-asset-matches.png"))

        unscored_only = page.get_by_label("Only CVE matches without CVSS", exact=True)
        with_htmx_wait(page, lambda: unscored_only.check())
        expect(page.get_by_label("CVE match", exact=True)).to_have_value("yes")
        expect(page.get_by_label("CVE match", exact=True)).to_be_disabled()
        for label in ("Minimum CVSS", "Maximum CVSS"):
            expect(page.get_by_label(label)).to_have_value("")
            expect(page.get_by_label(label)).to_be_disabled()
        expect(page.get_by_label("Software-name match", exact=True)).to_be_enabled()
        expect(page.get_by_label("Asset classification tag", exact=True)).to_be_enabled()
        expect(page.get_by_text("No stories found.", exact=True)).to_be_visible()
        page.reload()
        expect(unscored_only).to_be_checked()
        expect(page.get_by_label("Minimum CVSS")).to_be_disabled()
        with_htmx_wait(page, lambda: unscored_only.uncheck())
        expect(page.get_by_label("CVE match", exact=True)).to_be_enabled()
        expect(page.get_by_label("Minimum CVSS")).to_be_enabled()
        expect(advisory).to_be_visible()
        with_htmx_wait(page, lambda: unscored_only.check())
        with_htmx_wait(page, lambda: page.get_by_label("Asset matches only", exact=True).uncheck())
        expect(unscored_only).not_to_be_checked()
        expect(page.get_by_label("Minimum CVSS")).to_have_value("")
        expect(page.get_by_label("CVE match", exact=True)).to_have_value("any")
        with_htmx_wait(page, lambda: page.get_by_label("Asset matches only", exact=True).check())
        expect(page.get_by_label("Minimum CVSS")).to_be_enabled()
        with_htmx_wait(page, lambda: page.get_by_label("Asset classification tag", exact=True).select_option("production"))
        nginx_story = overview.filter(has_text=sbom_news_items[5]["title"])
        expect(nginx_story.locator('[data-test-id="story-matched-assets"]')).to_contain_text("2 matched assets")
        with_htmx_wait(page, lambda: page.get_by_label("Asset classification tag", exact=True).select_option("staging"))
        expect(nginx_story.locator('[data-test-id="story-matched-assets"]')).to_contain_text("1 matched asset")
        with_htmx_wait(page, lambda: page.get_by_label("CVE match", exact=True).select_option("yes"))
        with_htmx_wait(page, lambda: advisory.get_by_role("link", name="Why this matches").click())
        self.highlight_element(
            advisory.locator('[data-test-id="story-matched-assets"]').get_by_role("link", name="portal-staging", exact=True).first,
            scroll=True,
        ).click()
        expect(page).to_have_url(re.compile(f"/assets/{staging_id}\\?"))
        page.get_by_role("link", name="Software inventory", exact=True).click()
        page.get_by_role("link", name="Back to Assess", exact=True).click()
        expect(page.get_by_label("CVE match", exact=True)).to_have_value("yes")
        expect(page.get_by_label("Asset classification tag", exact=True)).to_have_value("staging")
        with_htmx_wait(page, lambda: advisory.get_by_role("link", name="Why this matches").click())
        supporting = advisory.locator('[data-test-id="asset-supporting-article"]').first
        article_url = supporting.get_attribute("href")
        self.highlight_element(supporting, scroll=True).click()
        expect(page).to_have_url(re.compile(re.escape(article_url) + "$"))
        expect(page.locator("main")).to_contain_text("CVE-2026-109618")
        page.get_by_role("link", name="Back to Assess", exact=True).click()
        expect(page.get_by_label("CVE match", exact=True)).to_have_value("yes")

        page.goto(url_for("assess.assess", asset_id=control_id, _external=True))
        expect(page.locator("article[data-story-id]")).to_have_count(1)
        with_htmx_wait(page, lambda: page.get_by_label("CVE match", exact=True).select_option("yes"))
        expect(page.get_by_text("No stories found.", exact=True)).to_be_visible()

    def test_select_and_place_workload_on_tactical_maps(self, logged_in_page: Page, worker_process, created_sbom_assets):
        allow_requests_passthru()
        page = logged_in_page
        host = f"terrain-{uuid4().hex[:8]}"
        workload = f"{host}/docker/container/web"
        scan = {
            "schema_version": 2,
            "collected_at": "2026-11-10T09:00:00Z",
            "status": "complete",
            "inventory": {"source": host},
            "hosts": [{"id": "h", "alias": host, "collection": {"runtime": "complete"}}],
            "containers": [{"id": "w", "identity": ["name", "web"], "host_id": "h"}],
            "network_namespaces": [],
            "processes": [],
            "endpoints": [],
        }
        page.goto(url_for("assets.sbom_upload", _external=True))
        page.locator("#sbom-file").set_input_files(
            {"name": "terrain.json", "mimeType": "application/json", "buffer": json.dumps(scan).encode()}
        )
        page.get_by_role("button", name="Import", exact=True).click()
        receipt = page.locator("#discovery-progress")
        destination = receipt.get_by_label("Destination group")
        expect(receipt.get_by_role("link", name=host, exact=True).or_(destination)).to_be_visible(timeout=60_000)
        if destination.is_visible():
            destination.select_option(label="Default")
            receipt.get_by_role("button", name="Apply decision").click()
        for name in (host, workload):
            link = receipt.get_by_role("link", name=name, exact=True)
            expect(link).to_be_visible()
            created_sbom_assets[name] = urlparse(link.get_attribute("href")).path.split("/")[-1]

        page.goto(url_for("assets.sbom_upload", _external=True))
        facts = {
            "inventory_hostname": host,
            "ansible_interfaces": ["eth0"],
            "ansible_eth0": {"ipv4": {"address": "192.0.2.3", "prefix": 24}},
            "ansible_date_time": {"iso8601": "2026-11-10T09:00:00Z"},
        }
        page.locator("#sbom-file").set_input_files(
            {"name": f"{host}.json", "mimeType": "application/json", "buffer": json.dumps(facts).encode()}
        )
        page.get_by_role("button", name="Import network facts").click()
        expect(receipt.get_by_role("link", name=host, exact=True)).to_be_visible()
        page.goto(url_for("assets.topology", _external=True))
        page.get_by_label("Network segment", exact=True).select_option(value=f"{host}//192.0.2.0/24")
        expect(page).to_have_url(re.compile("subnet="))
        expect(page.get_by_role("group", name="Asset topology")).to_contain_text("192.0.2.0/24")
        expect(page.get_by_role("table").get_by_role("row")).to_have_count(3)

        with page.context.browser.new_context(java_script_enabled=False, storage_state=page.context.storage_state()) as native:
            tab = native.new_page()
            tab.goto(url_for("assets.geography", search=host, _external=True))
            tab.get_by_role("table").get_by_role("link", name=host, exact=True).click()
            expect(tab.locator("#asset-inspector")).to_contain_text("Synthetic · Vienna")
            expect(tab.get_by_label("Latitude", exact=True)).to_be_empty()
            tab.get_by_label("Latitude", exact=True).fill("48.21")
            tab.get_by_label("Longitude", exact=True).fill("16.37")
            tab.get_by_role("button", name="Save location").click()
            expect(tab.locator("#asset-inspector")).to_contain_text("Explicit location")
            tab.get_by_role("link", name="Network topology", exact=True).click()
            tab.get_by_role("table").get_by_role("link", name=workload, exact=True).click()
            tab.get_by_role("button", name="Mark as cyber key terrain").click()
            expect(tab.get_by_role("button", name="Remove from cyber key terrain")).to_be_visible()

        page.goto(url_for("assets.topology", search=host, _external=True))
        page.get_by_label("Terrain", exact=True).select_option(label="Key terrain only")
        expect(page.get_by_role("table").get_by_role("link", name=host, exact=True)).to_be_visible()
        expect(page.get_by_role("table")).to_contain_text("Supporting key terrain")
        origin = urlparse(page.url).netloc
        page.route("**/*", lambda route: route.continue_() if urlparse(route.request.url).netloc == origin else route.abort())
        map_link = page.get_by_role("link", name="Geographic map", exact=True)
        expect(map_link).to_have_attribute("href", re.compile(r"[?&]key_terrain=true(?:&|$)"))
        map_link.click()
        expect(page.get_by_label("Terrain", exact=True)).to_have_value("true")
        expect(page.locator("table")).to_contain_text(f"Inherited from {host}")
        marker = page.locator(".leaflet-marker-icon")
        expect(marker).to_have_count(1)
        fullscreen = page.get_by_role("button", name="Fullscreen map")
        expect(fullscreen).to_have_attribute("aria-pressed", "false")
        inline_height = page.locator("[data-map]").evaluate("map => map.clientHeight")
        fullscreen.click()
        expect(page.locator("asset-geography:fullscreen")).to_be_visible()
        page.wait_for_function("previous => document.querySelector('[data-map]').clientHeight > previous", arg=inline_height)
        page.get_by_role("button", name="Exit fullscreen").click()
        expect(fullscreen).to_have_attribute("aria-pressed", "false")
        marker.click()
        page.locator(".leaflet-popup").get_by_role("link", name=workload, exact=True).click()
        page.get_by_role("button", name=f"Place {workload} on map").click()
        page.locator("[data-map]").click(position={"x": 180, "y": 120})
        page.get_by_role("button", name="Save location").click()
        page.reload()
        expect(page.locator("#asset-inspector")).to_contain_text("Explicit location")
        page.get_by_role("button", name="Remove from cyber key terrain").click()
        expect(page.get_by_text("No assets match these filters.")).to_be_visible()
        expect(marker).to_have_count(0)
