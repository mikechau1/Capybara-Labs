"""Card M5-03: one request traced end to end. The UI sends each API call an X-Request-ID, and
shows it as a reference with any error, so a reported error can be found in the API's logs."""

import re

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from core import api_client
from core.api_client import REQUEST_ID_HEADER, ApiError

MODEL_DOWN = "The assistant couldn't answer right now. Please try again in a minute."


class Recorder:
    """Answers httpx requests in place of the API, the way the API does: it echoes the
    request ID in the header and in an error's body."""

    def __init__(self, status: int = 200, body: object = None) -> None:
        self.status, self.body = status, body
        self.sent: list[dict] = []

    def __call__(self, method, url, headers, **kwargs):
        self.sent.append(headers)
        request_id = headers[REQUEST_ID_HEADER]
        body = self.body if self.status < 400 else {**self.body, "request_id": request_id}
        return httpx.Response(
            self.status,
            json=body,
            headers={REQUEST_ID_HEADER: request_id},
            request=httpx.Request(method, url),
        )


@pytest.fixture
def no_login(monkeypatch):
    monkeypatch.setattr(api_client.auth, "auth_headers", lambda: {"X-Dev-User": "eng.member"})


def test_every_call_sends_a_new_request_id(monkeypatch, no_login):
    api = Recorder(body={"ok": True})
    monkeypatch.setattr(api_client.httpx, "request", api)
    api_client.get("/me")
    api_client.post("/chat", json={"question": "q"})
    ids = [h[REQUEST_ID_HEADER] for h in api.sent]
    assert all(re.fullmatch(r"[0-9a-f]{32}", i) for i in ids)  # what the API accepts as is
    assert ids[0] != ids[1]
    assert api.sent[0]["X-Dev-User"] == "eng.member"  # the login headers still go too


def test_an_error_carries_the_request_id_the_api_logged_it_under(monkeypatch, no_login):
    api = Recorder(503, {"detail": MODEL_DOWN, "code": "unavailable"})
    monkeypatch.setattr(api_client.httpx, "request", api)
    with pytest.raises(ApiError) as error:
        api_client.post("/chat", json={"question": "q"})
    assert error.value.request_id == api.sent[0][REQUEST_ID_HEADER]
    assert error.value.detail == MODEL_DOWN


def test_an_api_that_cant_be_reached_still_gives_a_reference(monkeypatch, no_login):
    def down(method, url, headers, **kwargs):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(api_client.httpx, "request", down)
    with pytest.raises(ApiError) as error:
        api_client.get("/me")
    assert error.value.status_code == 0 and re.fullmatch(r"[0-9a-f]{32}", error.value.request_id)


# On the page


def _chat_page() -> None:
    from views import chat

    chat.render()


def _ask_while(monkeypatch, failure: ApiError) -> AppTest:
    def api(method, path, **kwargs):
        if (method, path) == ("POST", "/chat"):
            raise failure
        if path == "/conversations":
            return []
        raise ApiError(501, "Not implemented yet.")

    monkeypatch.setattr(api_client, "_request", api)
    at = AppTest.from_function(_chat_page).run()
    at.chat_input[0].set_value("When does the export run?").run()
    assert not at.exception
    return at


def test_with_the_model_down_the_page_says_so_and_gives_a_reference(monkeypatch):
    at = _ask_while(monkeypatch, ApiError(503, MODEL_DOWN, "unavailable", request_id="abc123"))
    assert [e.value for e in at.error] == [MODEL_DOWN]
    assert "Reference: abc123" in [c.value for c in at.caption]


def test_too_many_questions_is_a_warning_not_an_error(monkeypatch):
    slow_down = "You're asking questions faster than the limit allows. Try again in 12 seconds."
    at = _ask_while(monkeypatch, ApiError(429, slow_down, "too_many_requests", request_id="r9"))
    assert [w.value for w in at.warning] == [slow_down] and not at.error
    assert "Reference: r9" in [c.value for c in at.caption]


def test_a_card_not_built_yet_gets_no_reference(monkeypatch):
    at = _ask_while(monkeypatch, ApiError(501, "Not implemented yet.", request_id="x1"))
    assert "Reference: x1" not in [c.value for c in at.caption]
