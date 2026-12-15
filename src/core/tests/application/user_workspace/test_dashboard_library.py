from core.model.role import Role
from core.model.role_based_access import ItemType
from tests.application.support.rbac import create_rbac_source_story, grant_acl


ROOT = "/api/dashboard/library"


def test_board_sharing_resolves_cards_as_viewer_and_revokes_access(client, session, auth_header, auth_header_user_permissions):
    owner, viewer = auth_header, auth_header_user_permissions
    _, hidden, _ = create_rbac_source_story("hidden from dashboard reader")
    allowed, visible, _ = create_rbac_source_story("visible in dashboard")
    grant_acl(Role.filter_by_name("User"), ItemType.OSINT_SOURCE, allowed.id)
    bookmarks = "/api/assess/bookmarks"
    collection = client.post(bookmarks, headers=owner, json={"name": "Handover"}).json["id"]
    assert client.post(f"{bookmarks}/{collection}/stories", headers=owner, json={"story_ids": [visible.id, hidden.id]}).status_code == 200
    criteria = {"search": "morning watch"}
    search = {"id": "watch", "name": "Watch", "filters": criteria}
    profile = "/api/users/profile"
    assert client.put(profile, headers=owner, json={"assess_saved_filters": [search]}).status_code == 200
    key = f"bookmark:{collection}"
    layout = {"name": "Morning", "cards": ["search:watch", key, "assess"]}
    response = client.post(f"{ROOT}/items", headers=owner, json=layout)
    assert response.status_code == 201
    board_id = response.json["id"]
    board = f"{ROOT}/items/{board_id}"
    assert client.get(board, headers=viewer).status_code == 404
    shared = layout | {"shared": True, "revision": response.json["revision"]}
    shared["revision"] = client.put(board, headers=owner, json=shared).json["revision"]
    assert [i["id"] for i in client.get(f"{ROOT}/directory?q=Morning", headers=viewer).json["items"]] == [board_id]
    assert client.put(board + "/pin", headers=viewer).status_code == 200
    assert client.get(f"{ROOT}/navigation", headers=viewer).json["items"][0]["pinned"]
    assert client.put(board, headers=viewer, json=layout).status_code == 404
    detail = client.get(board + "?history=1", headers=viewer).json
    assert "history" not in detail
    cards = detail["cards"]
    assert [c["key"] for c in cards] == layout["cards"]
    assert cards[1]["count"] == 1
    assert client.get(board + "/card", headers=viewer, query_string={"key": key}).json["stories"] == [
        {"id": visible.id, "title": visible.title}
    ]
    search_url = board + "/card?key=search:watch"
    assert client.get(search_url, headers=viewer).json["filters"] == criteria
    assert client.get(f"{bookmarks}/{collection}", headers=viewer).status_code == 404
    assert not client.get(f"{ROOT}/directory?kind=search", headers=viewer).json["items"]
    assert client.put(profile, headers=owner, json={"assess_saved_filters": []}).status_code == 200
    replacement = search | {"filters": {"search": "private"}}
    assert client.put(profile, headers=owner, json={"assess_saved_filters": [replacement]}).status_code == 200
    assert client.get(search_url, headers=viewer).status_code == 404
    current = client.get(board + "?history=1", headers=owner).json
    assert current["history"][-1] == shared
    private = {"name": "Morning", "cards": [key], "revision": current["revision"]}
    assert client.put(board, headers=owner, json=private).status_code == 200
    assert client.put(board, headers=owner, json=shared | {"name": "Renamed"}).status_code == 409
    assert client.delete(board, headers=owner, query_string={"revision": private["revision"]}).status_code == 409
    assert client.get(board + "/card", headers=viewer, query_string={"key": key}).status_code == 404
    assert not client.get(f"{ROOT}/navigation", headers=viewer).json["items"]


def test_standalone_shares_resolve_live_and_cannot_be_reshared_after_revocation(client, session, auth_header, auth_header_user_permissions):
    owner, viewer = auth_header, auth_header_user_permissions
    search = {"id": "watch", "name": "Watch", "filters": {"search": "initial"}}
    profile = "/api/users/profile"
    client.put(profile, headers=owner, json={"assess_saved_filters": [search]})
    bookmark = client.post("/api/assess/bookmarks", headers=owner, json={"name": "Review"}).json["id"]
    sources = {"search": "watch", "bookmark": bookmark}
    keys = []
    for kind, source_id in sources.items():
        path = f"{ROOT}/sources/{kind}/{source_id}"
        assert client.put(path, headers=viewer).status_code == 404
        assert client.put(path, headers=owner).json["shared"]
        item_id = client.get(f"{ROOT}/directory?kind={kind}", headers=viewer).json["items"][0]["id"]
        assert client.put(f"{ROOT}/items/{item_id}/pin", headers=viewer).status_code == 200
        keys.append(f"shared:{item_id}")
    board_id = client.post(f"{ROOT}/items", headers=viewer, json={"name": "Team", "shared": True, "cards": keys}).json["id"]
    board = f"{ROOT}/items/{board_id}"
    search.update(name="New name", filters={"search": "updated"})
    client.put(profile, headers=owner, json={"assess_saved_filters": [search]})
    assert client.get(board + "/card", headers=viewer, query_string={"key": keys[0]}).json["filters"] == search["filters"]
    assert client.get(f"{ROOT}/directory?q=New%20name", headers=viewer).json["items"][0]["pinned"]
    for (kind, source_id), key in zip(sources.items(), keys, strict=True):
        assert client.delete(f"{ROOT}/sources/{kind}/{source_id}", headers=owner).status_code == 200
        assert client.get(board + "/card", headers=viewer, query_string={"key": key}).status_code == 404
    assert [i["id"] for i in client.get(f"{ROOT}/navigation", headers=viewer).json["items"]] == [board_id]
