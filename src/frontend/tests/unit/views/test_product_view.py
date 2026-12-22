import json
import re
from unittest.mock import call, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
import requests
from flask import render_template, render_template_string, url_for
from lxml import html
from models.product import Product, ProductMetadata, ProductTypeChoice, PublisherPreset
from models.report import ReportItem
from pydantic import ValidationError
from responses import matchers

from frontend.cache import add_user_to_cache
from frontend.cache_models import PagingData
from frontend.config import Config
from frontend.views.product_views import ProductView


@pytest.mark.parametrize(
    "url",
    [
        "//evil.example/report",
        "javascript:alert(1)",
        "https://user:password@example.com/report",
        "https://example.com\\@evil.example/report",
        "/reports/good\njavascript:alert(1)",
        "/reports/product-1 ",
        " https://reports.example/product-1",
    ],
)
def test_product_rejects_unsafe_last_published_urls(url):
    with pytest.raises(ValidationError, match="URL is not safe to open"):
        Product(title="Product", product_type_id="product-type-1", last_published_url=url)


@pytest.mark.parametrize("url", ["/reports/product-1", "https://reports.example/product-1"])
def test_product_accepts_safe_last_published_urls(url):
    product = Product(title="Product", product_type_id="product-type-1", last_published_url=url)

    assert product.last_published_url == url


@pytest.mark.parametrize(
    ("last_published_url", "expected_test_id"),
    [
        ("/reports/product-1", "last-published-product-link"),
        (None, "last-published-product-empty"),
    ],
)
def test_product_view_always_shows_last_publication_section(app, last_published_url, expected_test_id):
    product = Product.model_construct(
        id="product-1",
        title="Existing product",
        description="existing",
        product_type_id="product-type-1",
        report_items=[],
        supported_reports=[],
        last_published_url=last_published_url,
        render_result=None,
        mime_type=None,
    )

    with app.test_request_context("/publish/product-1"):
        markup = render_template(
            "publish/product.html",
            product=product,
            product_types=[],
            publishers=[],
            selected_report_items=[],
            supported_reports=[],
            submit_text="Update Product",
            is_edit=True,
            form_action='hx-put="/frontend/publish/product-1"',
        )

    assert 'data-testid="last-published-product"' in markup
    assert f'data-testid="{expected_test_id}"' in markup
    if last_published_url:
        assert f'href="{last_published_url}"' in markup
        assert 'target="_blank"' in markup
        assert 'rel="noopener noreferrer"' in markup


@pytest.mark.parametrize("render_result", [None, "cHJpdmF0ZSBjb250ZW50"])
@pytest.mark.parametrize("warning", ["Some linked reports or stories are restricted, so the render can't be shown or downloaded.", None])
def test_product_view_replaces_render_with_hidden_story_warning(app, render_result, warning):
    product = Product.model_construct(
        id="product-1",
        title="Existing product",
        product_type_id="product-type-1",
        report_items=["report-1"],
        supported_reports=[],
        render_result=render_result,
        render_access_warning=warning,
        report_access_warning="Some linked reports contain stories you are not allowed to read; only title and description can be edited.",
        mime_type="text/plain",
    )

    with app.test_request_context("/publish/product-1", headers={"Accept-Language": "de"}):
        markup = render_template(
            "publish/product.html",
            product=product,
            product_types=[],
            publishers=[],
            selected_report_items=["report-1"],
            supported_reports=[],
            submit_text="Update Product",
            is_edit=True,
            form_action='hx-put="/frontend/publish/product-1"',
        )

    tree = html.fromstring(markup)
    assert "Stories, die du nicht lesen darfst" in tree.get_element_by_id("product-report-access-warning").text_content()
    assert "TLP-Freigabe" in tree.get_element_by_id("product-report-access-help").text_content()
    assert tree.xpath('//button[@aria-label="Warum die Bearbeitung eingeschränkt ist"]')
    assert "Verknüpfte Berichte (gesperrt)" in markup
    if not warning:
        assert not tree.xpath('//*[@data-testid="product-render-access-warning"]')
        assert bool(tree.xpath(f'//iframe[contains(@src, "{render_result}")]')) == bool(render_result)
        return
    assert "weder anzeigen noch herunterladen" in tree.xpath('//*[@data-testid="product-render-access-warning"]')[0].text_content()
    assert not tree.xpath('//*[@data-testid="download-product"]')
    assert not tree.xpath("//iframe")
    if render_result:
        assert render_result not in markup
    assert "Keine Produktausgabe gefunden" not in markup
    assert tree.xpath('//button[@id="render_button"][@disabled]')
    assert tree.xpath('//fieldset[@disabled]//button[contains(., "Manuell veröffentlichen")]')


@pytest.mark.parametrize("render_result", [None, "b2xkIHJlbmRlcg=="])
def test_product_preview_warns_about_failed_render(app, render_result):
    product = Product.model_construct(
        id="product-1",
        title="Existing product",
        product_type_id="product-type-1",
        report_items=["report-1"],
        render_result=render_result,
        render_error="The last render attempt failed. Check that the template fits the linked reports, then render again.",
        mime_type="application/pdf",
    )

    with app.test_request_context("/publish/product-1", headers={"Accept-Language": "de"}):
        tree = html.fromstring(render_template("publish/product_preview.html", product=product))

    warning = tree.xpath('//*[@data-test-id="product-render-error"]')[0]
    assert "Der letzte Versuch, die Ausgabe zu erstellen, ist fehlgeschlagen" in warning.text_content()
    # An older render stays visible below the warning.
    assert bool(tree.xpath(f'//iframe[contains(@src, "{render_result}")]')) == bool(render_result)
    assert ("Keine Produktausgabe gefunden" in tree.text_content()) != bool(render_result)


def test_product_download_streams_core_response(authenticated_client, responses_mock):
    product_id = "product-download-test"
    expected_content = b"binary-product" * 10000
    headers = {
        "Content-Type": "application/pdf",
        "Content-Disposition": 'attachment; filename="core-product.pdf"',
    }
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/publish/products/{product_id}/render",
        body=expected_content,
        headers=headers,
    )

    response = authenticated_client.get(f"/product/{product_id}/download")
    try:
        assert response.status_code == 200
        assert response.is_streamed
        assert response.data == expected_content
        assert response.headers["Content-Type"] == headers["Content-Type"]
        assert response.headers["Content-Disposition"] == headers["Content-Disposition"]
    finally:
        response.close()
    assert responses_mock.calls[0].response.raw.closed

    # Older Core versions can return a task error with HTTP 200 instead of an attachment.
    responses_mock.replace("GET", f"{Config.TARANIS_CORE_URL}/publish/products/{product_id}/render", json={"error": "task detail"})
    failed = authenticated_client.get(f"/product/{product_id}/download")
    assert failed.status_code == 502
    assert "Content-Disposition" not in failed.headers
    assert "task detail" not in failed.text


def test_product_list_hides_restricted_story_counts(authenticated_client, responses_mock):
    items = [
        {"id": "product-1", "title": "Readable", "product_type_id": "type-1", "type": "TEXT_PRESENTER", "story_count": 2},
        {"id": "product-2", "title": "Restricted", "product_type_id": "type-1", "type": "TEXT_PRESENTER", "story_count": None},
    ]
    responses_mock.get(re.compile(rf"{re.escape(Config.TARANIS_CORE_URL)}/publish/products(\?.*)?$"), json={"items": items, "total_count": 2})

    response = authenticated_client.get("/publish")

    assert response.status_code == 200
    tree = html.fromstring(response.data)
    restricted = tree.xpath('//*[@data-testid="restricted-story-count"]')
    assert len(restricted) == 1
    # List cells clip CSS tooltips, so the list relies on the browser's native tooltip.
    assert restricted[0].get("title") == restricted[0].get("aria-label") == "Permission denied story count"
    assert "Restricted" in restricted[0].xpath("string(ancestor::tr)")


def test_product_list_does_not_load_editor_catalogs():
    with patch("frontend.views.product_views.DataPersistenceLayer") as persistence_cls:
        context = ProductView.get_extra_context({"products": []})

    assert context == {"products": []}
    persistence_cls.assert_not_called()


def test_product_view_preselects_report_from_query(app):
    product_type = ProductTypeChoice(id="product-type-1", title="CERT Daily Report")
    report = ReportItem.model_construct(
        id="report-1", title="Selected report", report_item_type_id="report-type-1", stories=["story-1", "story-2"]
    )
    product_instance = Product.model_construct(
        id="product-1",
        title="Existing product",
        description="existing",
        product_type_id="product-type-1",
        report_items=["report-2"],
        supported_reports=[
            {"id": "report-2", "title": "Already selected", "created": "2026-11-06T09:01:07.847773+00:00", "stories": ["s1", "s2", "s3"]}
        ],
    )

    with patch("frontend.views.product_views.DataPersistenceLayer") as persistence_cls:
        persistence = persistence_cls.return_value
        persistence.get_objects.side_effect = [
            [
                PublisherPreset.model_construct(
                    id="publisher-1", name="FTP Publisher", description="Primary FTP publisher", type="FTP_PUBLISHER"
                )
            ],
            [product_type],
        ]
        persistence.get_object.return_value = report

        with app.test_request_context("/publish/product-1?report_id=report-1"):
            context = ProductView.get_extra_context({"product": product_instance})

    assert persistence.get_objects.call_args_list == [
        call(PublisherPreset),
        call(ProductTypeChoice, PagingData(query_params={"report_ids": ["report-1", "report-2"]}).set_fetch_all()),
    ]
    assert context["selected_report_items"] == ["report-2", "report-1"]
    assert context["supported_reports"] == [
        {"id": "report-2", "title": "Already selected", "created": "2026-11-06T09:01:07", "stories": ["s1", "s2", "s3"], "story_count": 3},
        {**report.model_dump(mode="json"), "story_count": 2},
    ]


def test_product_view_uses_core_choices_cached_by_report_selection(app, responses_mock, test_cache_backend):
    report_ids = sorted(str(uuid4()) for _ in range(201))

    def choices(request):
        assert len(request.path_url.encode()) < 4096
        selected = parse_qs(urlsplit(request.url).query)["report_ids"]
        items = [{"id": "common", "title": "Common"}]
        if report_ids[-1] not in selected:
            items.append({"id": "partial", "title": "Supports only part of the selection"})
        return 200, {}, json.dumps({"items": items})

    responses_mock.add_callback("GET", f"{Config.TARANIS_CORE_URL}/publish/product-type-choices", callback=choices)
    product = Product(title="Large product", product_type_id="common", id="0", report_items=[*report_ids, report_ids[0]])
    with app.test_request_context("/publish/0"):
        context = ProductView.get_extra_context({"product": product})
    assert context["product_types"] == [{"id": "common", "name": "Common"}]
    assert context["selected_report_items"] == product.report_items
    request_count = len(responses_mock.calls)
    assert request_count > 1

    with app.test_request_context("/publish/0"):
        cached = ProductView.get_extra_context({"product": product})
    assert cached["product_types"] == context["product_types"]
    assert len(responses_mock.calls) == request_count


def test_product_with_restricted_reports_opens_saves_and_explains_locked_actions(app, authenticated_client, auth_user, responses_mock):
    warning = "Some linked reports are restricted; only title and description can be edited."
    product = {
        "id": "product-1",
        "title": "Limited product",
        "description": "Existing description",
        "product_type_id": "type-1",
        "report_items": ["visible-report", "restricted-report"],
        "report_access_warning": warning,
        "supported_reports": [{"id": "visible-report", "title": "Visible report"}],
        "auto_publish": True,
        "default_publisher": "publisher-1",
    }
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/publish/products/product-1", json=product)
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/publish/product-metadata/product-1", json=product)
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/publish/publisher-presets", json={"items": []})
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/publish/product-type-choices",
        match=[matchers.query_param_matcher({"fetch_all": "true"})],
        json={"items": [{"id": "type-1", "title": "Current product type"}]},
    )
    opened = authenticated_client.get("/publish/product-1?report_id=ignored-report")
    assert opened.status_code == 200
    tree = html.fromstring(opened.data)
    assert warning in tree.get_element_by_id("product-report-access-warning").text_content()
    assert "TLP clearance, or access to linked stories" in tree.get_element_by_id("product-report-access-help").text_content()
    assert tree.xpath('//button[@aria-label="Why editing is limited"][@aria-describedby="product-report-access-help"]')
    assert tree.xpath('//fieldset[@disabled]//select[@name="product_type_id"]')
    assert tree.xpath('//fieldset[@disabled]//button[contains(., "Publish")]')
    assert tree.xpath('//button[@id="render_button"][@disabled]')
    assert tree.xpath('//button[@disabled][contains(., "Create copy")]')
    assert not tree.xpath("//*[@data-product-report-items-enhanced]")
    rows = tree.xpath('//*[@data-testid="locked-report-item"]')
    assert [row.xpath("string(td[1])").strip() for row in rows] == product["report_items"]
    assert rows[0].xpath("string(td[2])").strip() == "Visible report"
    assert [cell.strip() for cell in rows[1].xpath("td[position()>1]//text()") if cell.strip()] == ["🚫"]
    assert rows[1].xpath('.//*[@aria-label="Permission denied story count"]')
    assert tree.xpath('//input[@name="report_items[]"]/@value') == product["report_items"]

    saved_product = {**product, "title": "Updated title", "description": "Updated description"}
    saved = responses_mock.put(
        f"{Config.TARANIS_CORE_URL}/publish/products/product-1",
        json={
            "id": "product-1",
            "product": saved_product,
            "message": "Product details updated. Rendering was skipped because of restricted report content.",
        },
    )
    submitted = {
        item.name: item.value for item in tree.xpath('//form[@id="product_form"]//input[@type="hidden"]') if item.name != "report_items[]"
    }
    submitted.update({"title": "Updated title", "description": "Updated description", "report_items[]": product["report_items"]})
    user = auth_user.model_copy(deep=True)
    user.profile.language = "de"
    add_user_to_cache(user.model_dump(mode="json"))
    with app.app_context():
        response = authenticated_client.put("/publish/product-1", data=submitted, headers={"HX-Request": "true"})
    assert response.status_code == 200
    updated = html.fromstring(response.text)
    assert "Du kannst nur Titel und Beschreibung ändern." in updated.get_element_by_id("product-report-access-warning").text_content()
    assert "keine neue Ausgabe erstellt" in updated.get_element_by_id("notification-message").text_content()
    assert warning not in response.text
    saved_payload = json.loads(saved.calls[0].request.body)
    assert saved_payload["report_items"] == product["report_items"]
    assert saved_payload["auto_publish"] is True
    assert authenticated_client.get("/publish/0?copy_from=product-1").status_code == 403


@pytest.mark.parametrize("report_items", [[], ["report-1", "report-2"]])
def test_product_copy_prefills_only_creation_fields(app, report_items):
    source = Product(
        id="source-product",
        title="Daily report",
        description="Daily summary",
        product_type_id="product-type-1",
        report_items=report_items,
        supported_reports=[{"id": report_id, "title": report_id} for report_id in report_items],
        render_result="cmVuZGVyZWQ=",
        mime_type="text/html",
        last_published_url="/reports/source-product",
        auto_publish=True,
        default_publisher="publisher-1",
    )
    with patch("frontend.views.product_views.DataPersistenceLayer") as persistence_cls:
        persistence = persistence_cls.return_value
        persistence.get_object.return_value = source
        persistence.get_objects.side_effect = [
            [ProductTypeChoice(id="product-type-1", title="Daily")],
            [],
        ]
        with app.test_request_context("/publish/0?copy_from=source-product"):
            context = ProductView.get_create_context()
            markup = render_template("publish/product.html", **context)

    product = context["product"]
    assert product == Product(
        id="0",
        title="Daily report Copy",
        description=source.description,
        product_type_id=source.product_type_id,
        report_items=report_items,
    )
    assert context["selected_report_items"] == report_items
    assert context["supported_reports"] == [{**report, "story_count": 0} for report in source.supported_reports]
    assert context["is_edit"] is False
    assert context["submit_text"] == "Create Product"
    assert "hx-post=" in markup and "hx-put=" not in markup
    assert 'value="Daily report Copy"' in markup
    assert "cmVuZGVyZWQ=" not in markup
    assert "/reports/source-product" not in markup
    assert source.title == "Daily report"
    persistence.get_object.assert_called_once_with(ProductMetadata, "source-product")
    persistence.store_object.assert_not_called()


def test_product_table_actions_link_to_each_product_copy(app):
    with app.test_request_context("/publish"):
        for product_id in ["product-1", "product-2"]:
            markup = render_template_string(
                "{% from 'macros/table.html' import table_actions %}{{ table_actions(actions, item_id, base_url) }}",
                actions=ProductView.get_default_actions(),
                item_id=product_id,
                base_url=ProductView.get_base_route(),
            )
            assert f'href="{url_for("publish.product", product_id="0", copy_from=product_id)}"' in markup
            assert 'aria-label="Create copy"' in markup
            assert f'href="{url_for("publish.product", product_id=product_id)}"' in markup
            assert f'hx-delete="{url_for("publish.product", product_id=product_id)}"' in markup


def test_product_copy_missing_source_returns_not_found(authenticated_client):
    with patch("frontend.views.product_views.DataPersistenceLayer") as persistence_cls:
        persistence_cls.return_value.get_objects.return_value = []
        persistence_cls.return_value.get_object.return_value = None
        response = authenticated_client.get("/publish/0?copy_from=missing")

    assert response.status_code == 404


@pytest.mark.parametrize("mime", ["text/html", "application/json", "text/plain", "application/pdf", "application/zip"])
def test_report_preview_uses_saved_product_output_only(app, authenticated_client, responses_mock, mime):
    product = {
        "id": "daily",
        "title": "Test",
        "product_type_id": "cert",
        "report_items": ["other"],
        "mime_type": mime,
        "render_result": "c2F2ZWQ=",
    }
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/publish/products/daily", json=product)
    response = authenticated_client.get(
        "/publish/daily?report_id=report-1", headers={"HX-Request": "true", "HX-Target": "div#report-product-preview"}
    )
    assert response.status_code == 200
    assert len(responses_mock.calls) == 1
    assert "This Product does not include this Report." in response.text
    tree = html.fromstring(response.text)
    assert not tree.xpath("//form")
    assert tree.xpath('//*[@data-testid="download-product"]/@href') == ["/product/daily/download"]
    assert tree.xpath("//button[@hx-post]/@hx-post") == ["/product/daily/render"]
    if mime == "application/zip":
        assert "not supported" in response.text
        assert not tree.xpath("//iframe")
    elif mime == "application/pdf":
        assert tree.xpath("//iframe/@src") == ["data:application/pdf;base64,c2F2ZWQ="]
    else:
        assert tree.xpath("//template/iframe[@sandbox]/@src") == [f"data:{mime};charset=utf-8;base64,c2F2ZWQ="]


def test_report_preview_rechecks_product_access_and_render(authenticated_client, responses_mock, test_cache_backend):
    product = {"id": "daily", "title": "Test", "product_type_id": "cert", "report_items": ["report-1"], "mime_type": "text/plain"}
    endpoint = f"{Config.TARANIS_CORE_URL}/publish/products/daily"
    headers = {"HX-Request": "true", "HX-Target": "div#report-product-preview"}
    path = "/publish/daily?report_id=report-1"
    responses_mock.get(endpoint, json=product)
    response = authenticated_client.get(path, headers=headers)
    assert "No rendered Product Found" in response.text
    assert "does not include" not in response.text
    responses_mock.post(f"{endpoint}/render", body=requests.Timeout("private detail"))
    failed = authenticated_client.post("/product/daily/render", data={"report_preview": "report-1"})
    assert failed.status_code == 303
    assert failed.location == "/publish/daily?report_preview=report-1"
    preview = authenticated_client.get(failed.location)
    assert "Failed to render Product" in preview.text and "private detail" not in preview.text
    assert html.fromstring(preview.text).xpath('//form[@action="/product/daily/render"]')
    responses_mock.replace("GET", endpoint, json={**product, "render_result": "c2F2ZWQ=", "render_access_warning": "Restricted"})
    response = authenticated_client.get(path, headers=headers)
    assert "Restricted" in response.text and "c2F2ZWQ=" not in response.text
    assert "download-product" not in response.text
    assert html.fromstring(response.text).xpath("//button[@hx-post and @disabled]")
    responses_mock.replace("GET", endpoint, status=403, json={"error": "private detail"})
    denied = authenticated_client.get(path, headers=headers)
    assert denied.status_code == 403
    assert "Product preview unavailable" in denied.text and "private detail" not in denied.text
