from datetime import datetime
from pathlib import Path

import pytest
from babel.messages.frontend import CommandLineInterface
from babel.messages.mofile import read_mo
from babel.messages.pofile import read_po
from flask import render_template
from flask_babel import get_locale
from flask_jwt_extended import create_access_token
from models.user import ProfileSettings, UserProfile

import frontend.i18n as i18n_module
from frontend.auth import auth_required, render_login_page
from frontend.cache import add_user_to_cache
from frontend.filters import format_datetime


LOCAL_TIME = datetime(2026, 6, 11, 10, 30)
FRONTEND_ROOT = Path(__file__).parents[2]
TRANSLATIONS = FRONTEND_ROOT / "frontend" / "translations"


def _user_with_language(language: str, timezone: str | None = None) -> UserProfile:
    return UserProfile(
        id=f"user-{language}",
        username=f"user-{language}",
        name="Test User",
        organization={"id": "1", "name": "Test Organization"},
        permissions=["ASSESS_ACCESS"],
        profile=ProfileSettings(language=language, timezone=timezone),
        roles=[{"id": "1", "name": "User"}],
    )


def _access_token_for_user(app, user: UserProfile) -> str:
    add_user_to_cache(user.model_dump(mode="json"))
    with app.app_context():
        return create_access_token(identity=user)


def _authenticated_client_for_user(app, user: UserProfile):
    client = app.test_client()
    client.set_cookie(key=app.config["JWT_ACCESS_COOKIE_NAME"], value=_access_token_for_user(app, user))
    return client


def _request_context(app, headers: dict[str, str] | None = None, user: UserProfile | None = None, path: str = "/frontend/login"):
    request_headers = dict(headers or {})
    if user:
        request_headers["Cookie"] = f"{app.config['JWT_ACCESS_COOKIE_NAME']}={_access_token_for_user(app, user)}"
    return app.test_request_context(path, headers=request_headers)


@pytest.mark.parametrize(
    ("language", "headers", "expected_text"),
    [
        ("de", {}, "Benutzereinstellungen"),
        ("es", {"Accept-Language": "de"}, "Passwort ändern"),
    ],
)
def test_settings_page_selects_profile_or_accepted_language(app, test_cache_backend, language, headers, expected_text):
    client = _authenticated_client_for_user(app, _user_with_language(language))

    response = client.get(f"{app.config['APPLICATION_ROOT']}settings", headers=headers)

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'lang="de"' in html
    assert expected_text in html


@pytest.mark.parametrize(
    ("headers", "expected_language", "expected_text"),
    [
        ({"Accept-Language": "de"}, "de", "Benutzername"),
        ({"Accept-Language": "de-AT,en-US;q=0.9,en;q=0.8"}, "de", "Benutzername"),
        ({}, "en", "Username"),
    ],
)
def test_login_page_selects_locale(app, headers, expected_language, expected_text, monkeypatch):
    error_messages: list[str] = []
    monkeypatch.setattr(i18n_module.logger, "error", error_messages.append)

    with _request_context(app, headers):
        html = render_login_page()

    assert str(get_locale()) == expected_language
    assert f'lang="{expected_language}"' in html
    assert expected_text in html
    assert error_messages == []


def test_authenticated_timezone_formats_naive_utc_datetime_as_local_time(app, test_cache_backend):
    user = _user_with_language("de", timezone="Europe/Vienna")
    protected_view = auth_required()(lambda: format_datetime(LOCAL_TIME))

    with _request_context(app, {"Accept-Language": "de"}, user, path="/frontend/settings"):
        assert protected_view() == "11. Juni 2026 12:30"


def test_unexpected_unauthenticated_i18n_logs_once_and_falls_back(app, monkeypatch):
    error_messages: list[str] = []
    monkeypatch.setattr(i18n_module.logger, "error", error_messages.append)

    with app.test_request_context("/frontend/settings", headers={"Accept-Language": "de"}):
        assert i18n_module.select_locale() == "de"
        assert i18n_module.select_timezone() == app.config["BABEL_DEFAULT_TIMEZONE"]

    assert error_messages == ["i18n requested without authenticated user; route should verify JWT before rendering"]


def test_timezone_cookie_does_not_affect_datetime_formatting(app):
    with _request_context(app, {"Accept-Language": "de", "Cookie": "taranis_timezone=Europe/Vienna"}):
        assert format_datetime(LOCAL_TIME) == "11. Juni 2026 10:30"


def test_german_catalog_translates_every_extracted_string(tmp_path, monkeypatch):
    monkeypatch.chdir(FRONTEND_ROOT)
    extracted_pot = tmp_path / "messages.pot"
    CommandLineInterface().run(["pybabel", "--quiet", "extract", "-F", "babel.cfg", "-o", str(extracted_pot), "frontend"])

    def message_ids(catalog):
        return {message.id for message in catalog if message.id}

    with extracted_pot.open("rb") as extracted, (TRANSLATIONS / "messages.pot").open("rb") as template:
        extracted_ids, template_ids = message_ids(read_po(extracted)), message_ids(read_po(template))
    with (TRANSLATIONS / "de/LC_MESSAGES/messages.po").open("rb") as po, (TRANSLATIONS / "de/LC_MESSAGES/messages.mo").open("rb") as mo:
        german, compiled = read_po(po), read_mo(mo)

    # Source strings and catalogs must match both ways: nothing missing and nothing stale.
    assert template_ids == extracted_ids
    assert message_ids(german) == extracted_ids
    assert not german.obsolete
    untranslated = [message.id for message in german if message.id and (message.fuzzy or not message.string)]
    assert untranslated == []
    assert [(message.id, errors) for message, errors in german.check()] == []
    assert {message.id: message.string for message in compiled if message.id} == {
        message.id: message.string for message in german if message.id
    }


def test_core_restriction_messages_render_in_user_language(app, test_cache_backend):
    restriction = "Some linked reports or stories are restricted, so the render can't be shown or downloaded."
    render_notification = auth_required()(lambda message: render_template("notification/index.html", notification={"message": message}))

    with _request_context(app, user=_user_with_language("de"), path="/frontend/settings"):
        assert "weder angezeigt noch heruntergeladen" in render_notification(restriction)
        assert "Unknown &lt;b&gt;error&lt;/b&gt;" in render_notification("Unknown <b>error</b>")
