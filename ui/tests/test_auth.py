"""Login and the identity sent to the API (card M1-07). No Keycloak needed.

AppTest's `user` stands in for the login cookie: `is_logged_in` and `tokens` are what
st.user would hold after a real Keycloak login.
"""

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import streamlit
from streamlit.testing.v1 import AppTest

from core import auth

APP = str(Path(__file__).parent.parent / "app.py")

ME = {
    "user_id": "012be0f9-48d7-5b8c-b52a-478d491904b4",
    "username": "eng.manager",
    "display_name": "Maya Chen",
    "department": "engineering",
    "role": "manager",
    "is_admin": False,
}
ADMIN = {
    **ME,
    "username": "app.admin",
    "display_name": "Ana Ruiz",
    "department": "finance",
    "role": "owner",
    "is_admin": True,
}
SIGNED_IN = {"is_logged_in": True, "name": "Maya Chen", "tokens": {"access": "the-token"}}


class FakeApi:
    """Answers httpx requests in place of the API and records the headers it was sent."""

    def __init__(self, me_status: int = 200, me_code: str = "", me: dict = ME) -> None:
        self.me_status = me_status
        self.me_code = me_code
        self.me = me
        self.headers: list[dict] = []

    def __call__(self, method: str, url: str, headers: dict, **kwargs) -> httpx.Response:
        self.headers.append(headers)
        request = httpx.Request(method, url)
        if url.endswith("/me"):
            body = self.me
            if self.me_status != 200:
                body = {"detail": f"Refused ({self.me_status}).", "code": self.me_code}
            return httpx.Response(self.me_status, json=body, request=request)
        return httpx.Response(501, json={"detail": "Not implemented yet."}, request=request)


@pytest.fixture
def oidc(monkeypatch):
    monkeypatch.setattr("core.config.AUTH_MODE", "oidc")


@pytest.fixture
def calls(monkeypatch) -> list[str]:
    """Stands in for st.login and st.logout, which need a real Keycloak, and records calls."""
    made: list[str] = []
    monkeypatch.setattr(streamlit, "login", lambda *args: made.append("login"))
    monkeypatch.setattr(streamlit, "logout", lambda: made.append("logout"))
    return made


def run_app(user: dict, api: FakeApi, monkeypatch, secrets: dict | None = None) -> AppTest:
    monkeypatch.setattr(httpx, "request", api)
    at = AppTest.from_file(APP)
    at.user = user
    for key, value in (secrets or {}).items():
        at.secrets[key] = value
    return at.run()


def test_signed_out_user_sees_only_the_login_button(oidc, calls, monkeypatch):
    api = FakeApi()
    at = run_app({"is_logged_in": False}, api, monkeypatch)
    assert not at.exception
    assert [b.label for b in at.button] == ["Log in with your company account"]
    assert api.headers == []  # nothing reaches the API before login
    at.button[0].click().run()
    assert calls == ["login"]


def test_placeholder_cookie_secret_turns_login_off(oidc, monkeypatch):
    api = FakeApi()
    secrets = {"auth": {"cookie_secret": auth.PLACEHOLDER_COOKIE_SECRET}}
    at = run_app({"is_logged_in": False}, api, monkeypatch, secrets)
    assert not at.exception
    assert "cookie_secret" in at.error[0].value
    assert not at.button
    assert api.headers == []


def test_a_real_cookie_secret_shows_the_login_button(oidc, monkeypatch):
    secrets = {"auth": {"cookie_secret": "aVb3-some-random-value-from-token_urlsafe"}}
    at = run_app({"is_logged_in": False}, FakeApi(), monkeypatch, secrets)
    assert not at.exception
    assert not at.error
    assert [b.label for b in at.button] == ["Log in with your company account"]


def test_signed_in_user_calls_the_api_with_their_token(oidc, monkeypatch):
    api = FakeApi()
    at = run_app(SIGNED_IN, api, monkeypatch)
    assert not at.exception
    assert api.headers[0]["Authorization"] == "Bearer the-token"
    # Nothing else, apart from the call's request ID (card M5-03).
    assert set(api.headers[0]) == {"Authorization", "X-Request-ID"}


def test_header_shows_name_department_and_role(oidc, monkeypatch):
    at = run_app(SIGNED_IN, FakeApi(), monkeypatch)
    assert not at.exception
    assert at.sidebar.markdown[0].value == "**Maya Chen**"
    assert at.sidebar.caption[0].value == "Engineering · manager"


def test_header_marks_app_admins(oidc, monkeypatch):
    at = run_app(SIGNED_IN, FakeApi(me=ADMIN), monkeypatch)
    assert not at.exception
    assert at.sidebar.markdown[0].value == "**Ana Ruiz**"
    assert at.sidebar.caption[0].value == "Finance · owner · app admin"


def test_log_out_in_the_header_logs_out(oidc, calls, monkeypatch):
    at = run_app(SIGNED_IN, FakeApi(), monkeypatch)
    [log_out] = [b for b in at.sidebar.button if b.label == "Log out"]
    log_out.click().run()
    assert calls == ["logout"]


def test_expired_token_asks_to_log_in_again(oidc, calls, monkeypatch):
    at = run_app(SIGNED_IN, FakeApi(me_status=401, me_code="token_expired"), monkeypatch)
    assert not at.exception
    assert [b.label for b in at.button] == ["Log in again"]
    assert not at.error
    at.button[0].click().run()
    assert calls == ["login"]


@pytest.mark.parametrize("code", ["unauthorized", ""])
def test_other_401s_show_the_api_reason_not_a_login_loop(oidc, calls, monkeypatch, code):
    # Such as a token from the wrong OIDC_ISSUER: a fresh login would be refused the same way.
    at = run_app(SIGNED_IN, FakeApi(me_status=401, me_code=code), monkeypatch)
    assert not at.exception
    assert at.error[0].value.startswith("Refused (401).")
    assert [b.label for b in at.button] == ["Log out"]
    at.button[0].click().run()
    assert calls == ["logout"]


def test_account_without_department_shows_the_api_reason(oidc, monkeypatch):
    at = run_app(SIGNED_IN, FakeApi(me_status=403), monkeypatch)
    assert not at.exception
    assert at.error[0].value == "Refused (403)."
    assert "Log in again" not in [b.label for b in at.button]


def test_keycloak_down_shows_the_error_not_a_login_button(oidc, monkeypatch):
    at = run_app(SIGNED_IN, FakeApi(me_status=503), monkeypatch)
    assert not at.exception
    assert at.error
    assert "Log in again" not in [b.label for b in at.button]


def test_dev_mode_401_is_not_treated_as_an_expired_session(monkeypatch):
    monkeypatch.setattr("core.config.AUTH_MODE", "dev")
    at = run_app({}, FakeApi(me_status=401), monkeypatch)
    assert not at.exception
    assert "Log in again" not in [b.label for b in at.button]


def test_oidc_without_a_token_sends_no_header(oidc, monkeypatch):
    monkeypatch.setattr(auth, "st", SimpleNamespace(user=SimpleNamespace(tokens={})))
    assert auth.auth_headers() == {}
