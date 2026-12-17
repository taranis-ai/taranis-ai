from flask import render_template, url_for
from lxml import html

from frontend.cache import add_user_to_cache
from frontend.config import Config


def test_tactical_lists_imported_assets_with_shared_pagination(authenticated_client_basic, auth_user_basic, responses_mock):
    reader = auth_user_basic.model_copy(deep=True)
    reader.permissions = ["ASSETS_ACCESS"]
    add_user_to_cache(reader.model_dump(mode="json"))
    endpoint = url_for("assets.tactical")
    api_url = f"{Config.TARANIS_CORE_URL}/assets/tactical"
    row = {
        "id": "workload-1",
        "name": "cloud-app",
        "host": "dockerhost",
        "scope": "dockerhost/docker/compose/cloud/app/1",
        "source": "testbed",
        "has_sbom": True,
        "services": ["Apache 2.4"],
        "service_count": 1,
    }
    responses_mock.get(api_url, json={"page": 2, "limit": 5, "total_count": 6, "items": [row]})
    response = authenticated_client_basic.get(endpoint, query_string={"page": 2, "limit": 5})
    assert response.status_code == 200
    assert responses_mock.calls[-1].request.params == {"page": "2", "limit": "5"}
    tree = html.fromstring(response.text)
    assert tree.xpath("//nav//a[@href=$endpoint]", endpoint=endpoint)
    table_row = tree.xpath("//tbody/tr")[0]
    assert "Apache 2.4" in table_row.text_content() and row["scope"] in table_row.text_content()
    for view in ("asset_services", "asset_sbom"):
        assert table_row.xpath(".//a[@href=$url]", url=url_for(f"assets.{view}", asset_id=row["id"]))
    assert "Page 2 of 2" in tree.text_content()
    assert tree.xpath('//a[normalize-space()="‹" and contains(@href, "page=1")]')
    responses_mock.replace("GET", api_url, json={"items": [], "total_count": 0, "page": 1, "limit": 5})
    assert "No imported assets" in authenticated_client_basic.get(endpoint).text
    responses_mock.replace("GET", api_url, status=403, json={"error": "Private upstream details"})
    denied = authenticated_client_basic.get(endpoint)
    assert denied.status_code == 403 and "Private upstream details" not in denied.text
    assert "Unable to load" in denied.text


def test_tactical_requires_asset_access(app, authenticated_client_basic, auth_user_basic, responses_mock):
    reader = auth_user_basic.model_copy(deep=True)
    reader.permissions = ["ASSESS_ACCESS"]
    add_user_to_cache(reader.model_dump(mode="json"))
    endpoint = url_for("assets.tactical")

    assert authenticated_client_basic.get(endpoint).status_code == 403
    with app.test_request_context("/"):
        navbar = render_template("partials/navbar.html", is_admin=False, current_user=reader, chat_enabled=False)
    assert not html.fromstring(f"<div>{navbar}</div>").xpath("//nav//a[@href=$endpoint]", endpoint=endpoint)
    assert not responses_mock.calls
