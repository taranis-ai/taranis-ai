import pytest
from flask import url_for
from lxml import html
from models.dashboard import TokenUsageSummary

from frontend.cache import add_user_to_cache
from frontend.config import Config
from frontend.views.admin_views.token_usage_views import build_chart_figure
from frontend.views.dashboard_views import DashboardView


TOKEN_USAGE_URL = f"{Config.TARANIS_CORE_URL}/config/token-usage"


def _summary(buckets):
    return {"start": "2026-12-01", "end": "2026-12-03", "group_by": "feature", "buckets": buckets}


USAGE_BUCKETS = [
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


def test_token_usage_page_renders_daily_chart_and_feature_table(authenticated_client, responses_mock):
    responses_mock.get(TOKEN_USAGE_URL, json=_summary(USAGE_BUCKETS))

    response = authenticated_client.get(url_for("admin.token_usage"))

    assert response.status_code == 200
    token_usage_call = next(call for call in responses_mock.calls if call.request.url.startswith(TOKEN_USAGE_URL))
    assert token_usage_call.request.params == {"group_by": "feature"}
    tree = html.fromstring(response.get_data(as_text=True))
    assert tree.xpath('//a[@data-testid="admin-menu-Token usage"]')

    assert tree.xpath('//div[@data-testid="token-usage-chart"]//div[contains(@class, "plotly-graph-div")]')
    assert tree.xpath(f'//script[@src="{url_for("base.plotly_js")}"]')
    assert "cdn.plot.ly" not in response.get_data(as_text=True)

    rows = [
        [cell.text_content().strip() for cell in row.xpath("td")] for row in tree.xpath('//table[@data-testid="token-usage-table"]/tbody/tr')
    ]
    assert rows == [
        ["Story clustering", "51,500", "500", "7,100", "–", "5", "$1.50"],
        ["Chat", "600", "400", "300", "120", "3", "< $0.01"],
    ]
    assert "2 calls without usage data" in response.get_data(as_text=True)


def test_token_usage_chart_stacks_daily_input_and_output():
    figure = build_chart_figure(TokenUsageSummary.model_validate(_summary(USAGE_BUCKETS)))

    # Uncached + cached + output equals input + output per day; reasoning is not stacked.
    assert {trace.name: (list(trace.x), [int(value) for value in trace.y]) for trace in figure.data} == {
        "Uncached input": (["Dec 1", "Dec 2", "Dec 3"], [50600, 0, 1500]),
        "Cached input": (["Dec 1", "Dec 2", "Dec 3"], [400, 0, 500]),
        "Output": (["Dec 1", "Dec 2", "Dec 3"], [7300, 0, 100]),
    }
    assert figure.layout.barmode == "relative"


def test_plotly_js_is_served_locally_with_long_cache(app, monkeypatch):
    monkeypatch.setitem(app.config, "DEBUG", False)  # security headers, including CSP, apply outside DEBUG only

    response = app.test_client().get(url_for("base.plotly_js"))

    assert response.status_code == 200
    assert response.mimetype == "text/javascript"
    assert response.headers["Cache-Control"] == "public, max-age=31536000"
    assert "script-src 'self'" in response.headers["Content-Security-Policy"]
    assert b"plotly" in response.data[:2000].lower()
    response.close()
    assert "cdn.plot.ly" not in DashboardView.render_country_chart([{"name": "Austria", "size": 3}])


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
    assert 'data-testid="token-usage-chart"' not in page
    assert "boom" not in page


def test_token_usage_requires_admin_operations(authenticated_client, auth_user):
    config_admin = auth_user.model_copy(update={"permissions": [p for p in auth_user.permissions if p != "ADMIN_OPERATIONS"]})
    add_user_to_cache(config_admin.model_dump(mode="json"))

    assert authenticated_client.get(url_for("admin.token_usage")).status_code == 403
