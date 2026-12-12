import copy

from flask import json

from tests.application.support.builders import reviewed_stories


class TestStoryAssessWorkerUpdates:
    base_uri_assess = "/api/assess"
    base_uri_worker = "/api/worker"
    base_uri_connectors = "/api/connectors"

    def test_prevent_item_deletion_on_grouping(
        self, client, misp_story_from_news_items_id, full_story_with_multiple_items_id, story_conflict_resolution_1, api_header, auth_header
    ):
        misp_story_id, _ = misp_story_from_news_items_id
        full_story_id, _ = full_story_with_multiple_items_id
        # assert worker story
        response = client.get(f"{self.base_uri_assess}/story/{misp_story_id}", headers=auth_header)
        assert response.status_code == 200, "Worker story should be fetched successfully"
        story_data = response.get_json()
        assert story_data.get("id") == misp_story_id, "The fetched worker story should match"
        assert len(story_data.get("news_items")) == 3, "Worker story should have 3 news items"
        news_items = story_data.get("news_items")
        news_item_story_ids = {item.get("story_id") for item in news_items}
        assert len(news_item_story_ids) == 1, "Worker story should have one story_id across all news items"

        response = client.get(f"{self.base_uri_assess}/story/{full_story_id}", headers=auth_header)
        assert response.status_code == 200
        full_story_news_items_ids = [item.get("id") for item in response.get_json().get("news_items")]

        saved_order = [item["id"] for item in reversed(news_items)]
        for story_id, original_ids in ((misp_story_id, [item["id"] for item in news_items]), (full_story_id, full_story_news_items_ids)):
            response = client.put(
                f"{self.base_uri_assess}/stories/{story_id}/news-item-order",
                headers=auth_header,
                json={
                    "news_item_ids": list(reversed(original_ids)),
                    "expected_news_item_ids": original_ids,
                    "revision": reviewed_stories(client, auth_header, story_id)["stories"][0]["revision"],
                },
            )
            assert response.status_code == 200
        full_story_news_items_ids.reverse()

        # 3. Ungroup the specified news item from the full story
        ungroup_item_id = full_story_news_items_ids[0]
        ungroup_resp = client.put(
            f"{self.base_uri_assess}/news-items/ungroup",
            json=reviewed_stories(client, auth_header, full_story_id, item_ids=[ungroup_item_id]),
            headers=auth_header,
        )
        assert ungroup_resp.status_code == 200
        new_story_id = ungroup_resp.get_json().get("new_stories_ids")[0]
        assert new_story_id, "Ungrouping should create a new story"

        # 4. Now group the worker story with the full story
        group_payload = reviewed_stories(client, auth_header, misp_story_id, full_story_id)
        group_resp = client.put(f"{self.base_uri_assess}/stories/group", json=group_payload, headers=auth_header)
        assert group_resp.status_code == 200
        clustered_id = group_resp.get_json()["id"]
        assert clustered_id == misp_story_id, "The grouped story should have the same ID as the worker story"

        # 5. Fetch the grouped story
        grouped_resp = client.get(f"{self.base_uri_assess}/story/{clustered_id}", headers=auth_header)
        assert grouped_resp.status_code == 200
        items = grouped_resp.get_json()["news_items"]
        expected_ids = list(dict.fromkeys(item_id for item_id in saved_order + full_story_news_items_ids if item_id != ungroup_item_id))
        actual_ids = [news_item.get("id") for news_item in items]

        assert len(actual_ids) == 4
        assert expected_ids == actual_ids, "Grouping should preserve destination and source order"

        # Update worker_story with the original worker story_data
        story_data["id"] = misp_story_id
        update_resp = client.post(f"{self.base_uri_worker}/misp/stories", json=[story_data], headers=api_header)
        assert update_resp.status_code == 409
        assert isinstance(update_resp.get_json().get("details"), dict)
        assert update_resp.get_json().get("details").get("errors")[0].get("conflict", {}).get("local", {}).get("id") == misp_story_id

        # Check if story stayed intact
        response = client.get(f"{self.base_uri_assess}/story/{misp_story_id}", headers=auth_header)
        assert response.status_code == 200
        assert response.get_json().get("id") == misp_story_id, "The worker story should remain unchanged after grouping"
        assert len(response.get_json().get("news_items")) == len(expected_ids), "The worker story should have the same number of news items"
        assert all(item["story_id"] == misp_story_id for item in response.json["news_items"])

        endpoint = f"{self.base_uri_connectors}/conflicts/stories/{misp_story_id}"
        first_version = client.get(endpoint, headers=auth_header).json["version"]
        newer = {**story_data, "summary": "New connector revision"}
        assert client.post(f"{self.base_uri_worker}/misp/stories", json=[newer], headers=api_header).status_code == 409
        response = client.put(f"{endpoint}/resolve", json={**story_conflict_resolution_1, "version": first_version}, headers=auth_header)
        assert response.status_code == 409

        current = client.get(endpoint, headers=auth_header).json
        assert json.loads(current["incoming_story"])["summary"] == newer["summary"]
        selected = copy.deepcopy(story_conflict_resolution_1["resolution"])
        reviewed = next(article for article in selected["news_items"] if article["id"] in expected_ids)
        reviewed["language"] = "fr"
        response = client.put(f"{endpoint}/resolve", json={"resolution": selected, "version": current["version"]}, headers=auth_header)
        assert response.status_code == 200, "Conflict resolution should succeed"

        # Check if story is resolved correctly
        response = client.get(f"{self.base_uri_assess}/story/{misp_story_id}", headers=auth_header)
        response_data = response.get_json()
        assert response.status_code == 200
        assert response_data.get("id") == misp_story_id, "The worker story should remain unchanged after grouping"
        assert next(item for item in response_data["news_items"] if item["id"] == reviewed["id"])["language"] == "fr"
        resolved_ids = {item["id"] for item in selected["news_items"]}
        expected_resolved_order = [item_id for item_id in expected_ids if item_id in resolved_ids] + sorted(resolved_ids - set(expected_ids))
        assert [item["id"] for item in response_data["news_items"]] == expected_resolved_order
        for key in ("title", "description", "summary"):
            assert response_data[key] == selected[key]
        assert len(response_data["attributes"]) == len(selected["attributes"]) + 1  # TLP
        assert {item["content"] for item in response_data["news_items"]} == {
            "TEST CONTENT ZZZZ",
            "TEST CONTENT YYYY",
            "CVE-2020-1234 - Test Story 1",
        }


def test_story_conflict_store_update(client, misp_story_from_news_items_id, full_story_with_multiple_items_id, api_header, auth_header):
    stories = [misp_story_from_news_items_id, full_story_with_multiple_items_id]
    for story_id, original in stories:
        assert client.put(f"/api/assess/story/{story_id}", json=original, headers=auth_header).status_code == 200

    for update in ("First", "Second"):
        incoming = [{**original, "title": f"{update} update to {original['title']}"} for _, original in stories]
        assert client.post("/api/worker/misp/stories", json=incoming, headers=api_header).status_code == 409
        drafts = client.get("/api/connectors/conflicts/stories", headers=auth_header).json["conflicts"]
        for draft, (story_id, original), latest in zip(drafts, stories, incoming, strict=True):
            assert draft["story_id"] == story_id
            assert json.loads(draft["existing_story"])["title"] == original["title"]
            assert json.loads(draft["incoming_story"])["title"] == latest["title"]


def test_news_item_conflict_store_update(
    client, db, misp_story_from_news_items_id, full_story_with_multiple_items_id, api_header, auth_header
):
    from core.model.news_item_conflict import NewsItemConflict
    from core.model.story_conflict import StoryConflict

    db.session.execute(db.delete(NewsItemConflict))
    db.session.execute(db.delete(StoryConflict))
    db.session.commit()
    misp_id, misp = misp_story_from_news_items_id
    full_id, full = full_story_with_multiple_items_id
    selection = reviewed_stories(client, auth_header, misp_id, full_id)
    assert client.put("/api/assess/stories/ungroup", json=selection, headers=auth_header).status_code == 200
    stories = client.get("/api/assess/stories", headers=auth_header).json
    assert stories["counts"]["total_count"] == len(stories["items"]) == 5

    # Replays replace each draft. Dropping one MISP article must leave the other draft intact.
    for update in ("First", "Second", "Third"):
        incoming = [
            {**misp, "title": f"{update} MISP", "news_items": misp["news_items"][1:] if update == "Third" else misp["news_items"]},
            {**full, "title": "First full" if update == "First" else "Second full"},
        ]
        assert client.post("/api/worker/misp/stories", json=incoming, headers=api_header).status_code == 409
        drafts = client.get("/api/connectors/conflicts/news-items", headers=auth_header).json["items"]
        assert len(drafts) == 2
        by_id = {draft["incoming_story_id"]: draft for draft in drafts}
        for story in incoming:
            draft = by_id[story["id"]]
            assert draft["incoming_story"]["title"] == story["title"]
            assert sorted(m["news_item_id"] for m in draft["matches"]) == sorted(item["id"] for item in story["news_items"])
