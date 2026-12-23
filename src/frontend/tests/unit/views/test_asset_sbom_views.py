import json

from lxml import html
from models.sbom import InventoryComponent, SbomInventory, SbomSummary

from frontend.cache import add_user_to_cache
from frontend.config import Config


def test_confirmation_preserves_asset_details_after_error(authenticated_client, auth_user, responses_mock):
    user = auth_user.model_copy(deep=True)
    user.permissions = ["ASSETS_CREATE"]
    add_user_to_cache(user.model_dump(mode="json"))
    preview = SbomInventory(
        id="preview-1",
        filename="host.cdx.json",
        sha256="new-hash",
        imported_at="2026-10-21T12:00:00",
        summary=SbomSummary(
            spec_version="1.6",
            document_version=1,
            software_records=1,
            excluded_files=0,
            component_count=1,
            components_with_cpes=1,
            invalid_cpe_count=0,
        ),
        components=[InventoryComponent(type="library", name="openssl", cpes=["cpe:/a:openssl:openssl"])],
        page=1,
        pages=1,
    )
    preview_url = f"{Config.TARANIS_CORE_URL}/assets/sbom-imports/{preview.id}"
    responses_mock.get(preview_url, json={**preview.model_dump(mode="json"), "groups": [{"id": "default", "name": "Default"}]})
    responses_mock.post(preview_url, json={"error": "Select another group."}, status=403)
    form = {"name": "Portal", "asset_group_id": "default", "tags_text": "Production\nWeb", "description": "Internal portal"}
    response = authenticated_client.post(f"/assets/sbom-imports/{preview.id}", data=form)
    assert response.status_code == 403
    submitted = json.loads(next(call.request.body for call in responses_mock.calls if call.request.method == "POST"))
    assert submitted["tags"] == ["Production", "Web"]
    assert submitted["enable_software_matching"] is False
    tree = html.fromstring(response.text)
    assert tree.xpath('//input[@name="name"]/@value') == ["Portal"]
    assert tree.xpath('//input[@name="enable_software_matching" and not(@checked)]')
    assert tree.xpath('//textarea[@name="tags_text"]/text()') == [form["tags_text"]]
    assert tree.xpath('//textarea[@name="description"]/text()') == [form["description"]]
    assert tree.xpath('//select[@name="asset_group_id"]/option[@selected]/@value') == ["default"]

    responses_mock.post(preview_url, json={"id": "created", "message": "SBOM applied."}, status=201)
    response = authenticated_client.post(f"/assets/sbom-imports/{preview.id}", data=form, follow_redirects=True)
    assert response.status_code == 200
    assert "SBOM applied." in response.text
