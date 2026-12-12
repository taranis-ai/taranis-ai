import pytest
from flask import url_for
from lxml import html

from frontend.config import Config


@pytest.fixture
def preview_url(app):
    with app.app_context():
        return url_for("admin.osint_source_preview", osint_source_id="source-1")


def test_preview_zero_items_shows_no_results_message(authenticated_client, responses_mock, preview_url):
    # Payload mirrors exactly what collector_preview posts to core when the collector returns [].
    responses_mock.get(
        f"{Config.TARANIS_CORE_URL}/config/osint-sources/source-1/preview",
        json={
            "id": "test-job-123",
            "task": "collector_preview",
            "worker_id": "source-1",
            "status": "PREVIEW",
            "result": {
                "message": "Preview for source source-1 collected",
                "reason": None,
                "retryable": False,
                "data": [],
            },
        },
        status=200,
    )

    response = authenticated_client.get(preview_url)

    assert response.status_code == 200
    tree = html.fromstring(response.text)
    messages = tree.xpath('//*[contains(text(), "No results found for this OSINT source.")]')
    assert messages, "Expected 'No results found for this OSINT source.' in the response"
