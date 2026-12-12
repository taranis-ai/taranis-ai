import json

import pytest
from flask import url_for
from lxml import html

from frontend.cache import add_user_to_cache
from frontend.config import Config


TOKEN_USAGE_URL = f"{Config.TARANIS_CORE_URL}/config/token-usage"


def _summary(buckets):
    return {"start": "2026-12-01", "end": "2026-12-03", "group_by": "feature", "buckets": buckets}


def test_token_usage_page_renders_daily_chart_and_feature_table(authenticated_client, responses_mock):
    responses_mock.get(
        TOKEN_USAGE_URL,
        json=_summary(
            [
                {
                    "day": "2026-12-01",
                    "key": "chat",
                    "input_tokens": 1000,
                    "cached_input_tokens": 400,
                    "output_tokens": 300,
                    "reasoning_tokens": 120,
                    "provider_cost": 0.004,
                    "calls": 3,
                    "calls_without_usage": 1,
                },
                {"day": "2026-12-01", "key": "clustering", "input_tokens": 50000, "output_tokens": 7000, "provider_cost": 1.5, "calls": 4},
                {
                    "day": "2026-12-03",
                    "key": "clustering",
                    "input_tokens": 2000,
                    "cached_input_tokens": 500,
                    "output_tokens": 100,
                    "calls": 1,
                    "calls_without_usage": 1,
                },
            ]
        ),
    )

    response = authenticated_client.get(url_for("admin.token_usage"))

    assert response.status_code == 200
    token_usage_call = next(call for call in responses_mock.calls if call.request.url.startswith(TOKEN_USAGE_URL))
    assert token_usage_call.request.params == {"group_by": "feature"}
    tree = html.fromstring(response.get_data(as_text=True))
    assert tree.xpath('//a[@data-testid="admin-menu-Token usage"]')

    config = json.loads(tree.xpath("//div[@x-data]/@x-data")[-1].removeprefix("chart(").removesuffix(")"))
    assert config["data"]["labels"] == ["Dec 1", "Dec 2", "Dec 3"]
    stacks = {dataset["label"]: dataset["data"] for dataset in config["data"]["datasets"]}
    # Uncached + cached + output equals input + output per day; reasoning is not stacked.
    assert stacks == {"Uncached input": [50600, 0, 1500], "Cached input": [400, 0, 500], "Output": [7300, 0, 100]}

    rows = [
        [cell.text_content().strip() for cell in row.xpath("td")] for row in tree.xpath('//table[@data-testid="token-usage-table"]/tbody/tr')
    ]
    assert rows == [
        ["Story clustering", "51,500", "500", "7,100", "–", "5", "$1.50"],
        ["Chat", "600", "400", "300", "120", "3", "< $0.01"],
    ]
    assert "2 calls without usage data" in response.get_data(as_text=True)


@pytest.mark.parametrize(
    "core_response,expected",
    [
        ({"json": _summary([])}, "No token usage in the last 30 days."),
        ({"status": 500, "json": {"error": "boom"}}, "Token usage is currently unavailable."),
    ],
)
def test_token_usage_page_empty_and_unavailable_states(authenticated_client, responses_mock, core_response, expected):
    responses_mock.get(TOKEN_USAGE_URL, **core_response)

    response = authenticated_client.get(url_for("admin.token_usage"))

    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert expected in page
    assert "<canvas" not in page
    assert "boom" not in page


def test_token_usage_requires_admin_operations(authenticated_client, auth_user):
    config_admin = auth_user.model_copy(update={"permissions": [p for p in auth_user.permissions if p != "ADMIN_OPERATIONS"]})
    add_user_to_cache(config_admin.model_dump(mode="json"))

    assert authenticated_client.get(url_for("admin.token_usage")).status_code == 403
