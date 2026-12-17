import json
from io import BytesIO
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse
from uuid import UUID

import pytest
from flask import render_template, render_template_string, url_for
from lxml import html
from models.assess import FilterLists, Story, StoryUpdatePayload
from models.user import AssessSavedFilter
from requests import RequestException
from werkzeug.datastructures import MultiDict
from werkzeug.exceptions import Forbidden

from frontend.cache import add_user_to_cache, cache
from frontend.config import Config
from frontend.views.story_views import ASSESS_SAVED_FILTER_SESSION_KEY, StoryView


def expected_search_trigger(input_id: str) -> str:
    return f"input changed delay:500ms from:#{input_id}, search from:#{input_id}"


def test_tag_suggestions_preserve_search_query_and_upstream_order(authenticated_client, responses_mock):
    query = "USA & 50%_#"
    suggestions = [{"name": query, "story_count": 9}, {"name": "USA & 50%_# partial", "story_count": 1}]
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/taglist", json=suggestions)

    response = authenticated_client.get(url_for("assess.get_tags"), query_string={"q": query})

    assert response.status_code == 200
    buttons = html.fromstring(response.text).xpath("//button")
    assert [button.get("title") for button in buttons] == [tag["name"] for tag in suggestions]
    assert [button.xpath('.//span[@data-test-id="tag-suggestion-name"]/text()')[0] for button in buttons] == [
        tag["name"] for tag in suggestions
    ]
    counts = [button.xpath('.//span[@data-test-id="tag-suggestion-count"]')[0] for button in buttons]
    assert [count.text for count in counts] == ["9", "1"]
    assert [count.get("aria-label") for count in counts] == ["9 matching stories", "1 matching story"]
    assert parse_qs(urlparse(responses_mock.calls[-1].request.url).query) == {"search": [query]}


def test_news_item_order_returns_local_safe_error_when_core_is_unavailable(authenticated_client_basic, responses_mock, htmx_header):
    responses_mock.put(
        f"{Config.TARANIS_CORE_URL}/assess/stories/story-1/news-item-order",
        body=RequestException("private connection details"),
    )
    response = authenticated_client_basic.post(
        "/story/story-1/news-item-order",
        headers=htmx_header,
        data={"news_item_ids": ["item-2", "item-1"], "expected_news_item_ids": ["item-1", "item-2"]},
    )
    assert response.status_code == 503
    assert b"Unable to save news item order" in response.data
    assert b"private connection details" not in response.data
    assert b"story-edit-form" not in response.data


def mock_story_for_edit(responses_mock, story_payload: dict):
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/filter-lists",
        json={"tags": [], "sources": [], "groups": []},
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories/{story_payload['id']}",
        json=story_payload,
    )


def test_story_details_share_filter_lists_only_within_each_request(authenticated_client, auth_user, responses_mock, monkeypatch):
    monkeypatch.setattr(cache, "client", None)
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/users", json=auth_user.model_dump(mode="json"))
    story_payload = story_with_news_item_tags()
    mock_story_for_edit(responses_mock, story_payload)
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/bookmarks", json={"items": [], "total_count": 0})
    filter_url = f"{Config.TARANIS_CORE_URL}/assess/filter-lists"

    responses_mock.replace("GET", filter_url, json={"sources": [{"id": "manual", "name": "First source"}], "tags": [], "groups": []})
    first = authenticated_client.get(url_for("assess.story", story_id=story_payload["id"]))
    assert first.status_code == 200
    assert "First source" in first.text
    assert len([call for call in responses_mock.calls if call.request.url == filter_url]) == 1

    responses_mock.replace("GET", filter_url, json={"sources": [{"id": "manual", "name": "Updated source"}], "tags": [], "groups": []})
    second = authenticated_client.get(url_for("assess.story", story_id=story_payload["id"]))
    assert second.status_code == 200
    assert "Updated source" in second.text
    assert len([call for call in responses_mock.calls if call.request.url == filter_url]) == 2


@pytest.mark.parametrize("htmx", [True, False])
def test_assess_upstream_failure_returns_safe_error_page(authenticated_client, responses_mock, htmx_header, htmx):
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/stories", body=RequestException("private upstream details"))
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/filter-lists", json={"sources": [], "tags": [], "groups": []})
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/bookmarks", json={"items": [], "total_count": 0})
    response = authenticated_client.get(url_for("assess.assess"), headers=htmx_header if htmx else {})
    assert response.status_code == 502
    assert "Unable to load stories. Please try again." in response.text
    assert "private upstream details" not in response.text
    if htmx:
        tree = html.fromstring(response.text)
        assert tree.tag == "section" and tree.get("id") == "notification-bar"
        assert tree.get("hx-swap-oob") is None

        responses_mock.post(f"{Config.TARANIS_CORE_URL}/assess/stories/bulk_action", json={"message": "Stories updated"})
        response = authenticated_client.post(
            url_for("assess.bulk_action"), headers=htmx_header, data={"action": "read", "value": "true", "story_ids": ["story-1"]}
        )
        assert response.status_code == 502
        tree = html.fromstring(response.text)
        assert tree.tag == "section" and tree.get("id") == "notification-bar"
        assert tree.get("hx-swap-oob") is None
        assert "Unable to load stories. Please try again." in tree.text_content()
        assert "Stories updated" not in tree.text_content()
        assert "private upstream details" not in tree.text_content()

        for endpoint in ("assess.story_details", "assess.story_actions"):
            response = authenticated_client.get(url_for(endpoint, story_id="story-1"), headers=htmx_header)
            assert response.status_code == 502
            tree = html.fromstring(response.text)
            assert tree.tag == "section" and tree.get("id") == "notification-bar"
            assert tree.get("hx-swap-oob") is None
            assert "Unable to load story. Please try again." in tree.text_content()
            assert "private upstream details" not in tree.text_content()


@pytest.mark.parametrize(
    ("return_url", "expected_return"),
    [
        (None, "/assess"),
        ("/assess?search=example&tags=one&tags=two&page=2&read=", "/assess?search=example&tags=one&tags=two&page=2"),
        ("https://example.com/assess", "/assess"),
        ("//example.com/assess", "/assess"),
        ("//[invalid", "/assess"),
        ("/publish", "/assess"),
    ],
)
def test_story_assess_return_navigation(authenticated_client, responses_mock, return_url, expected_return):
    story = story_with_news_item_tags()
    mock_story_for_edit(responses_mock, story)
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/stories", json={"items": [story]})
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/bookmarks", json={"items": [], "total_count": 0})
    responses_mock.patch(f"{Config.TARANIS_CORE_URL}/assess/stories/story-1", json={"message": "Story updated"})

    response = authenticated_client.get(url_for("assess.story", story_id="story-1", assess_url=return_url))
    assert {"HX-Request", "HX-Target"} <= set(response.vary)
    tree = html.fromstring(response.text)
    assert tree.xpath('//*[@data-test-id="back-to-assess"]/@href') == [expected_return]
    menu_url = tree.xpath('//*[@data-testid="story-actions-menu"]/@hx-get')[0]
    current_url = url_for("assess.story", story_id="story-1", _external=True)
    actions = authenticated_client.get(menu_url, headers={"HX-Request": "true", "HX-Current-URL": current_url})
    delete_action = html.fromstring(actions.text).xpath('//*[@data-testid="delete-story"]')[0]
    assert tree.xpath("//*[@id=$target]", target=delete_action.get("hx-target").removeprefix("#"))
    edit_url = tree.xpath('//*[@data-testid="edit-story"]/@href')[0]
    response = authenticated_client.get(edit_url)
    tree = html.fromstring(response.text)
    assert tree.xpath('//*[@data-test-id="back-to-assess"]/@href') == [expected_return]

    form_action = tree.xpath('//form[@id="story-edit-form"]/@action')[0]
    response = authenticated_client.post(
        form_action,
        data={"title": "Updated title"},
        headers={"HX-Request": "true", "HX-Current-URL": f"http://localhost{edit_url}"},
    )
    assert response.status_code == 200
    tree = html.fromstring(response.text)
    assert tree.xpath('//*[@data-test-id="back-to-assess"]/@href') == [expected_return]

    response = authenticated_client.post(form_action, data={"title": "Updated title"})
    assert response.status_code == 302
    response = authenticated_client.get(response.headers["Location"])
    tree = html.fromstring(response.text)
    assert tree.xpath('//*[@data-test-id="back-to-assess"]/@href') == [expected_return]

    responses_mock.delete(f"{Config.TARANIS_CORE_URL}/assess/story/story-1", json={"message": "Story deleted"})
    response = authenticated_client.delete(delete_action.get("hx-delete"), headers={"HX-Request": "true", "HX-Current-URL": current_url})
    assert response.headers["HX-Redirect"] == url_for("assess.assess")


@pytest.mark.parametrize(
    "status, payload, message",
    [
        (200, {"message": "Executing Bot scheduled"}, "Executing Bot scheduled"),
        (404, {"error": "Bot not found"}, "Bot not found"),
        (503, {"error": "Queue is disabled"}, "Queue is disabled"),
    ],
)
def test_story_bot_action_returns_only_notification(authenticated_client, responses_mock, htmx_header, status, payload, message):
    responses_mock.post(f"{Config.TARANIS_CORE_URL}/assess/stories/botactions", json=payload, status=status)
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/health",
        json={"healthy": True, "services": {"database": "up", "seed_data": "up", "broker": "up", "workers": "up"}},
    )

    response = authenticated_client.post(
        url_for("assess.story_trigger_bot", story_id="story-1"),
        headers=htmx_header,
        data={"bot_id": "summary_bot"},
    )
    assert response.status_code == status
    assert message in response.text
    tree = html.fromstring(response.text)
    assert tree.tag == "section"
    assert tree.get("id") == "notification-bar"
    assert tree.get("hx-swap-oob") is None
    assert b"story-edit-form" not in response.data


def story_with_news_item_tags() -> dict:
    return {
        "id": "story-1",
        "title": "Tagged Story",
        "can_edit": True,
        "description": "Story description",
        "summary": "Story summary",
        "comments": "Story comment",
        "attributes": [],
        "news_items": [
            {
                "id": "news-1",
                "story_id": "story-1",
                "title": "Tagged News Item",
                "content": "News item content",
                "source": "manual",
                "osint_source_id": "manual",
                "tags": [{"name": "item-tag", "tag_type": "actor"}],
            }
        ],
    }


@pytest.mark.parametrize(
    "source_ids, expected_sources",
    [
        ([], []),
        (["a"], ["a"]),
        (["b", "a", "b", "a", "a"], ["b", "a"]),
        (["a", "b", "c", "d", "e"], ["a", "b", "c", "d", "e"]),
        (["b", "a", "b", "a", "a", "a"], ["a", "b"]),
        (["a", "b", "c", "d", "e", "f", "f", "e", "f"], ["f", "e", "a", "b", "c"]),
        (["missing", "missing", "a", "b", "c", "d", "e", "f"], ["a", "b", "c", "d", "e"]),
        (["missing"], []),
    ],
)
def test_story_card_shows_distinct_top_source_icons(authenticated_client, responses_mock, source_ids, expected_sources):
    story_payload = story_with_news_item_tags()
    story_payload["news_items"] = [
        {
            "id": f"news-{index}",
            "story_id": story_payload["id"],
            "osint_source_id": source_id,
            "source": f"Original source {source_id}",
            "content": "News content",
            "link": "data:text/plain,unexpected",
        }
        for index, source_id in enumerate(source_ids)
    ]
    story_payload["links"] = ["https://[malformed"]
    mock_story_for_edit(responses_mock, story_payload)
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/bookmarks", json={"items": [], "total_count": 0})
    responses_mock.replace(
        "GET",
        f"{Config.TARANIS_CORE_URL}/assess/filter-lists",
        json={
            "tags": [],
            "groups": [],
            "sources": [
                {"id": source_id, "name": f"Source {source_id}", "icon": "aWNvbg==" if source_id == "a" else None} for source_id in "abcdef"
            ],
        },
    )

    assess_url = url_for("assess.assess", source="f", tags=["tag-one", "tag-two"], language="en", read="false", page=3)
    response = authenticated_client.get(url_for("assess.story", story_id=story_payload["id"], assess_url=assess_url))

    assert response.status_code == 200
    tree = html.fromstring(response.text)
    assert not tree.xpath('//a[@href="https://[malformed" or @href="data:text/plain,unexpected"]')
    expected_item_sources = [
        f"Source · Source {source_id}" if source_id in "abcdef" else f"Source · Original source {source_id}" for source_id in source_ids
    ]
    assert [badge.text_content().strip() for badge in tree.xpath('//*[@data-test-id="news-item-source"]')] == expected_item_sources

    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/stories", json={"items": [story_payload]})
    details = authenticated_client.get(url_for("assess.story_details", story_id=story_payload["id"]))
    assert details.status_code == 200
    assert 'href="data:text/plain,unexpected"' not in details.text
    detail_sources = html.fromstring(details.text).xpath('//*[@data-test-id="news-item-source"]')
    assert [badge.text_content().strip() for badge in detail_sources] == expected_item_sources

    source_icons = tree.xpath('//*[@data-test-id="story-source-icons"]')
    if not expected_sources:
        assert not source_icons
        return
    icons = source_icons[0]
    assert icons.xpath("./*/@data-tip") == [f"Source {source_id}" for source_id in expected_sources]
    assert icons.xpath("./*/a/@tabindex") == ["0"] * len(expected_sources)
    assert "Source" not in icons.text_content()
    assert icons.xpath("./*/a/img/@alt | ./*/a/span/@aria-label") == [f"Source {source_id}" for source_id in expected_sources]
    for source_id, link in zip(expected_sources, icons.xpath("./*/a"), strict=True):
        parsed = urlparse(link.get("href"))
        assert parsed.path == url_for("assess.assess")
        assert parse_qs(parsed.query) == {
            "source": list(dict.fromkeys(["f", source_id])),
            "tags": ["tag-one", "tag-two"],
            "language": ["en"],
            "read": ["false"],
        }
    if "a" in expected_sources:
        assert icons.xpath('./*/a/img[@alt="Source a"]/@src') == [url_for("assess.source_icon", source_id="a")]

    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/stories", json={"items": [story_payload], "total_count": 1})
    filtered_list = authenticated_client.get(
        assess_url,
        headers={
            "HX-Request": "true",
            "HX-Target": "story-list",
            "HX-Current-URL": url_for("assess.assess", search="old search", source="a", _external=True),
        },
    )
    assert filtered_list.status_code == 200
    assert html.fromstring(filtered_list.text).xpath('//*[@data-test-id="story-source-icons"]/*/a/@href') == icons.xpath("./*/a/@href")


def test_expanded_story_details_show_news_item_published_dates(authenticated_client, responses_mock):
    story_payload = story_with_news_item_tags()
    story_payload["news_items"] = [
        {**story_payload["news_items"][0], "id": "news-1", "published": "2026-01-03T12:30:00"},
        {**story_payload["news_items"][0], "id": "news-2", "title": "Second news item", "published": "2026-02-04T08:15:00"},
    ]
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/stories", json={"items": [story_payload]})
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/filter-lists", json={"sources": [], "tags": [], "groups": []})

    response = authenticated_client.get(url_for("assess.story_details", story_id=story_payload["id"]))

    assert response.status_code == 200
    badges = html.fromstring(response.text).xpath('//*[@data-test-id="news-item-published"]')
    assert [badge.text_content().strip() for badge in badges] == [
        "Published · 03. January 2026 12:30",
        "Published · 04. February 2026 08:15",
    ]


def test_source_icons_are_user_scoped_and_revalidated(authenticated_client, responses_mock):
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/filter-lists", json={"sources": [{"id": "visible", "name": "Visible", "icon": "aWNvbg=="}]}
    )
    response = authenticated_client.get(url_for("assess.source_icon", source_id="visible"))
    assert response.status_code == 200 and response.data == b"icon"
    assert response.headers["Cache-Control"] == "private, no-cache"
    cached = authenticated_client.get(url_for("assess.source_icon", source_id="visible"), headers={"If-None-Match": response.headers["ETag"]})
    assert cached.status_code == 304 and cached.data == b""
    assert authenticated_client.get(url_for("assess.source_icon", source_id="hidden")).status_code == 404


@pytest.mark.parametrize("status", [200, 400, 503])
def test_display_preferences_preserve_filters_and_render_saved_profile(authenticated_client, responses_mock, auth_user, status):
    from models.user import ProfileSettings

    saved = auth_user.model_copy(deep=True)
    saved.profile.compact_view = True
    saved.profile.show_bookmark_bar = False
    responses_mock.post(f"{Config.TARANIS_CORE_URL}{ProfileSettings._core_endpoint}", json={"message": "Saved"}, status=status)
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/users", json=saved.model_dump(mode="json"))
    mock_story_for_edit(responses_mock, story_with_news_item_tags())
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/stories", json={"items": [story_with_news_item_tags()], "total_count": 1})
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/bookmarks", json={"items": []})
    response = authenticated_client.post(
        url_for("assess.display_preferences"),
        data={"compact_view": "true", "show_bookmark_bar": "false"},
        headers={"HX-Request": "true", "HX-Current-URL": "http://localhost/assess?search=incident"},
    )
    assert response.status_code == status
    if status == 200:
        tree = html.fromstring(response.text)
        assert tree.xpath('//*[@id="assess"]/@data-search') == ["incident"]
        assert tree.xpath('//input[@name="compact_view"]/@checked')
        assert not tree.xpath('//input[@name="show_bookmark_bar"]/@checked')
        assert "hidden" in tree.xpath('//*[@id="assess-bookmarks-bar"]/@class')[0].split()
        assert "line-clamp-1" in response.text
        requests = [call for call in responses_mock.calls if urlparse(call.request.url).path.endswith("/assess/stories")]
        assert parse_qs(urlparse(requests[-1].request.url).query)["search"] == ["incident"]
    else:
        assert 'id="assess"' not in response.text
        assert "Unable to save display preferences" in response.text

    calls_before_validation = len(responses_mock.calls)
    invalid_response = authenticated_client.post(url_for("assess.display_preferences"), data={"show_bookmark_bar": "invalid"})
    assert invalid_response.status_code == 400
    assert invalid_response.headers["HX-Retarget"] == "#notification-bar"
    assert 'id="assess"' not in invalid_response.text
    assert len(responses_mock.calls) == calls_before_validation


def _bookmark_collection_payload(bookmark_id: str, name: str, story_count: int, position: int = 0) -> dict:
    return {
        "id": bookmark_id,
        "name": name,
        "position": position,
        "created": "2026-06-01T10:00:00",
        "updated": "2026-06-02T10:00:00",
        "story_count": story_count,
        "story_ids": [],
        "stories": [],
    }


def _profile_update_payload(responses_mock: Any) -> dict[str, Any]:
    profile_update_call = next(call for call in responses_mock.calls if urlparse(call.request.url).path.endswith("/users/profile"))
    request_body = profile_update_call.request.body
    return json.loads(request_body.decode() if isinstance(request_body, bytes) else request_body)


def _cache_saved_filters(auth_user: Any, saved_filters: list[AssessSavedFilter]) -> None:
    saved_user = auth_user.model_copy(deep=True)
    saved_user.profile.assess_saved_filters = saved_filters
    add_user_to_cache(saved_user.model_dump(mode="json"))


def _mock_profile_update(responses_mock: Any) -> None:
    responses_mock.post(
        f"{Config.TARANIS_CORE_URL}/users/profile",
        json={"message": "Profile updated", "id": "user-1", "user_profile": {"assess_saved_filters": []}},
    )


def test_story_diff_view_renders_compare_payload(app, authenticated_client, responses_mock):
    story_id = "story-1"
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories/{story_id}/revisions/1",
        json={
            "id": "revision-1",
            "revision": 1,
            "created_at": "2026-03-12T10:00:00",
            "created_by": "alice",
            "created_by_id": "user-1",
            "note": "created",
            "data": {
                "title": "Kill Chain im Krieg verkurzt",
                "description": "First draft",
                "summary": "Summary A",
                "comments": "Comment A",
                "likes": 1,
                "dislikes": 0,
                "tags": [{"name": "old-tag"}],
                "news_items": [{"id": "news-1", "title": "Old news"}],
                "attributes": [{"key": "TLP", "value": "clear"}],
            },
        },
        status=200,
        content_type="application/json",
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories/{story_id}/revisions/2",
        json={
            "id": "revision-2",
            "revision": 2,
            "created_at": "2026-03-12T11:00:00",
            "created_by": "bob",
            "created_by_id": "user-2",
            "note": "update",
            "data": {
                "title": "Kill Chain im Krieg deutlich verkurzt",
                "description": "First draft",
                "summary": "Summary B",
                "comments": "Comment A",
                "likes": 3,
                "dislikes": 1,
                "tags": [{"name": "new-tag"}],
                "news_items": [{"id": "news-2", "title": "New news"}],
                "attributes": [{"key": "TLP", "value": "amber"}],
            },
        },
        status=200,
        content_type="application/json",
    )

    with app.test_request_context():
        response = authenticated_client.get(url_for("assess.story_diff", story_id=story_id, from_rev=1, to_rev=2))

    assert response.status_code == 200
    html_doc = response.get_data(as_text=True)
    assert "Changes:" in html_doc
    assert "Kill Chain im Krieg deutlich verkurzt" in html_doc
    assert "old_segments" not in html_doc
    assert "deutlich " in html_doc
    assert "bg-success/20 text-success" in html_doc
    assert "bg-error/20 text-error" in html_doc
    assert "Likes" in html_doc
    assert "Dislikes" in html_doc


def test_story_diff_view_shows_no_changes_state(app, authenticated_client, responses_mock):
    story_id = "story-1"
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories/{story_id}/revisions/1",
        json={
            "id": "revision-1",
            "revision": 1,
            "created_at": "2026-03-12T10:00:00",
            "created_by": "alice",
            "created_by_id": "user-1",
            "note": "created",
            "data": {
                "title": "Story title",
                "tags": [],
                "news_items": [],
                "attributes": [],
                "description": "",
                "summary": "",
                "comments": "",
            },
        },
        status=200,
        content_type="application/json",
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories/{story_id}/revisions/2",
        json={
            "id": "revision-2",
            "revision": 2,
            "created_at": "2026-03-12T11:00:00",
            "created_by": "bob",
            "created_by_id": "user-2",
            "note": "update",
            "data": {
                "title": "Story title",
                "tags": [],
                "news_items": [],
                "attributes": [],
                "description": "",
                "summary": "",
                "comments": "",
            },
        },
        status=200,
        content_type="application/json",
    )

    with app.test_request_context():
        response = authenticated_client.get(url_for("assess.story_diff", story_id=story_id, from_rev=1, to_rev=2))

    assert response.status_code == 200
    html_doc = response.get_data(as_text=True)
    assert "No changes detected between these revisions." in html_doc


def test_story_to_core_dict_strips_export_only_fields():
    story = Story.model_validate(
        {
            "id": "story-1",
            "title": "Imported Story",
            "updated": "2026-03-12T10:00:00",
            "links": ["https://example.com/story"],
            "relevance_override": 7,
            "user_vote": "like",
            "in_reports_count": 3,
            "news_items": [
                {
                    "osint_source_id": "manual",
                    "title": "Imported Story News 1",
                    "links": ["https://example.com/news"],
                    "tags": [{"name": "news-tag", "tag_type": "misc"}],
                }
            ],
        }
    )

    normalized = story.to_core_dict()

    assert normalized["relevance_override"] == 7
    assert "updated" not in normalized
    assert "links" not in normalized
    assert "user_vote" not in normalized
    assert "in_reports_count" not in normalized
    assert "links" not in normalized["news_items"][0]
    assert normalized["news_items"][0]["tags"] == [{"name": "news-tag", "tag_type": "misc"}]


def test_story_update_payload_ignores_tags():
    payload = StoryUpdatePayload.model_validate({"title": "Updated Story", "tags": [{"name": "story-tag", "tag_type": "misc"}]})

    assert payload.model_dump(mode="json") == {"title": "Updated Story"}


def test_story_update_redirects_to_story_without_htmx(authenticated_client, responses_mock):
    responses_mock.patch(
        f"{Config.TARANIS_CORE_URL}/assess/stories/story-1",
        json={"message": "Story updated"},
    )

    response = authenticated_client.post(
        url_for("assess.story_update", story_id="story-1"),
        data={"read": "true"},
    )

    assert response.status_code == 302
    assert response.headers["Location"] == url_for("assess.story", story_id="story-1")
    assert json.loads(responses_mock.calls[0].request.body) == {"read": True}


@pytest.mark.parametrize("can_update", [True, False])
def test_story_edit_standard_post_updates_and_redirects(authenticated_client, auth_user, responses_mock, can_update):
    if not can_update:
        reader = auth_user.model_copy(deep=True)
        reader.permissions = ["ASSESS_ACCESS"]
        add_user_to_cache(reader.model_dump(mode="json"))
        for endpoint, methods in (("assess.story_edit", ("GET", "POST", "PUT")), ("assess.story_news_item_order", ("GET", "POST"))):
            for method in methods:
                assert authenticated_client.open(url_for(endpoint, story_id="story-1"), method=method).status_code == 403
        mock_story_for_edit(responses_mock, story_with_news_item_tags())
        responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/bookmarks", json={"items": [], "total_count": 0})
        assert authenticated_client.get(url_for("assess.story", story_id="story-1")).status_code == 200
        return

    responses_mock.patch(
        f"{Config.TARANIS_CORE_URL}/assess/stories/story-1",
        json={"message": "Story updated"},
    )

    response = authenticated_client.post(
        url_for("assess.story_edit", story_id="story-1"),
        data={"title": "Updated Story", "revision": "2"},
    )

    assert response.status_code == 302
    assert response.headers["Location"] == url_for("assess.story", story_id="story-1")
    assert json.loads(responses_mock.calls[0].request.body) == {"title": "Updated Story", "revision": 2}

    mock_story_for_edit(responses_mock, {**story_with_news_item_tags(), "revision": 3})
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/bookmarks", json={"items": [], "total_count": 0})
    responses_mock.replace("PATCH", f"{Config.TARANIS_CORE_URL}/assess/stories/story-1", json={"error": "Story changed"}, status=409)
    draft = authenticated_client.post(url_for("assess.story_edit", story_id="story-1"), data={"revision": "2", "title": "My draft"})
    assert draft.status_code == 409
    form = html.fromstring(draft.data)
    assert form.xpath('//form[@id="story-edit-form"]//input[@name="revision"]/@value') == ["2"]
    assert form.xpath('//input[@name="title"]/@value') == ["My draft"]
    assert form.xpath('//*[@id="story-edit-conflict"]//a/@href') == [url_for("assess.story_edit", story_id="story-1")]


def _render_news_item_card(story: Story) -> str:
    return render_template_string(
        '{% from "assess/news_item_card.html" import news_item_card %}{{ news_item_card(story.news_items[0], story) }}',
        story=story,
    )


def test_news_item_card_shows_author_when_present(app):
    story = Story.model_validate(
        {
            "id": "story-1",
            "title": "Story with author",
            "news_items": [
                {
                    "id": "news-1",
                    "story_id": "story-1",
                    "osint_source_id": "manual",
                    "title": "News with author",
                    "source": "Analyst interview",
                    "author": "James Bond",
                }
            ],
        }
    )

    with app.test_request_context():
        markup = _render_news_item_card(story)

    tree = html.fromstring(markup)
    author_badge = tree.xpath('//*[@data-test-id="news-item-author"]')
    assert len(author_badge) == 1
    assert author_badge[0].text_content().strip() == "Author · James Bond"
    assert "Manually added" in tree.text_content()


def test_news_item_card_hides_author_when_missing_or_empty(app):
    for payload in ({}, {"author": ""}):
        story = Story.model_validate(
            {
                "id": "story-1",
                "title": "Story without author",
                "news_items": [
                    {
                        "id": "news-1",
                        "story_id": "story-1",
                        "osint_source_id": "manual",
                        "title": "News without author",
                        **payload,
                    }
                ],
            }
        )

        with app.test_request_context():
            markup = _render_news_item_card(story)

        tree = html.fromstring(markup)
        assert not tree.xpath('//*[@data-test-id="news-item-author"]')
        assert "Author ·" not in tree.text_content()


def test_news_item_creation_forms_route_htmx_errors_to_notification_bar(authenticated_client):
    response = authenticated_client.get(url_for("assess.get_news_item", news_item_id="0"))

    assert response.status_code == 200

    tree = html.fromstring(response.text)
    for selector in ('@id="news-item-form"', '@hx-encoding="multipart/form-data"', '@id="news-item-create-from-url-form"'):
        forms = tree.xpath(f"//form[{selector}]")
        assert len(forms) == 1
        for status in ("400", "4xx", "5xx"):
            assert forms[0].get(f"hx-status:{status}") == "target:#notification-bar"

    source_input = tree.xpath('//form[@id="news-item-form"]//input[@name="source"]')
    assert len(source_input) == 1
    assert source_input[0].get("required") is None


def test_manual_news_item_validation_error_targets_notification_bar(authenticated_client):
    response = authenticated_client.post(
        url_for("assess.create_news_item"),
        data={
            "title": "Invalid language test",
            "link": "http://blubb.xxx",
            "language": "xx",
            "osint_source_id": "manual",
        },
    )

    assert response.status_code == 400
    assert response.headers["HX-Retarget"] == "#notification-bar"
    assert response.headers["HX-Reswap"] == "outerHTML"
    tree = html.fromstring(response.text)
    notification_bar = tree.xpath('//section[@id="notification-bar"]')[0]
    assert notification_bar.get("hx-swap-oob") is None
    assert "Invalid BCP 47 language tag" in notification_bar.text_content()


@pytest.mark.parametrize("can_edit", [True, False])
def test_story_edit_renders_news_item_tag_editor(app, authenticated_client, responses_mock, can_edit):
    story_payload = story_with_news_item_tags()
    story_payload["can_edit"] = can_edit
    story_payload["news_items"].append({**story_payload["news_items"][0], "id": "news-2", "title": "Other news item"})
    mock_story_for_edit(responses_mock, story_payload)
    csrf_token = "csrf-token"
    authenticated_client.set_cookie(key=app.config["JWT_ACCESS_CSRF_COOKIE_NAME"], value=csrf_token)

    response = authenticated_client.get(url_for("assess.story_edit", story_id=story_payload["id"]))

    assert response.status_code == 200
    tree = html.fromstring(response.text)

    assert bool(tree.xpath('//*[@data-testid="edit-newsitem-tags"]')) is can_edit
    assert bool(tree.xpath('//*[@data-testid="news-item-tag-name-input"]')) is can_edit
    assert "keydown[canUseAssessShortcut(event, 'r')]" in response.text
    assert ("resetTags(); tagEditorOpen = false" in response.text) is can_edit
    assert not tree.xpath('//*[@data-testid="tag-name-input"]')
    assert not tree.xpath('//*[@data-testid="tag-value-input"]')

    edit_form = tree.xpath('//form[@id="story-edit-form"]')[0]
    assert bool(edit_form.xpath("./fieldset[@disabled]")) is not can_edit
    assert edit_form.get("method") == "post"
    assert edit_form.get("action") == url_for("assess.story_edit", story_id=story_payload["id"])
    assert edit_form.get("hx-post") == edit_form.get("action")
    assert edit_form.xpath('./input[@name="csrf_token"]/@value') == [csrf_token]


def test_story_edit_renders_sentiment_status_chip(authenticated_client, responses_mock):
    story_payload = story_with_news_item_tags()
    story_payload["attributes"] = [
        {"key": "classification", "value": "vulnerability"},
        {"key": "sentiment", "value": "negative"},
    ]
    mock_story_for_edit(responses_mock, story_payload)

    response = authenticated_client.get(url_for("assess.story_edit", story_id=story_payload["id"]))

    assert response.status_code == 200
    assert "Story status" in response.text
    assert "Classification · Vulnerability" in response.text
    assert "Sentiment · Negative" in response.text

    fragment = authenticated_client.get(
        url_for("assess.story_edit", story_id=story_payload["id"]),
        headers={"HX-Request": "true", "HX-Target": "story-ai-sentiment"},
    )
    assert fragment.status_code == 200
    tree = html.fromstring(fragment.text)
    assert tree.xpath('//*[@id="story-ai-sentiment"]')[0].text == "Sentiment · Negative"
    assert tree.xpath('//*[@id="story-ai-summary"]')


def test_story_edit_actions_show_misp_status_without_connector_access(authenticated_client, responses_mock):
    story_payload = story_with_news_item_tags()
    story_payload["misp_auto_update"] = {"connector_id": "connector-1", "enabled": True}
    story_payload["attributes"] = [{"key": "has_proposals", "value": "https://misp.example/event-1"}]
    assert Story(**story_payload).misp_auto_update.connector_id == "connector-1"
    mock_story_for_edit(responses_mock, story_payload)

    response = authenticated_client.get(url_for("assess.story_edit", story_id=story_payload["id"], layout="simple"))
    tree = html.fromstring(response.text)
    assert tree.xpath('//*[@data-testid="story-actions-menu"]/following-sibling::*//button[@aria-controls="story-misp-settings"]')
    assert "Story status" in response.text
    assert "Blocked by MISP proposal" in response.text
    assert "misp_auto_update[connector_id]" not in response.text
    assert "You do not have permission to change MISP auto-update settings." in response.text
    assert not any(urlparse(call.request.url).path.endswith("/assess/connectors") for call in responses_mock.calls)


def test_story_action_response_refreshes_updated_story(authenticated_client, responses_mock, htmx_header):
    story_payload = story_with_news_item_tags()
    updated_story = story_with_news_item_tags()
    updated_story["summary"] = ""
    updated_story["news_items"][0]["content"] = "Updated replacement content"
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/filter-lists",
        json={"tags": [], "sources": [{"id": "manual", "name": "Updated source"}], "groups": []},
    )
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/bookmarks", json={"items": [], "total_count": 0})
    story_url = f"{Config.TARANIS_CORE_URL}/assess/stories/{story_payload['id']}"
    responses_mock.get(story_url, json=story_payload)
    responses_mock.patch(f"{Config.TARANIS_CORE_URL}/assess/stories/{story_payload['id']}", json={"story": updated_story})

    authenticated_client.get(url_for("assess.story_edit", story_id=story_payload["id"]))
    responses_mock.replace("GET", story_url, json=updated_story)
    response = authenticated_client.post(
        url_for("assess.story_update", story_id=story_payload["id"]),
        headers={**htmx_header, "HX-Current-URL": url_for("assess.assess", search="active search", page=3, _external=True)},
    )

    assert "Updated replacement content" in response.text
    assert "Updated source" in response.text
    source_link = html.fromstring(response.text).xpath('//*[@data-test-id="story-source-icons"]/*/a/@href')[0]
    assert parse_qs(urlparse(source_link).query) == {"search": ["active search"], "source": ["manual"]}


def test_story_edit_misp_auto_update_controls_require_connector_access(authenticated_client, auth_user, responses_mock):
    story_payload = story_with_news_item_tags()
    mock_story_for_edit(responses_mock, story_payload)
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/connectors",
        json={"total_count": 1, "items": [{"id": "connector-1", "name": "MISP", "type": "misp_connector"}]},
    )

    connector_user = auth_user.model_copy(deep=True)
    connector_user.permissions = ["ASSESS_UPDATE", "CONNECTOR_USER_ACCESS"]
    add_user_to_cache(connector_user.model_dump(mode="json"))

    response = authenticated_client.get(url_for("assess.story_edit", story_id=story_payload["id"]))

    assert 'name="misp_auto_update[connector_id]"' in response.text
    assert 'form="story-edit-form"' in response.text


@pytest.mark.parametrize("connector_status", [403, 503])
def test_story_edit_saves_without_misp_connector_choices(authenticated_client, auth_user, responses_mock, htmx_header, connector_status):
    story = story_with_news_item_tags()
    story["misp_auto_update"] = {"connector_id": "connector-1", "enabled": True}
    mock_story_for_edit(responses_mock, story)
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/bookmarks", json={"items": [], "total_count": 0})
    connector_url = f"{Config.TARANIS_CORE_URL}/assess/connectors"
    connector_lookup = responses_mock.get(connector_url, status=connector_status, json={"error": "Connector request failed"})
    connector_user = auth_user.model_copy(update={"permissions": ["ASSESS_ACCESS", "ASSESS_UPDATE", "CONNECTOR_USER_ACCESS"]})
    add_user_to_cache(connector_user.model_dump(mode="json"))

    edit_url = url_for("assess.story_edit", story_id=story["id"])
    editor = authenticated_client.get(edit_url)
    assert editor.status_code == 200
    tree = html.fromstring(editor.text)
    assert not tree.xpath('//*[starts-with(@name, "misp_auto_update[")]')
    assert tree.xpath('//*[@aria-controls="story-misp-settings"]//span[text()="On"]')

    detail = authenticated_client.get(url_for("assess.story", story_id=story["id"]))
    assert detail.status_code == 200
    assert connector_lookup.call_count == 1

    form = tree.xpath('//form[@id="story-edit-form"]')[0]
    form.inputs["title"].value = "Edited during connector failure"

    story_url = f"{Config.TARANIS_CORE_URL}/assess/stories/{story['id']}"
    updated_story = {**story, "title": form.inputs["title"].value}
    patch = responses_mock.patch(story_url, json={"story": updated_story})
    responses_mock.replace("GET", story_url, json=updated_story)
    response = authenticated_client.post(
        form.get("action"), data=MultiDict(form.form_values()), headers={**htmx_header, "HX-Current-URL": f"http://localhost{edit_url}"}
    )

    assert response.status_code == 200
    sent = json.loads(patch.calls[0].request.body)
    assert sent["title"] == updated_story["title"]
    assert "misp_auto_update" not in sent
    assert html.fromstring(response.text).xpath('//input[@name="title"]/@value') == [updated_story["title"]]


def test_update_news_item_tags_posts_to_news_item_endpoint_and_rerenders_card(authenticated_client, responses_mock):
    story_payload = story_with_news_item_tags() | {"revision": 9}
    responses_mock.put(
        f"{Config.TARANIS_CORE_URL}/assess/news-items/news-1/tags",
        json={"message": "Tags updated", "revision": 8},
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories/{story_payload['id']}",
        json=story_payload,
    )

    response = authenticated_client.post(
        url_for("assess.update_news_item_tags", news_item_id="news-1"),
        data=MultiDict(
            [
                ("story_id", story_payload["id"]),
                ("revision", "7"),
                ("tags[][name]", "incident"),
                ("tags[][tag_type]", "actor"),
            ]
        ),
    )

    assert response.status_code == 200
    tag_call = next(call for call in responses_mock.calls if urlparse(call.request.url).path.endswith("/assess/news-items/news-1/tags"))
    assert parse_qs(urlparse(tag_call.request.url).query) == {"story_id": ["story-1"], "revision": ["7"]}
    assert json.loads(response.headers["HX-Trigger"]) == {"tags-saved": {"previous": 7, "revision": 8}}
    assert json.loads(tag_call.request.body) == [{"name": "incident", "tag_type": "actor"}]
    assert 'id="news-item-card-news-1"' in response.text


def test_update_news_item_tags_filters_blank_rows_before_core_request(authenticated_client, responses_mock):
    story_payload = story_with_news_item_tags()
    responses_mock.put(
        f"{Config.TARANIS_CORE_URL}/assess/news-items/news-1/tags",
        json={"message": "Tags updated"},
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories/{story_payload['id']}",
        json=story_payload,
    )

    response = authenticated_client.post(
        url_for("assess.update_news_item_tags", news_item_id="news-1"),
        data=MultiDict(
            [
                ("story_id", story_payload["id"]),
                ("tags[][name]", ""),
                ("tags[][tag_type]", ""),
            ]
        ),
    )

    assert response.status_code == 200
    tag_call = next(call for call in responses_mock.calls if urlparse(call.request.url).path.endswith("/assess/news-items/news-1/tags"))
    assert json.loads(tag_call.request.body) == []


def test_update_news_item_tags_propagates_core_error_and_does_not_rerender_card(authenticated_client, responses_mock):
    story_payload = story_with_news_item_tags()
    responses_mock.put(
        f"{Config.TARANIS_CORE_URL}/assess/news-items/news-1/tags",
        status=400,
        json={"message": "Tags not updated"},
    )

    response = authenticated_client.post(
        url_for("assess.update_news_item_tags", news_item_id="news-1"),
        data=MultiDict(
            [
                ("story_id", story_payload["id"]),
                ("tags[][name]", "incident"),
                ("tags[][tag_type]", "actor"),
            ]
        ),
    )

    assert response.status_code == 400
    assert "Tags not updated" in response.text
    assert 'id="news-item-card-news-1"' not in response.text


@pytest.mark.parametrize("infinite_scroll", [True, False])
def test_assess_later_page_explains_missing_earlier_results(authenticated_client, auth_user, responses_mock, infinite_scroll):
    user = auth_user.model_copy(deep=True)
    user.profile.infinite_scroll = infinite_scroll
    add_user_to_cache(user.model_dump(mode="json"))
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/filter-lists", json={"tags": [], "sources": [], "groups": []})
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories",
        json={"items": [{**story_with_news_item_tags(), "id": f"story-{index}"} for index in range(15)], "total_count": 55},
    )

    response = authenticated_client.get(url_for("assess.assess", search="web", tags=["one", "two"], sort="date_desc", page=2))

    assert response.status_code == 200
    tree = html.fromstring(response.text)
    notice = tree.xpath('//*[@data-test-id="assess-resume-position"]')
    assert bool(notice) is infinite_scroll
    count = tree.xpath('//*[@data-testid="assess_story_count"]')[0]
    assert ("Stories loaded" in count.text_content()) is infinite_scroll
    if infinite_scroll:
        assert "Starting at result 41 of 55." in " ".join(notice[0].text_content().split())
        assert "Earlier results are not loaded." in notice[0].text_content()
        restart = notice[0].xpath(".//a")[0]
        assert urlparse(restart.get("href")).path == url_for("assess.assess")
        assert parse_qs(urlparse(restart.get("href")).query) == {"search": ["web"], "tags": ["one", "two"], "sort": ["date_desc"]}
        assert "End of results." in response.text
        assert 'id="infinite-scroll-trigger"' not in response.text


def test_pagination_fragments_keep_the_requested_return_page(authenticated_client, responses_mock):
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/filter-lists", json={"tags": [], "sources": [], "groups": []})
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/stories", json={"items": [story_with_news_item_tags()], "total_count": 60})
    response = authenticated_client.get(
        url_for("assess.assess", page=1),
        headers={"HX-Request": "true", "HX-Target": "div#story-list", "HX-Current-URL": "http://localhost/assess"},
    )
    assert response.status_code == 200
    tree = html.fromstring(response.text)
    assert not tree.xpath('//*[@id="assess" or @id="assess-sidebar" or @id="assess-top-bar"]')
    link = tree.xpath('//*[@data-testid="open-detail-view"]/@href')[0]
    assert parse_qs(urlparse(link).query)["assess_url"] == [url_for("assess.assess", page=1)]
    assert tree.xpath('//*[@id="story-pagination"]/@hx-swap-oob') == ["outerHTML:#story-pagination"]


def test_assess_filters_support_htmx_and_native_form_submission(authenticated_client, responses_mock):
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/filter-lists",
        json={
            "tags": ["incident"],
            "sources": [{"id": "source-1", "name": "Source 1"}],
            "groups": [{"id": "group-1", "name": "Group 1"}],
            "languages": ["en"],
        },
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories",
        json={"items": [story_with_news_item_tags()], "total_count": 21},
    )

    response = authenticated_client.get(
        url_for("assess.assess", search="pull", cybersecurity="no", classification="security incident"),
        headers={"HX-Target": "div#story-list"},
    )

    assert response.status_code == 200

    tree = html.fromstring(response.text)
    filter_form = tree.xpath('//form[@id="assess-sidebar"]')[0]
    search_input = tree.xpath('//input[@id="story_search"]')[0]
    pagination = tree.xpath('//*[@id="story-pagination"]')[0]
    changed_by_select = filter_form.xpath('.//label[.//span[text()="Changed by"]]/select')[0]
    highlight_checkbox = tree.xpath('//input[@name="highlight"]')[0]
    compact_checkbox = tree.xpath('//input[@name="compact_view"]')[0]

    assert filter_form.get("method") == "get"
    assert filter_form.get("action") == url_for("assess.assess")
    assert (
        filter_form.get("hx-trigger")
        == "input changed delay:300ms from:#story_search, search from:#story_search, change[event.target.id !== 'story_search']"
    )
    assert filter_form.get("hx-include") is None
    assert filter_form.get("hx-on:submit") == "event.preventDefault()"
    assert filter_form.get("hx-target:inherited") == "#assess"
    assert filter_form.get("hx-swap:inherited") == "outerHTML"
    notification_rule = "target:#notification-bar select:#notification-bar swap:outerHTML"
    assert filter_form.get("hx-status:5xx:inherited") == notification_rule + " push:false"
    buttons = tree.xpath('//button[@data-testid="bulk-toggle-read" or @data-testid="bulk-toggle-important" or @data-testid="delete-story"]')
    assert len(buttons) >= 2
    assert all(button.get("hx-status:5xx") == notification_rule for button in buttons)
    assert filter_form.get("hx-push-url:inherited") == "true"
    assert pagination.get("hx-swap-oob") == "outerHTML:#story-pagination"
    assert [option.text for option in changed_by_select.xpath("./option")] == ["Any", "Me"]
    assert highlight_checkbox.get("hx-vals") == "js:{ highlight: this.checked }"
    assert compact_checkbox.get("hx-vals") == "js:{ compact_view: this.checked }"
    assert search_input.get("name") == "search"
    assert search_input.get("hx-get") is None
    assert search_input.get("hx-include") is None
    assert search_input.get("hx-trigger") is None
    assert filter_form.xpath('.//button[@type="submit" and @data-testid="assess-apply-filters"]')
    assert not filter_form.xpath('.//select[@name="source"]')
    assert not filter_form.xpath('.//select[@name="group"]')
    assert not filter_form.xpath('.//select[@name="tags"]')
    assert not filter_form.xpath('.//select[@name="language"]')
    assert "cybersecurity" not in dict(filter_form.form_values())
    topic_chip = tree.xpath('//a[@aria-label="Remove Classification: security incident"]')[0]
    assert parse_qs(urlparse(topic_chip.get("href")).query) == {"search": ["pull"]}
    assert not tree.xpath('//a[@aria-label="Remove Cybersecurity: no"]')

    response = authenticated_client.get(
        url_for(
            "assess.assess",
            _asset_filters_form="true",
            asset_tag="production",
            asset_cvss_min="7",
            asset_cvss_missing="true",
            search="incident",
            tags="CVE-2026-12345",
        )
    )
    assert response.status_code == 200
    story_calls = [call for call in responses_mock.calls if urlparse(call.request.url).path.endswith("/assess/stories")]
    query = parse_qs(urlparse(story_calls[-1].request.url).query)
    assert query["search"] == ["incident"]
    assert query["tags"] == ["CVE-2026-12345"]
    assert not any(key.startswith("asset_") for key in query)


def test_story_read_action_replaces_story_card(app):
    story = SimpleNamespace(id="1", read=False, important=False, revision_count=0)

    with app.test_request_context():
        markup = render_template_string(
            '{% from "assess/story_actions.html" import story_actions %}{{ story_actions(story) }}',
            story=story,
        )

    tree = html.fromstring(f"<div>{markup}</div>")
    toggle_read = tree.xpath('//*[@data-testid="toggle-read"]')[0]
    toggle_read_form = toggle_read.getparent()

    assert toggle_read.tag == "button"
    assert toggle_read.get("type") == "submit"
    assert toggle_read_form.tag == "form"
    assert toggle_read_form.get("method") == "post"
    assert toggle_read_form.get("action") == url_for("assess.story", story_id=story.id)
    csrf_inputs = toggle_read_form.xpath('./input[@name="csrf_token"]')
    assert len(csrf_inputs) == 1
    assert csrf_inputs[0].get("type") == "hidden"
    assert toggle_read_form.xpath('./input[@name="read"]/@value') == ["true"]
    assert toggle_read.get("hx-target") == "#story-1"
    assert toggle_read.get("hx-select") == "#story-1"
    assert toggle_read.get("hx-swap") == "outerHTML"


def test_asset_filtered_assess_refreshes_matches_after_story_actions(authenticated_client, responses_mock):
    story = story_with_news_item_tags() | {"matched_assets": [{"id": "asset-1", "name": "Current host"}]}
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/filter-lists", json={"sources": [], "tags": [], "groups": []})
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/bookmarks", json={"items": []})
    endpoint = f"{Config.TARANIS_CORE_URL}/assess/stories"
    responses_mock.get(endpoint, json={"items": [story], "counts": {"total_count": 21}})
    assess_url = url_for("assess.assess", asset_match="true", asset_tag="production", asset_cvss_missing="true", limit=1)
    response = authenticated_client.get(assess_url)
    tree = html.fromstring(response.text)
    assert tree.xpath('//input[@name="asset_match" and @checked]')
    assert tree.xpath('//input[@name="asset_cvss_missing" and @checked]')
    assert tree.xpath('//select[@name="asset_cve_match" and @disabled]/option[@value="yes" and @selected]')
    assert tree.xpath('//input[@name="asset_cvss_min" and @disabled and @value=""]')
    assert tree.xpath('//input[@name="asset_cvss_max" and @disabled and @value=""]')
    asset_url = tree.xpath('//*[@data-test-id="story-matched-assets"]//a/@href')[0]
    assert urlparse(asset_url).path == url_for("assess.asset_matches", story_id="story-1")
    return_url = parse_qs(urlparse(asset_url).query)["assess_url"][0]
    assert parse_qs(urlparse(return_url).query) == parse_qs(urlparse(assess_url).query)
    next_url = tree.xpath('//*[@id="story-pagination"]//a[contains(@href, "page=1")]/@href')[0]
    assert parse_qs(urlparse(next_url).query)["asset_match"] == ["true"]
    assert parse_qs(urlparse(next_url).query)["asset_cvss_missing"] == ["true"]

    story["matched_assets"].append({"id": "asset-2", "name": "Replacement host"})
    responses_mock.replace("GET", endpoint, json={"items": [story], "counts": {"total_count": 1}})
    responses_mock.patch(f"{endpoint}/{story['id']}", json={"message": "Story updated"})
    headers = {"HX-Request": "true", "HX-Current-URL": assess_url, "HX-Target": "story-story-1"}
    updated = authenticated_client.put(url_for("assess.story", story_id=story["id"]), data={"read": "true"}, headers=headers)
    assert updated.status_code == 200
    assert updated.headers["HX-Retarget"] == "#assess"
    assert "2 matched assets" in updated.text
    assert "Replacement host" in updated.text and "Current host" in updated.text
    returned_url = html.fromstring(updated.text).xpath('//*[@id="assess"]/@data-assess-url')[0]
    assert parse_qs(urlparse(returned_url).query)["asset_match"] == ["true"]
    assert parse_qs(urlparse(returned_url).query)["asset_cvss_missing"] == ["true"]

    responses_mock.replace("GET", endpoint, json={"items": [], "counts": {"total_count": 0}})
    refreshed = authenticated_client.get(assess_url)
    assert not html.fromstring(refreshed.text).xpath('//*[@data-test-id="story-matched-assets"]')


@pytest.mark.parametrize("method", ["GET", "POST", "PUT"])
def test_assess_tag_filters_highlight_matches_beyond_collapsed_limit(authenticated_client, responses_mock, method):
    story_payload = story_with_news_item_tags()
    story_payload["tags"] = [{"name": f"tag-{index}", "tag_type": "misc"} for index in range(24)]
    story_payload["tags"][-1]["tag_type"] = "actor"
    mock_story_for_edit(responses_mock, story_payload)
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories",
        json={"items": [story_payload], "total_count": 1},
    )
    assess_url = url_for("assess.assess", tags=["tag-22", "actor"])
    return_url = url_for("assess.assess", tags=["tag-22", "actor"], page=2)
    if method != "GET":
        responses_mock.patch(f"{Config.TARANIS_CORE_URL}/assess/stories/story-1", json={"message": "Story updated"})
        response = authenticated_client.open(
            url_for("assess.story", story_id="story-1", assess_url=return_url),
            method=method,
            data={"read": "true"},
            headers={"HX-Request": "true", "HX-Current-URL": f"http://localhost{assess_url}"},
        )
    else:
        response = authenticated_client.get(assess_url)

    assert response.status_code == 200
    tree = html.fromstring(response.text)
    card = tree.xpath('//*[@data-story-id="story-1"]')[0]
    matched = card.xpath('.//a[contains(@class, "badge-primary")]')
    assert [tag.text_content().strip() for tag in matched] == ["tag-22", "tag-23"]
    assert all("hidden" not in tag.get("class").split() for tag in matched)
    assert card.xpath('.//*[@data-testid="toggle-story-tags"]/span[1]/text()') == ["+17"]
    if method != "GET":
        action_url = card.xpath('.//*[@data-testid="open-detail-view"]/@href')[0]
        assert parse_qs(urlparse(action_url).query)["assess_url"] == [return_url]
        menu_url = card.xpath('.//*[@data-testid="story-actions-menu"]/@hx-get')[0]
        actions = authenticated_client.get(menu_url)
        edit_url = html.fromstring(actions.text).xpath('.//*[@data-testid="edit-story"]/@href')[0]
        assert parse_qs(urlparse(edit_url).query)["assess_url"] == [return_url]


@pytest.mark.parametrize("has_remaining_story", [True, False])
def test_delete_story_preserves_assess_filters(authenticated_client, responses_mock, has_remaining_story):
    story_payload = story_with_news_item_tags()
    filters = {
        "search": "incident",
        "source": ["source-1", "source-2"],
        "language": ["en", "de"],
        "tags": ["actor", "item-tag"],
        "read": "false",
        "sort": "date_desc",
    }
    responses_mock.delete(f"{Config.TARANIS_CORE_URL}/assess/story/deleted-story", json={"message": "Story deleted"})
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/filter-lists", json={"tags": [], "sources": [], "groups": []})
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/bookmarks", json={"items": [], "total_count": 0})
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories",
        json={"items": [story_payload] if has_remaining_story else [], "total_count": int(has_remaining_story)},
    )

    response = authenticated_client.delete(
        url_for("assess.story_delete", story_id="deleted-story"),
        headers={"HX-Request": "true", "HX-Current-URL": url_for("assess.assess", **filters, _external=True)},
    )

    assert response.status_code == 200
    assert "Story deleted" in response.text
    story_request = next(call for call in responses_mock.calls if urlparse(call.request.url).path.endswith("/assess/stories"))
    assert parse_qs(urlparse(story_request.request.url).query) == {
        key: value if isinstance(value, list) else [value] for key, value in filters.items()
    }
    tree = html.fromstring(response.text)
    assert len(tree.xpath('//*[@data-story-id="story-1"]')) == int(has_remaining_story)
    if not has_remaining_story:
        assert "No stories found." in response.text

    responses_mock.replace("DELETE", f"{Config.TARANIS_CORE_URL}/assess/story/deleted-story", json={"error": "Deletion denied"}, status=403)
    rejected = authenticated_client.delete(
        url_for("assess.story_delete", story_id="deleted-story"),
        headers={"HX-Request": "true", "HX-Current-URL": url_for("assess.assess", **filters, _external=True)},
    )
    assert rejected.status_code == 403
    assert "Deletion denied" in rejected.text
    assert 'id="assess"' not in rejected.text


def test_assess_bookmarks_bar_renders_first_six_ordered_collections(authenticated_client, responses_mock):
    story_payload = story_with_news_item_tags()
    story_payload["misp_auto_update"] = {"connector_id": "connector-1", "enabled": True}
    bookmark_payloads = [_bookmark_collection_payload(f"bookmark-{index}", f"Bookmark {index}", index, index - 1) for index in range(1, 8)]
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/filter-lists",
        json={"tags": [], "sources": [], "groups": [], "languages": []},
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories",
        json={"items": [story_payload], "total_count": 1},
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/bookmarks",
        json={"items": bookmark_payloads[:6], "total_count": 7},
    )

    response = authenticated_client.get(url_for("assess.assess"))

    assert response.status_code == 200
    assert "MISP auto-update" in response.text
    tree = html.fromstring(response.text)
    bar = tree.xpath('//*[@data-testid="assess-bookmarks-bar"]')[0]
    assert bar.xpath('.//*[@data-testid="assess-bookmark-bookmark-1"]')
    assert bar.xpath('.//*[@data-testid="assess-bookmark-bookmark-6"]')
    assert not bar.xpath('.//*[@data-testid="assess-bookmark-bookmark-7"]')
    all_bookmarks = bar.xpath('.//*[@data-testid="assess-all-bookmarks"]')[0]
    assert all_bookmarks.get("href") == url_for("assess.bookmarks")
    bookmark_request = next(call for call in responses_mock.calls if urlparse(call.request.url).path.endswith("/assess/bookmarks"))
    assert parse_qs(urlparse(bookmark_request.request.url).query) == {"limit": ["6"], "order": ["position_asc"]}


def test_assess_bookmarks_bar_uses_context_limit(app: Any, auth_user) -> None:
    bookmarks = [SimpleNamespace(id=f"bookmark-{index}", name=f"Bookmark {index}", story_count=index) for index in range(1, 4)]

    with app.test_request_context():
        markup = render_template(
            "assess/bookmarks_bar.html", bookmark_collections=bookmarks, assess_bookmark_bar_limit=2, current_user=auth_user
        )

    tree = html.fromstring(markup)
    bar = tree.xpath('//*[@data-testid="assess-bookmarks-bar"]')[0]

    assert bar.xpath('.//*[@data-testid="assess-bookmark-bookmark-1"]')
    assert bar.xpath('.//*[@data-testid="assess-bookmark-bookmark-2"]')
    assert not bar.xpath('.//*[@data-testid="assess-bookmark-bookmark-3"]')


def test_source_filter_select_accepts_group_payloads_with_null_key():
    filter_lists = FilterLists(tags=[], sources=[], groups=[{"id": "group-1", "key": None, "name": "Group 1"}], languages=[])

    select_data = StoryView._build_source_filter_select(filter_lists, {"group": ["group-1"]})

    expected_item = {"value": "group-1", "label": "Group 1", "name": "group", "group": "Group"}
    assert expected_item in select_data["options"]
    assert expected_item in select_data["selected_items"]


def test_assess_selection_key_ignores_paging_params():
    selection_key = StoryView._build_assess_selection_key(
        {
            "offset": ["40"],
            "page": ["2"],
            "search": ["incident"],
            "sort": ["date_desc"],
            "tags": ["one", "two"],
        }
    )

    assert selection_key == "search=incident&sort=date_desc&tags=one&tags=two"


def test_assess_redirects_default_saved_filter_into_browser_url(authenticated_client, auth_user, responses_mock):
    saved_user = auth_user.model_copy(deep=True)
    saved_user.profile.assess_saved_filters = [
        AssessSavedFilter(
            id="filter-1",
            name="Shift queue",
            filters={
                "cybersecurity": "yes",
                "source": ["source-1"],
                "language": ["en"],
                "read": "true",
                "asset_match": "true",
                "asset_tag": "production",
                "asset_cvss_min": "0.0",
                "sort": "date_desc",
            },
            is_default=True,
        )
    ]
    add_user_to_cache(saved_user.model_dump(mode="json"))

    shared = url_for("base.library.item", item_id=UUID(int=1))
    responses_mock.get(f"{Config.TARANIS_CORE_URL}{shared}", json={"kind": "search", "name": "Old search", "filters": {"sort": "invalid"}})
    assert authenticated_client.get(shared).status_code == 404

    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/filter-lists",
        json={
            "tags": [],
            "sources": [{"id": "source-1", "name": "Source 1"}],
            "groups": [],
            "languages": ["de", "en"],
        },
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories",
        json={"items": [], "total_count": 0},
    )

    response = authenticated_client.get(url_for("assess.assess"), follow_redirects=False)

    assert response.status_code == 302

    location = urlparse(response.headers["Location"])
    assert location.path == url_for("assess.assess")
    assert parse_qs(location.query) == {
        "source": ["source-1"],
        "language": ["en"],
        "read": ["true"],
        "asset_match": ["true"],
        "asset_tag": ["production"],
        "asset_cvss_min": ["0.0"],
        "sort": ["date_desc"],
    }

    followup = authenticated_client.get(url_for("assess.assess"), follow_redirects=True)

    assert followup.status_code == 200

    tree = html.fromstring(followup.text)
    read_select = tree.xpath('//select[@name="read"]')[0]
    source_filter = tree.xpath('//section[@data-filter-id="source-filter"]')[0]
    language_filter = tree.xpath('//section[@data-filter-id="language-filter"]')[0]
    sort_select = tree.xpath('//select[@name="sort"]')[0]

    assert read_select.xpath('./option[@value="true" and @selected]')
    assert source_filter.xpath('.//input[@type="search" and @aria-label="Select sources"]')
    assert "source-1" in source_filter.get("x-data")
    assert '"name": "source"' in source_filter.get("x-data")
    assert language_filter.xpath('.//input[@type="search" and @aria-label="Select languages"]')
    assert '"value": "en"' in language_filter.get("x-data")
    assert '"name": "language"' in language_filter.get("x-data")
    assert sort_select.xpath('./option[@value="date_desc" and @selected]')

    story_request = next(call for call in responses_mock.calls if urlparse(call.request.url).path.endswith("/assess/stories"))
    parsed_query = parse_qs(urlparse(story_request.request.url).query)

    assert parsed_query["source"] == ["source-1"]
    assert parsed_query["language"] == ["en"]
    assert parsed_query["read"] == ["true"]
    assert parsed_query["sort"] == ["date_desc"]


def test_assess_save_saved_filter_posts_selected_filters_to_profile(authenticated_client, responses_mock):
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/users",
        json={
            "id": "user-1",
            "username": "admin",
            "name": "Arthur Dent",
            "profile": {"assess_saved_filters": []},
            "permissions": ["ASSESS_ACCESS"],
            "roles": [{"id": "role-1", "name": "Admin"}],
        },
    )
    responses_mock.post(
        f"{Config.TARANIS_CORE_URL}/users/profile",
        json={
            "message": "Profile updated",
            "id": "user-1",
            "user_profile": {"assess_saved_filters": []},
        },
    )

    response = authenticated_client.post(
        url_for("assess.save_saved_filter"),
        data=MultiDict(
            [
                ("cybersecurity", "yes"),
                ("name", "Shift queue"),
                ("is_default", "true"),
                ("source", "source-1"),
                ("group", "group-1"),
                ("tags", "alpha"),
                ("tags", "beta"),
                ("language", "en"),
                ("language", "de"),
                ("read", "true"),
                ("asset_match", "true"),
                ("asset_tag", "production"),
                ("asset_cvss_min", "0"),
                ("asset_cvss_missing", "true"),
                ("important", "false"),
                ("sort", "date_desc"),
                ("range", "week"),
                ("timefrom", "2026-05-01T10:00"),
                ("timeto", "2026-05-02T11:00"),
            ]
        ),
    )

    assert response.status_code == 200
    assert "Assess filter saved." in response.text
    assert "Shift queue" in response.text

    payload = _profile_update_payload(responses_mock)
    assert "assess_default_filters" not in payload
    assert len(payload["assess_saved_filters"]) == 1
    saved_filter = payload["assess_saved_filters"][0]
    assert saved_filter["id"]
    assert UUID(saved_filter["id"]).version == 7
    assert saved_filter == {
        "id": saved_filter["id"],
        "name": "Shift queue",
        "filters": {
            "source": ["source-1"],
            "group": ["group-1"],
            "tags": ["alpha", "beta"],
            "language": ["en", "de"],
            "read": "true",
            "asset_match": "true",
            "asset_tag": "production",
            "asset_cvss_missing": "true",
            "asset_cve_match": "yes",
            "important": "false",
            "sort": "date_desc",
            "range": "week",
            "timefrom": "2026-05-01T10:00:00",
            "timeto": "2026-05-02T11:00:00",
        },
        "is_default": True,
    }


def test_assess_save_saved_filter_updates_existing_name(authenticated_client: Any, auth_user: Any, responses_mock: Any) -> None:
    _cache_saved_filters(
        auth_user,
        [
            AssessSavedFilter(id="filter-1", name="Shift queue", filters={"search": "old"}, is_default=False),
        ],
    )
    _mock_profile_update(responses_mock)

    response = authenticated_client.post(
        url_for("assess.save_saved_filter"),
        data=MultiDict([("name", "Shift queue"), ("search", "incident"), ("tags", "alpha"), ("sort", "date_desc")]),
    )

    assert response.status_code == 200
    assert "Assess filter updated." in response.text
    assert _profile_update_payload(responses_mock)["assess_saved_filters"] == [
        {
            "id": "filter-1",
            "name": "Shift queue",
            "filters": {"search": "incident", "tags": ["alpha"], "sort": "date_desc"},
            "is_default": False,
        }
    ]


def test_assess_save_saved_filter_rejects_duplicate_filters(authenticated_client: Any, auth_user: Any, responses_mock: Any) -> None:
    _cache_saved_filters(
        auth_user,
        [
            AssessSavedFilter(
                id="filter-1",
                name="Existing",
                filters={"search": "incident", "tags": ["alpha", "beta"], "sort": "date_desc"},
                is_default=False,
            ),
        ],
    )

    response = authenticated_client.post(
        url_for("assess.save_saved_filter"),
        data=MultiDict([("name", "Different"), ("search", "incident"), ("tags", "beta"), ("tags", "alpha"), ("sort", "DATE_DESC")]),
    )

    assert response.status_code == 400
    assert "These filters are already saved as Existing." in response.text
    assert not any(urlparse(call.request.url).path.endswith("/users/profile") for call in responses_mock.calls)


def test_assess_delete_saved_filter_persists_remaining_filters(authenticated_client: Any, auth_user: Any, responses_mock: Any) -> None:
    _cache_saved_filters(
        auth_user,
        [
            AssessSavedFilter(id="filter-1", name="Old default", filters={"search": "old"}, is_default=True),
            AssessSavedFilter(id="filter-2", name="Keep", filters={"search": "keep"}, is_default=False),
        ],
    )
    _mock_profile_update(responses_mock)

    with authenticated_client.session_transaction() as session:
        session[ASSESS_SAVED_FILTER_SESSION_KEY] = True

    response = authenticated_client.delete(url_for("assess.delete_saved_filter", filter_id="filter-1"))

    assert response.status_code == 200
    assert "Assess filter deleted." in response.text
    assert "Old default" not in response.text
    assert "Keep" in response.text
    assert _profile_update_payload(responses_mock)["assess_saved_filters"] == [
        {"id": "filter-2", "name": "Keep", "filters": {"search": "keep"}, "is_default": False}
    ]

    with authenticated_client.session_transaction() as session:
        assert session[ASSESS_SAVED_FILTER_SESSION_KEY] is False


def test_assess_set_saved_filter_default_does_not_update_session_on_profile_error(authenticated_client, auth_user, responses_mock):
    _cache_saved_filters(
        auth_user,
        [
            AssessSavedFilter(id="filter-1", name="Shift queue", filters={"search": "old"}, is_default=False),
        ],
    )
    responses_mock.post(
        f"{Config.TARANIS_CORE_URL}/users/profile",
        json={"error": "Profile update failed"},
        status=400,
    )

    with authenticated_client.session_transaction() as session:
        session[ASSESS_SAVED_FILTER_SESSION_KEY] = True

    response = authenticated_client.post(url_for("assess.set_saved_filter_default", filter_id="filter-1"))

    assert response.status_code == 400

    with authenticated_client.session_transaction() as session:
        assert session[ASSESS_SAVED_FILTER_SESSION_KEY] is True


def test_assess_saved_filters_dialog_uses_submit_button(authenticated_client):
    response = authenticated_client.get(url_for("assess.saved_filters"))
    tree = html.fromstring(response.text)

    form = tree.xpath('//form[@id="saved-filter-form"]')[0]
    button = form.xpath('.//button[@type="submit"]')[0]
    disabled_reason = tree.xpath('//*[@id="saved-filter-disabled-reason"]')[0]

    assert form.get("method") == "post"
    assert form.get("action") == url_for("assess.save_saved_filter")
    assert form.get("hx-status:400") == "target:#assess_saved_filters_dialog"
    assert form.get("hx-status:4xx") == "target:#assess_saved_filters_dialog"
    assert form.get("hx-status:5xx") == "target:#assess_saved_filters_dialog"
    assert button.get("type") == "submit"
    assert button.get("disabled") == "disabled"
    assert button.get("aria-describedby") == "saved-filter-disabled-reason"
    assert disabled_reason.text_content() == "Apply at least one Assess filter before saving."


def test_assess_saved_filter_update_button_reuses_save_endpoint(authenticated_client: Any, auth_user: Any) -> None:
    _cache_saved_filters(
        auth_user,
        [
            AssessSavedFilter(id="filter-1", name="Shift queue", filters={"search": "old"}, is_default=False),
        ],
    )

    response = authenticated_client.get(url_for("assess.saved_filters", search="incident"))
    tree = html.fromstring(response.text)
    update_button = tree.xpath('//button[normalize-space()="Replace with current filters"]')[0]
    update_values = update_button.get("hx-vals")

    assert update_button.get("hx-post") == url_for("assess.save_saved_filter")
    assert update_values is not None
    assert json.loads(update_values) == {"name": "Shift queue"}
    assert update_button.get("disabled") is None

    share_link = tree.xpath('//*[@data-testid="saved-filter-url"]')[0]
    expected_path = url_for("assess.assess", search="old")
    assert share_link.text_content().strip() == expected_path
    assert share_link.get("href") == expected_path
    assert share_link.get("title") == expected_path
    apply_link = tree.xpath('//*[@data-testid="saved-filter-actions"]//a[normalize-space()="Apply"]')[0]
    assert apply_link.get("href") == expected_path


def test_table_search_bar_uses_form_level_search_trigger(app):
    with app.test_request_context("/frontend/admin/osint-sources?search=alpha"):
        markup = render_template_string(
            '{% from "macros/table.html" import table_search_bar %}{{ table_search_bar("osint_table", "/frontend/admin/osint-sources") }}'
        )

    tree = html.fromstring(markup)
    form = tree.xpath("//form")[0]
    search_input = tree.xpath('//input[@id="osint_table-search"]')[0]

    assert form.get("hx-trigger") == "submit, " + expected_search_trigger("osint_table-search")
    assert form.get("method") == "get"
    assert form.get("action") == "/frontend/admin/osint-sources"
    assert form.get("hx-on:submit") is None
    assert search_input.get("hx-trigger") is None


@pytest.mark.parametrize(
    "content, status",
    [
        (b'{"content": "Imported news"}', 204),
        (b"\xff\xfe\x00", 400),
    ],
)
def test_create_news_item_from_file_validates_json_content(authenticated_client, responses_mock, htmx_header, content, status):
    if status == 204:
        responses_mock.post(f"{Config.TARANIS_CORE_URL}/assess/import", json={"message": "Imported"})

    response = authenticated_client.post(
        url_for("assess.create_news_item"),
        data={"file": (BytesIO(content), "news.json", "application/octet-stream")},
        headers=htmx_header,
    )

    assert response.status_code == status
    if status == 204:
        assert response.headers["HX-Redirect"] == url_for("assess.assess")
        assert json.loads(responses_mock.calls[0].request.body) == {"content": "Imported news"}
    else:
        assert "Invalid JSON file." in response.text
        assert not responses_mock.calls


def test_create_news_item_from_url_posts_simple_web_collector_payload(authenticated_client, responses_mock):
    fetch_id = "0e1cdd45-33ee-4720-bd82-505ca74b68e1"
    endpoint = f"{Config.TARANIS_CORE_URL}/assess/news-items/fetch"
    responses_mock.post(endpoint, status=202, json={"id": fetch_id})
    responses_mock.get(f"{endpoint}/{fetch_id}", status=503)
    responses_mock.get(f"{endpoint}/{fetch_id}", status=503, json={"error": "Collection was skipped.", "skipped": True})
    responses_mock.get(f"{endpoint}/{fetch_id}", json={"story_ids": ["story-1"], "warning": "Some articles were skipped."})

    response = authenticated_client.post(
        url_for("assess.create_news_item"),
        data={
            "fetch_url": "https://example.com/story",
            "parameters[XPATH]": "//article",
            "parameters[TLP_LEVEL]": "green",
            "parameters[BROWSER_MODE]": "true",
            "parameters[DIGEST_SPLITTING]": "false",
            "parameters[DIGEST_SPLITTING_LIMIT]": "30",
        },
    )

    assert response.status_code == 202
    status_url = html.fromstring(response.text).xpath(".//@hx-get")[0]
    assert status_url == url_for("assess.url_import_status", fetch_id=fetch_id)
    unavailable = authenticated_client.get(status_url, headers={"HX-Request": "true"})
    assert unavailable.status_code == 503
    retry_button = html.fromstring(unavailable.text).xpath("//button[@hx-get]")[0]
    assert retry_button.text == "Check status"
    assert "load" not in retry_button.get("hx-trigger")
    skipped = authenticated_client.get(status_url, headers={"HX-Request": "true"})
    assert skipped.status_code == 503 and "Collection was skipped." in skipped.text
    assert "Check status" not in skipped.text
    result = authenticated_client.get(status_url, headers={"HX-Request": "true"})
    assert result.headers["HX-Redirect"] == url_for("assess.story_edit", story_id="story-1")
    with authenticated_client.session_transaction() as browser_session:
        assert ("warning", "Some articles were skipped.") in browser_session["_flashes"]
    assert responses_mock.calls[0].request.url == f"{Config.TARANIS_CORE_URL}/assess/news-items/fetch"
    assert responses_mock.calls[0].request.body
    assert json.loads(responses_mock.calls[0].request.body) == {
        "id": "manual",
        "type": "simple_web_collector",
        "parameters": {
            "WEB_URL": "https://example.com/story",
            "XPATH": "//article",
            "TLP_LEVEL": "green",
            "BROWSER_MODE": True,
            "DIGEST_SPLITTING": False,
            "DIGEST_SPLITTING_LIMIT": 30,
        },
    }


@pytest.mark.parametrize(
    "parameters, message",
    [
        ({"parameters[ADDITIONAL_HEADERS]": "invalid"}, "Additional headers"),
        ({"parameters[DIGEST_SPLITTING]": "true"}, "XPath selecting article links is required"),
        ({"parameters[DIGEST_SPLITTING_LIMIT]": "0"}, "Digest splitting limit"),
    ],
)
def test_url_collection_rejects_invalid_settings_without_contacting_core(authenticated_client, responses_mock, parameters, message):
    response = authenticated_client.post(url_for("assess.create_news_item"), data={"fetch_url": "https://example.com/story", **parameters})
    assert response.status_code == 400
    assert message in html.fromstring(response.text).text_content()
    assert not responses_mock.calls


def test_story_share_page_loads_connectors_from_assess_endpoint(authenticated_client_basic, responses_mock):
    story_id = "story-1"
    connector_id = "connector-1"

    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories/{story_id}",
        json={"id": story_id, "title": "Shared Story", "links": ["https://example.com/story"]},
    )
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/connectors",
        json={
            "total_count": 1,
            "items": [
                {
                    "id": connector_id,
                    "name": "MISP Connector",
                    "description": "User-visible connector",
                    "type": "misp_connector",
                }
            ],
        },
    )

    response = authenticated_client_basic.get(url_for("assess.share_story", story_id=story_id))

    assert response.status_code == 200
    assert connector_id in response.text
    assert "MISP Connector" in response.text
    tree = html.fromstring(response.text)
    share_form = tree.xpath('//form[@action="/story/sharing"]')[0]
    assert share_form.get("method") == "post"
    assert share_form.xpath('./input[@name="story_ids"]/@value') == [story_id]
    assert share_form.xpath('.//select[@id="connector"]/option[1]/@value') == [""]
    assert all(call.request.url != f"{Config.TARANIS_CORE_URL}/config/connectors" for call in responses_mock.calls)


def test_story_share_redirects_to_story_without_htmx(authenticated_client_basic, responses_mock):
    responses_mock.post(
        f"{Config.TARANIS_CORE_URL}/assess/story/connector-1/share",
        json={"message": "Story shared"},
    )

    response = authenticated_client_basic.post(
        url_for("assess.submit_share_story"),
        data={"story_ids": "story-1", "connector": "connector-1"},
    )

    assert response.status_code == 302
    assert response.headers["Location"] == url_for("assess.story", story_id="story-1")
    assert json.loads(responses_mock.calls[0].request.body) == {"story_ids": ["story-1"]}


def test_story_share_validation_preserves_story_ids_without_htmx(authenticated_client_basic):
    response = authenticated_client_basic.post(
        url_for("assess.submit_share_story"),
        data=MultiDict([("story_ids", "story-1"), ("story_ids", "story-2")]),
    )

    assert response.status_code == 302
    location = urlparse(response.headers["Location"])
    assert location.path == url_for("assess.share_story")
    assert parse_qs(location.query) == {"story_ids": ["story-1", "story-2"]}
    with authenticated_client_basic.session_transaction() as session:
        assert session["_flashes"] == [("error", "No connector selected for sharing.")]


def test_story_share_failure_redirects_to_story_without_htmx(authenticated_client_basic, responses_mock):
    responses_mock.post(
        f"{Config.TARANIS_CORE_URL}/assess/story/connector-1/share",
        body=RuntimeError("sharing failed"),
    )

    response = authenticated_client_basic.post(
        url_for("assess.submit_share_story"),
        data={"story_ids": "story-1", "connector": "connector-1"},
    )

    assert response.status_code == 302
    assert response.headers["Location"] == url_for("assess.story", story_id="story-1")
    with authenticated_client_basic.session_transaction() as session:
        assert session["_flashes"] == [("error", "Failed to share stories with connector.")]


def test_story_report_page_searches_older_reports_without_htmx(authenticated_client_basic, responses_mock):
    story_ids = ["story-1", "story-2"]
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/analyze/report-items",
        json={"total_count": 21, "items": [{"id": "report-1", "title": "Weekly & monthly report", "report_item_type_id": "report-type-1"}]},
    )

    response = authenticated_client_basic.get(
        url_for("assess.report_story", story_ids=story_ids, bookmark_id="collection", search="Weekly & monthly", page=2)
    )

    assert response.status_code == 200
    assert parse_qs(urlparse(responses_mock.calls[-1].request.url).query) == {"page": ["2"], "limit": ["20"], "search": ["Weekly & monthly"]}
    tree = html.fromstring(response.text)
    search_form = tree.xpath('//form[@method="get" and @action="/story/report"]')[0]
    assert search_form.xpath('.//input[@name="search"]/@value') == ["Weekly & monthly"]
    assert tree.xpath('//button[@name="page" and not(@disabled)]/@value') == ["1"]
    report_form = tree.xpath('//form[@method="post" and @action="/story/report"]')[0]
    for form in (search_form, report_form):
        assert form.xpath('./input[@name="story_ids"]/@value') == story_ids
        assert form.xpath('./input[@name="bookmark_id"]/@value') == ["collection"]
    assert report_form.xpath('.//option[@value="report-1"]/text()') == ["Weekly & monthly report"]


def test_story_report_dialog_paging_and_submission(authenticated_client_basic, responses_mock, htmx_header):
    reports_url = f"{Config.TARANIS_CORE_URL}/analyze/report-items"
    responses_mock.get(
        reports_url,
        json={"total_count": 21, "items": [{"id": "report-1", "title": "Weekly report", "report_item_type_id": "report-type-1"}]},
    )

    response = authenticated_client_basic.get(
        url_for("assess.report_story", story_ids="story-1"),
        headers=htmx_header,
    )

    form = html.fromstring(response.text).xpath('//form[@method="post"]')[0]
    assert form.get("hx-on::after:request") == (
        "if (ctx.response.status < 400) document.getElementById('share_story_to_report_dialog')?.close()"
    )
    assert [form.get(f"hx-status:{status}") for status in ("400", "4xx", "5xx")] == [
        "target:#notification-bar",
        "target:#notification-bar",
        "target:#notification-bar",
    ]
    assert form.xpath('.//button[@name="page" and not(@disabled)]/@value') == ["2"]

    responses_mock.replace("GET", reports_url, json={"total_count": 20, "items": []})
    response = authenticated_client_basic.get(
        url_for("assess.report_story", story_ids="story-1", page=2),
        headers={**htmx_header, "HX-Target": "story-report-results"},
    )
    results = html.fromstring(response.text).get_element_by_id("story-report-results")
    assert results.xpath('.//button[@form="story-report-search" and @name="page" and not(@disabled)]/@value') == ["1"]
    assert "No reports found." not in results.text_content()
    assert results.xpath('.//button[@data-testid="share-to-report-dialog-button" and @disabled]')


def test_story_dialog_actions_return_core_failure_status(authenticated_client_basic, responses_mock, htmx_header):
    responses_mock.post(
        f"{Config.TARANIS_CORE_URL}/analyze/report-items/report-1/stories",
        json={"error": "Unable to add stories"},
        status=422,
    )
    responses_mock.post(
        f"{Config.TARANIS_CORE_URL}/assess/stories/group",
        json={"error": "Unable to cluster stories"},
        status=409,
    )

    report_response = authenticated_client_basic.post(
        url_for("assess.submit_report_story"),
        headers=htmx_header,
        data={"story_ids": "story-1", "report": "report-1"},
    )
    cluster_response = authenticated_client_basic.post(
        url_for("assess.submit_cluster_story"),
        headers=htmx_header,
        data=MultiDict(
            [
                ("story_ids", "story-1"),
                ("story_ids", "story-2"),
                ("revision-story-1", "3"),
                ("revision-story-2", "7"),
                ("revision-id-story-1", "first"),
                ("revision-id-story-2", "second"),
            ]
        ),
    )

    assert report_response.status_code == 422
    assert "Unable to add stories" in report_response.text
    assert cluster_response.status_code == 409
    assert "Unable to cluster stories" in cluster_response.text


def test_add_story_to_report_redirects_to_story_without_htmx(authenticated_client_basic, responses_mock):
    responses_mock.post(
        f"{Config.TARANIS_CORE_URL}/analyze/report-items/report-1/stories",
        json={"message": "Story added to report"},
    )

    response = authenticated_client_basic.post(
        url_for("assess.submit_report_story"),
        data={"story_ids": "story-1", "report": "report-1"},
    )

    assert response.status_code == 302
    assert response.headers["Location"] == url_for("assess.story", story_id="story-1")
    assert json.loads(responses_mock.calls[0].request.body) == ["story-1"]


def test_add_story_to_report_redirects_to_bookmark_without_htmx(authenticated_client_basic, responses_mock):
    responses_mock.post(
        f"{Config.TARANIS_CORE_URL}/analyze/report-items/report-1/stories",
        json={"message": "Story added to report"},
    )

    response = authenticated_client_basic.post(
        url_for("assess.submit_report_story", bookmark_id="bookmark-1"),
        data={"story_ids": "story-1", "report": "report-1"},
    )

    assert response.status_code == 302
    assert response.headers["Location"] == url_for("assess.bookmark", bookmark_id="bookmark-1")


def test_add_story_to_report_rejects_missing_story_ids_without_htmx(authenticated_client_basic, responses_mock):
    response = authenticated_client_basic.post(
        url_for("assess.submit_report_story"),
        data={"report": "report-1"},
    )

    assert response.status_code == 302
    assert response.headers["Location"] == url_for("assess.assess")
    assert not responses_mock.calls
    with authenticated_client_basic.session_transaction() as session:
        assert session["_flashes"] == [("error", "No stories selected for reporting.")]


def test_add_story_to_report_rejects_missing_report_without_htmx(authenticated_client_basic, responses_mock):
    response = authenticated_client_basic.post(
        url_for("assess.submit_report_story", bookmark_id="bookmark-1"),
        data=MultiDict([("story_ids", "story-1"), ("story_ids", "story-2")]),
    )

    assert response.status_code == 302
    location = urlparse(response.headers["Location"])
    assert location.path == url_for("assess.report_story")
    assert parse_qs(location.query) == {"bookmark_id": ["bookmark-1"], "story_ids": ["story-1", "story-2"]}
    assert not responses_mock.calls
    with authenticated_client_basic.session_transaction() as session:
        assert session["_flashes"] == [("error", "No report selected.")]


def test_story_sharing_dialog_still_renders_when_connector_loading_fails(
    authenticated_client_basic, htmx_header, monkeypatch, responses_mock
):
    story_id = "story-1"

    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories/{story_id}",
        json={"id": story_id, "title": "Shared Story", "links": ["https://example.com/story"]},
    )

    def raise_connector_loading_error(*args, **kwargs):
        raise RuntimeError("permission lookup failed")

    monkeypatch.setattr("frontend.views.story_views.DataPersistenceLayer.get_objects", raise_connector_loading_error)

    response = authenticated_client_basic.get(url_for("assess.share_story", story_id=story_id), headers=htmx_header)

    assert response.status_code == 200
    assert "Share Stories" in response.text
    assert "Shared Story" not in response.text
    assert "Connector sharing is not available for your account" in response.text
    assert "Share via email" in response.text
    assert "Export to JSON" in response.text

    tree = html.fromstring(response.text)
    connector_select = tree.xpath('//select[@id="connector"]')
    assert len(connector_select) == 0


def test_story_sharing_dialog_still_renders_when_connector_loading_is_forbidden(
    authenticated_client_basic, htmx_header, monkeypatch, responses_mock
):
    story_id = "story-1"

    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/assess/stories/{story_id}",
        json={"id": story_id, "title": "Shared Story", "links": ["https://example.com/story"]},
    )

    def raise_connector_loading_error(*args, **kwargs):
        raise Forbidden("connector access denied")

    monkeypatch.setattr("frontend.views.story_views.DataPersistenceLayer.get_objects", raise_connector_loading_error)

    response = authenticated_client_basic.get(url_for("assess.share_story", story_id=story_id), headers=htmx_header)

    assert response.status_code == 200
    assert "Share Stories" in response.text
    assert "Connector sharing is not available for your account" in response.text
    assert "Share via email" in response.text
    assert "Export to JSON" in response.text

    tree = html.fromstring(response.text)
    connector_select = tree.xpath('//select[@id="connector"]')
    assert len(connector_select) == 0


def test_handle_news_item_response_returns_notification_and_content(app, monkeypatch):
    monkeypatch.setattr(StoryView, "get_notification_from_response", lambda response, oob=True: "notification")

    response = SimpleNamespace(ok=True, json=lambda: {"story_id": "story-1"})

    with app.test_request_context("/"):
        result = StoryView._handle_news_item_response(
            response,
            content_builder=lambda _story_id: "<div>content</div>",
            redirect_on_story=False,
        )

    assert result.status_code == 200  # type: ignore
    assert result.get_data(as_text=True) == "notification<div>content</div>"  # type: ignore


def test_ungroup_news_item_conflict_opens_confirmation_dialog(authenticated_client, responses_mock, htmx_header):
    responses_mock.put(
        f"{Config.TARANIS_CORE_URL}/assess/news-items/ungroup",
        json={"error": "Ungrouping removes the story from reports", "reports": [{"id": "report-1", "title": "Weekly <CERT> report"}]},
        status=409,
    )

    response = authenticated_client.post(
        url_for("assess.ungroup", story_id="story-1"), headers=htmx_header, data={"revision": 3, "news_item_ids[]": ["news-1"]}
    )

    assert response.status_code == 200
    assert response.headers["HX-Retarget"] == "body"
    assert response.headers["HX-Reswap"] == "beforeend"
    assert response.headers["HX-Reselect"] == "#ungroup_confirm_dialog"
    dialog = html.fromstring(response.text).xpath('//dialog[@id="ungroup_confirm_dialog"]')[0]
    assert dialog.xpath('.//*[@data-test-id="affected-reports"]//li')[0].text_content().strip() == "Weekly <CERT> report"
    confirm_button = dialog.xpath('.//*[@data-test-id="ungroup-confirm"]')[0]
    assert json.loads(confirm_button.get("hx-vals")) == {"revision": 3, "news_item_ids[]": ["news-1"], "confirm": "true"}


def test_confirmed_ungroup_news_item_error_only_returns_notification(authenticated_client, responses_mock, htmx_header):
    responses_mock.put(
        f"{Config.TARANIS_CORE_URL}/assess/news-items/ungroup?confirm=true",
        json={"error": "User is not allowed to update report"},
        status=403,
    )

    response = authenticated_client.post(
        url_for("assess.ungroup", story_id="story-1"),
        headers=htmx_header,
        data={"revision": 3, "news_item_ids[]": ["news-1"], "confirm": "true"},
    )

    assert response.status_code == 403
    assert parse_qs(urlparse(responses_mock.calls[0].request.url).query) == {"confirm": ["true"]}
    notification = html.fromstring(response.text)
    assert notification.get("id") == "notification-bar"
    assert notification.get("hx-swap-oob") is None
    assert "User is not allowed to update report" in notification.text_content()


def test_confirmed_ungroup_news_item_connection_error_returns_server_error(authenticated_client, responses_mock, htmx_header):
    responses_mock.put(
        f"{Config.TARANIS_CORE_URL}/assess/news-items/ungroup?confirm=true",
        body=RequestException("private transport detail"),
    )

    response = authenticated_client.post(
        url_for("assess.ungroup", story_id="story-1"),
        headers=htmx_header,
        data={"revision": 3, "news_item_ids[]": ["news-1"], "confirm": "true"},
    )

    # A non-2xx status routes the error to the notification bar instead of being swapped as a success.
    assert response.status_code == 500
    assert "Failed to ungroup news item." in response.text
    assert "private transport detail" not in response.text


@pytest.mark.parametrize(
    ("core_kwargs", "status", "message"),
    [
        ({"json": {"error": "NewsItem not found"}, "status": 404}, 404, "NewsItem not found"),
        ({"json": {"error": "User does not have write access to this news item"}, "status": 403}, 403, "write access"),
        ({"json": {"error": "Story is assigned to a report"}, "status": 400}, 400, "Story is assigned to a report"),
        ({"body": RequestException("private transport detail")}, 500, "Failed to delete news item"),
    ],
    ids=["missing", "forbidden", "in-report", "connection-error"],
)
def test_delete_news_item_error_only_returns_notification(authenticated_client, responses_mock, htmx_header, core_kwargs, status, message):
    responses_mock.delete(f"{Config.TARANIS_CORE_URL}/assess/news-items/news-1", **core_kwargs)
    # Without a story ID, rendering a story card would request the story list as if it were a story.
    responses_mock.get(f"{Config.TARANIS_CORE_URL}/assess/stories/", json={"items": [], "counts": {"total_count": 0}})

    response = authenticated_client.delete(url_for("assess.delete_news_item", news_item_id="news-1"), headers=htmx_header)

    assert response.status_code == status
    assert [call.request.method for call in responses_mock.calls] == ["DELETE"]
    notification = html.fromstring(response.text)
    assert notification.get("id") == "notification-bar"
    assert notification.get("hx-swap-oob") is None
    assert message in notification.text_content()
    assert "private transport detail" not in response.text
