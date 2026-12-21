import json
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from flask import render_template_string, url_for
from lxml import html
from models.product import ProductChoice
from models.report import ReportEditor, ReportItem, ReportTypes

from frontend.cache import add_user_to_cache, cache
from frontend.config import Config
from frontend.views.report_views import ReportItemView


@pytest.mark.parametrize("unavailable_status", [None, 403, 404, 503])
def test_report_create_preserves_selected_stories_outside_first_page(
    app, authenticated_client_basic, responses_mock, test_cache_backend, unavailable_status
):
    story_ids = [f"00000000-0000-0000-0000-{index:012d}" for index in range(123, 0, -1)]
    requested_batches = []
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/analyze/report-types", json={"items": []})

    def selected_stories_response(core_request):
        params = parse_qs(urlsplit(core_request.url).query)
        batch = params["story_ids"]
        assert 1 <= len(batch) <= 50
        assert params["limit"] == [str(len(batch))]
        assert params["no_count"] == ["true"]
        requested_batches.append(batch)
        if story_ids[-1] in batch and unavailable_status in (403, 503):
            return unavailable_status, {}, json.dumps({"error": "Stories unavailable"})
        items = [
            {"id": story_id, "title": story_id}
            for story_id in reversed(batch)
            if not (unavailable_status == 404 and story_id == story_ids[-1])
        ]
        return 200, {}, json.dumps({"items": items})

    responses_mock.add_callback("GET", f"{Config.TARANIS_CORE_URL}/assess/stories", callback=selected_stories_response)

    with app.test_request_context():
        target = url_for("analyze.report", report_id="0")
        response = authenticated_client_basic.get(target, query_string={"story_ids": [*story_ids, story_ids[0]]})

    assert response.status_code == (502 if unavailable_status == 503 else unavailable_status or 200)
    assert len(requested_batches) == 3
    assert [story_id for batch in requested_batches for story_id in batch] == story_ids
    if unavailable_status:
        return
    tree = html.fromstring(response.get_data(as_text=True))
    assert tree.xpath('//form[@id="report_form"]//input[@name="stories[]"]/@value') == story_ids


def test_report_view_renders_access_denied_page_when_core_returns_403(app, authenticated_client_basic, responses_mock):
    report_id = "12676a74-0850-4eef-971b-a4efd9d526e6"
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/analyze/report-editors/{report_id}",
        json={"error": f"User 2 is not allowed to read Report {report_id}"},
        status=403,
        content_type="application/json",
    )

    with app.test_request_context():
        response = authenticated_client_basic.get(url_for("analyze.report", report_id=report_id))

    assert response.status_code == 403
    html = response.get_data(as_text=True)
    assert "403 - Access denied" in html


def test_report_editor_renders_summary_and_product_choices(app, authenticated_client_basic, auth_user, auth_user_basic, responses_mock):
    report_id = "8124ae6f-3c85-49b4-93a1-9f3dc6516310"
    tlp_options_xpath = '//select[@name="attributes[tlp-1]"]/option/@value'
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/analyze/report-editors/{report_id}",
        json={
            "id": report_id,
            "title": "Summary report",
            "revision": 4,
            "report_item_type_id": "type-1",
            "grouped_attributes": [
                {
                    "title": "Meta",
                    "attributes": [
                        {"id": "tlp-1", "title": "TLP", "type": "TLP", "value": "clear"},
                        {
                            "id": "story-attr",
                            "title": "Referenced stories",
                            "type": "STORY",
                            "value": "hidden-1,story-1",
                            "render_data": {"story_choices": [{"id": "story-1"}, {"id": "hidden-1"}, {"id": "hidden-2"}]},
                        },
                    ],
                }
            ],
            "stories": ["story-1", "hidden-1", "hidden-2"],
            "story_context": {
                "story-1": {"id": "story-1", "title": "Linked story", "summary": "Story summary", "links": ["https://example.org/story"]},
            },
            "used_story_ids": ["hidden-1", "story-1"],
        },
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/analyze/report-types",
        json={"items": [{"id": "type-1", "title": "Report type"}]},
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/publish/product-choices",
        json={"items": [{"id": "product-1", "title": "Existing product", "product_type_title": "Product type"}]},
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/discussions/report/{report_id}?preview=true",
        json={"parent": {"id": report_id, "title": "Summary report"}, "items": [], "total_count": 0},
    )

    with app.test_request_context():
        response = authenticated_client_basic.get(url_for("analyze.report", report_id=report_id))

    assert response.status_code == 200
    markup = response.get_data(as_text=True)
    assert "Summary report" in markup
    assert "Linked story" in markup
    assert "Story summary" in markup
    assert "Existing product (Product type)" in markup
    tree = html.fromstring(markup)
    assert tree.xpath('//input[@name="revision"]/@value') == ["4"]
    restricted_notice = tree.xpath('//*[@data-testid="report-restricted-stories"]')[0]
    assert "Restricted stories" in restricted_notice.text_content()
    assert tree.xpath('//*[@data-testid="report-stories"]//code/text()') == ["hidden-1", "hidden-2"]
    # Every linked story is submitted, but only readable ones get titles and links.
    assert tree.xpath('//input[@name="stories[]"]/@value') == ["story-1", "hidden-1", "hidden-2"]
    assert tree.xpath('//*[@data-testid="report-stories"]//a[contains(@href, "/story/")]/text()') == ["Linked story"]
    # Story attributes only carry IDs; readable stories are labeled with their title, the others with their ID.
    story_options = tree.xpath('//select[@id="attribute_story_story-attr"]/option')
    assert [(option.get("value"), option.text_content().strip(), option.get("selected") is not None) for option in story_options] == [
        ("hidden-1", "hidden-1", True),
        ("story-1", "Linked story", True),
        ("hidden-2", "hidden-2", False),
    ]

    # Reloaded metadata is newer than the rejected draft. Resubmission must keep the original revision.
    write = responses_mock.put(f"{Config.TARANIS_CORE_URL}/analyze/report-items/{report_id}", json={"error": "Report changed"}, status=409)
    # An editor left open during an upgrade must never save an obsolete button action.
    for action in ({"layout_switch": "stacked"}, {"remove_story_id": "hidden-1"}, {"remove_all_stories": "1"}):
        stale = authenticated_client_basic.post(
            f"/report/{report_id}", data={"title": "Draft", "revision": "3", "stories[]": ["story-1", "hidden-1"], **action}
        )
        assert write.call_count == 0
        assert stale.status_code == 400
        assert "Nothing was saved" in stale.text
        assert html.fromstring(stale.text).xpath('//input[@name="title"]/@value') == ["Draft"]
    retry = authenticated_client_basic.post(
        f"/report/{report_id}",
        data={
            "title": "My edits",
            "revision": "3",
            "completed": "true",
            "stories[]": ["", "story-1", "hidden-1"],
            "attributes[story-attr][]": ["", "story-1", "hidden-1"],
        },
    )
    assert retry.status_code == 409
    payload = json.loads(write.calls[0].request.body)
    assert payload["revision"] == 3
    assert payload["completed"] is True
    assert payload["stories"] == ["story-1", "hidden-1"]
    assert payload["attributes"] == {"story-attr": "story-1,hidden-1"}
    retry_tree = html.fromstring(retry.text)
    assert retry_tree.xpath('//input[@name="revision"]/@value') == ["3"]
    assert retry_tree.xpath('//input[@name="title"]/@value') == ["My edits"]
    assert retry_tree.xpath('//a[@target="_blank"]/@href').count(f"/report/{report_id}") == 1
    assert retry_tree.xpath('//input[@name="stories[]"]/@value') == ["story-1", "hidden-1"]
    assert retry_tree.xpath('//*[@data-testid="report-stories"]//a[contains(@href, "/story/")]/text()') == ["Linked story"]
    assert retry_tree.xpath('//*[@data-testid="report-stories"]//code/text()') == ["hidden-1"]
    assert retry_tree.xpath('//select[@name="completed"]/option[@selected]/@value') == ["true"]
    assert retry_tree.xpath("//select[@multiple]/option[@selected]/@value") == ["story-1", "hidden-1"]

    reader = auth_user_basic.model_copy(deep=True)
    reader.permissions = ["ANALYZE_ACCESS"]
    reader.profile.language = "de"
    reader.allowed_tlp_levels = auth_user.allowed_tlp_levels
    cache.clear()
    add_user_to_cache(reader.model_dump(mode="json"))
    choices_url = f"{Config.TARANIS_CORE_URL}/publish/product-choices"
    responses_mock.replace("GET", choices_url, json={"error": "Forbidden"}, status=403)
    with app.app_context():
        response = authenticated_client_basic.get(f"/report/{report_id}")
    assert response.status_code == 200
    assert "Summary report" in response.text
    assert "Linked story" in response.text
    assert "Kommentar hinzufügen" in response.text
    tree = html.fromstring(response.text)
    restricted_notice = tree.xpath('//*[@data-testid="report-restricted-stories"]')[0]
    assert "Eingeschränkte Stories werden nur mit ihrer ID angezeigt." in restricted_notice.text_content()
    assert not tree.xpath('//*[@data-testid="report-publish-button" or @data-testid="report-publish-dialog"]')
    assert tree.xpath(tlp_options_xpath) == ["clear", "green", "amber", "amber+strict", "red"]
    assert len([call for call in responses_mock.calls if call.request.url.split("?")[0] == choices_url]) == 1

    responses_mock.replace("PUT", f"{Config.TARANIS_CORE_URL}/analyze/report-items/{report_id}", json={"error": "Invalid edit"}, status=400)

    # A failed report-types request must not revert the submitted values applied to the reloaded editor.
    cache.clear()
    add_user_to_cache(auth_user_basic.model_dump(mode="json"))
    responses_mock.replace("GET", f"{Config.TARANIS_CORE_URL}/analyze/report-types", body=requests.ConnectionError("unreachable"))
    no_types = authenticated_client_basic.post(
        f"/report/{report_id}", data={"title": "Draft title", "stories[]": ["", "story-1", "hidden-1"]}
    )
    assert no_types.status_code == 400
    no_types_tree = html.fromstring(no_types.text)
    assert no_types_tree.xpath('//input[@name="title"]/@value') == ["Draft title"]
    assert no_types_tree.xpath('//input[@name="stories[]"]/@value') == ["story-1", "hidden-1"]

    # If Core can't reload the editor either, the submitted title and story selection, including a removal, are kept.
    editor_url = f"{Config.TARANIS_CORE_URL}/analyze/report-editors/{report_id}"
    responses_mock.replace("GET", editor_url, json={"error": "Unavailable"}, status=503)
    story_lookup = responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/stories", json={"error": "Unavailable"}, status=503)
    draft = {
        "title": "Draft title",
        "revision": "3",
        "stories[]": ["", "story-1", "hidden-1"],
        "attributes[tlp-1]": "amber",
    }
    unreloaded = authenticated_client_basic.post(f"/report/{report_id}", data=draft)
    assert unreloaded.status_code == 400
    unreloaded_tree = html.fromstring(unreloaded.text)
    assert unreloaded_tree.xpath('//input[@name="title"]/@value') == ["Draft title"]
    assert unreloaded_tree.xpath('//input[@name="stories[]"]/@value') == ["story-1", "hidden-1"]
    assert unreloaded_tree.xpath('//*[@data-testid="report-unavailable-stories"]')
    assert unreloaded_tree.xpath('//*[@data-testid="report-stories"]//code/text()') == ["story-1", "hidden-1"]
    assert not unreloaded_tree.xpath('//*[@data-testid="report-restricted-stories"]')

    responses_mock.replace("GET", editor_url, json={"error": "Forbidden"}, status=403)
    denied = authenticated_client_basic.post(f"/report/{report_id}", data=draft)
    assert denied.status_code == 403
    denied_tree = html.fromstring(denied.text)
    assert denied_tree.xpath('//input[@name="title"]/@value') == ["Draft title"]
    assert denied_tree.xpath('//input[@name="revision"]/@value') == ["3"]
    assert denied_tree.xpath('//input[@name="attributes[tlp-1]"]/@value') == ["amber"]
    assert denied_tree.xpath('//input[@name="stories[]"]/@value') == ["story-1", "hidden-1"]
    assert "Linked story" not in denied.text and "Summary report" not in denied.text
    assert story_lookup.call_count == 1


def test_report_diff_view_renders_compare_payload(app, authenticated_client_basic, responses_mock):
    report_id = "report-1"
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/analyze/report-items/{report_id}/revisions/1",
        json={
            "id": "revision-1",
            "revision": 1,
            "created_at": "2026-03-12T10:00:00",
            "created_by": "alice",
            "created_by_id": "user-1",
            "note": "created",
            "data": {
                "title": "Report Draft",
                "completed": False,
                "stories": ["story-1"],
                "grouped_attributes": [
                    {
                        "title": "Summary",
                        "attributes": [{"title": "Threat", "type": "STORY", "value": "story-1"}],
                    }
                ],
            },
        },
        status=200,
        content_type="application/json",
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/analyze/report-items/{report_id}/revisions/2",
        json={
            "id": "revision-2",
            "revision": 2,
            "created_at": "2026-03-12T11:00:00",
            "created_by": "bob",
            "created_by_id": "user-2",
            "note": "update",
            "data": {
                "title": "Report Final",
                "completed": True,
                "stories": ["story-2"],
                "grouped_attributes": [
                    {
                        "title": "Summary",
                        "attributes": [{"title": "Threat", "type": "STORY", "value": "story-2"}],
                    }
                ],
            },
        },
        status=200,
        content_type="application/json",
    )

    with app.test_request_context():
        response = authenticated_client_basic.get(url_for("analyze.report_diff", report_id=report_id, from_rev=1, to_rev=2))

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Changes:" in html
    assert "Report Final" in html
    assert "Summary" in html
    assert "bg-success/20 text-success" in html
    assert "bg-error/20 text-error" in html


def test_report_diff_view_shows_no_changes_state(app, authenticated_client_basic, responses_mock):
    report_id = "report-1"
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/analyze/report-items/{report_id}/revisions/1",
        json={
            "id": "revision-1",
            "revision": 1,
            "created_at": "2026-03-12T10:00:00",
            "created_by": "alice",
            "created_by_id": "user-1",
            "note": "created",
            "data": {"title": "Report title", "completed": False, "stories": [], "grouped_attributes": []},
        },
        status=200,
        content_type="application/json",
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/analyze/report-items/{report_id}/revisions/2",
        json={
            "id": "revision-2",
            "revision": 2,
            "created_at": "2026-03-12T11:00:00",
            "created_by": "bob",
            "created_by_id": "user-2",
            "note": "update",
            "data": {"title": "Report title", "completed": False, "stories": [], "grouped_attributes": []},
        },
        status=200,
        content_type="application/json",
    )

    with app.test_request_context():
        response = authenticated_client_basic.get(url_for("analyze.report_diff", report_id=report_id, from_rev=1, to_rev=2))

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "No changes detected between these revisions." in html


def test_report_delete_actions_target_notification_bar_on_error(app):
    with app.test_request_context():
        markup = render_template_string(
            '{% from "macros/buttons.html" import action_button %}'
            '{% for action in actions %}{{ action_button(action, "report-1") }}{% endfor %}',
            actions=ReportItemView.get_report_actions(),
        )

    tree = html.fromstring(markup)
    delete_button = tree.xpath('//button[@aria-label="Delete"]')[0]
    for status in ("400", "4xx", "5xx"):
        assert delete_button.get(f"hx-status:{status}") == "target:#notification-bar"
    assert delete_button.get("hx-target-error") is None
    assert delete_button.get("hx-target") == "#report"
    assert delete_button.get("hx-swap") == "outerHTML"
    form = delete_button.getparent()
    assert form.get("method") == "post"
    assert form.get("action") == delete_button.get("hx-delete") == "/report/report-1"
    assert form.xpath('./input[@name="_action" and @value="delete"]')
    assert form.xpath('./input[@name="csrf_token"]')
    assert tree.xpath('//button[@aria-label="Clone Report" and @type="button"]')


def test_story_view_renders_access_denied_page_when_core_returns_403(app, authenticated_client_basic, responses_mock):
    story_id = "12676a74-0850-4eef-971b-a4efd9d526e6"
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories/{story_id}",
        json={"error": f"User 2 is not allowed to read Story {story_id}"},
        status=403,
        content_type="application/json",
    )

    with app.test_request_context():
        response = authenticated_client_basic.get(url_for("assess.story", story_id=story_id))

    assert response.status_code == 403
    html = response.get_data(as_text=True)
    assert "403 - Access denied" in html


def test_report_update_response_fetches_saved_report_when_core_response_only_contains_id(app, monkeypatch):
    saved_report_id = "8124ae6f-3c85-49b4-93a1-9f3dc6516310"
    saved_report = ReportItem.model_construct(id=saved_report_id, title="test title", report_item_type_id="report-type-1")

    def mock_get_object(_self, model, object_id):
        assert model is ReportEditor
        assert object_id == saved_report_id
        return saved_report

    def mock_get_objects(_self, model, *args, **kwargs):
        if model is ProductChoice:
            return []
        assert model is ReportTypes
        return [ReportTypes.model_construct(id="report-type-1", title="CERT Report")]

    monkeypatch.setattr("frontend.views.report_views.DataPersistenceLayer.get_object", mock_get_object)
    monkeypatch.setattr("frontend.views.report_views.DataPersistenceLayer.get_objects", mock_get_objects)

    with app.test_request_context("/report/0"):
        persisted_object_id, model_instance, response_message = ReportItemView.resolve_update_response(
            "0", {"id": saved_report_id, "message": "Report item created"}
        )
        context = ReportItemView.get_update_context(
            "0",
            model_instance=model_instance,
            response_message=response_message,
            form_action_object_id=persisted_object_id,
        )

    assert context["report"].id == saved_report_id
    assert context["report"].title == "test title"
    assert context["submit_text"] == "Update Report"
    assert context["form_action"].endswith(f"/report/{saved_report_id}")


def test_report_create_post_renders_saved_report_when_core_response_only_contains_id(
    app, authenticated_client_basic, monkeypatch, responses_mock
):
    saved_report_id = "8124ae6f-3c85-49b4-93a1-9f3dc6516310"
    saved_report = ReportItem.model_construct(id=saved_report_id, title="test title", report_item_type_id="report-type-1")

    responses_mock.post(
        f"{Config.TARANIS_CORE_URL}/analyze/report-items",
        json={"id": saved_report_id, "message": "Report item created"},
        status=200,
        content_type="application/json",
    )

    def mock_get_object(_self, model, object_id):
        assert model is ReportEditor
        assert object_id == saved_report_id
        return saved_report

    def mock_get_objects(_self, model, *args, **kwargs):
        if model is ProductChoice:
            return []
        assert model is ReportTypes
        return [ReportTypes.model_construct(id="report-type-1", title="CERT Report")]

    monkeypatch.setattr("frontend.views.report_views.DataPersistenceLayer.get_object", mock_get_object)
    monkeypatch.setattr("frontend.views.report_views.DataPersistenceLayer.get_objects", mock_get_objects)

    with app.test_request_context():
        response = authenticated_client_basic.post(
            url_for("analyze.report", report_id="0"),
            data={"title": "test title", "report_item_type_id": "report-type-1"},
            headers={"HX-Request": "true"},
        )

    assert response.status_code == 204
    assert response.headers["HX-Redirect"].endswith(f"/report/{saved_report_id}")

    warning = "Report saved. Automatic publishing could not be scheduled for all linked products."
    responses_mock.put(f"{Config.TARANIS_CORE_URL}/analyze/report-items/{saved_report_id}", json={"id": saved_report_id, "warning": warning})
    response = authenticated_client_basic.put(
        f"/report/{saved_report_id}",
        data={"title": "Changed", "report_item_type_id": "report-type-1"},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 204
    with authenticated_client_basic.session_transaction() as session:
        assert ("warning", warning) in session["_flashes"]


def test_report_save_clears_last_story_and_placements(authenticated_client_basic, responses_mock):
    saved = responses_mock.put(f"{Config.TARANIS_CORE_URL}/analyze/report-items/report-1", json={"id": "report-1"})
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/analyze/report-editors/report-1", json={"id": "report-1"})
    response = authenticated_client_basic.post(
        "/report/report-1", data={"revision": "2", "stories[]": "", "attributes[news][]": "", "attributes[vulns][]": ""}
    )
    assert response.location.endswith("/report/report-1")
    payload = json.loads(saved.calls[0].request.body)
    assert payload["revision"] == 2
    assert payload["stories"] == []
    assert payload["attributes"] == {"news": "", "vulns": ""}
