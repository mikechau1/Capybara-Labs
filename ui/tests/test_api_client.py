"""`core/api_client.py`: what an ApiError carries from the API's error shape.

The shape is api/app/shared/errors.py's: detail, code, and for a 422 the field-level errors.
"""

import httpx
import pytest

from core import api_client
from core.api_client import ApiError

REASONS = [
    {"loc": ["body", "grantee_department"], "msg": "String should match pattern", "type": "x"},
    {"loc": ["body", "expires_at"], "msg": "Value error, too far away", "type": "value_error"},
]


def _reply(monkeypatch, status: int, body) -> None:
    def fake(method, url, **kwargs):
        if isinstance(body, str):
            return httpx.Response(status, text=body, request=httpx.Request(method, url))
        return httpx.Response(status, json=body, request=httpx.Request(method, url))

    monkeypatch.setattr(api_client.httpx, "request", fake)
    monkeypatch.setattr(api_client.auth, "auth_headers", lambda: {})


def test_a_validation_error_keeps_the_apis_reasons(monkeypatch):
    body = {"detail": "The request is not valid.", "code": "validation_error", "errors": REASONS}
    _reply(monkeypatch, 422, body)
    with pytest.raises(ApiError) as error:
        api_client.post("/grants", json={})
    assert error.value.detail == "The request is not valid."
    assert error.value.errors == REASONS


@pytest.mark.parametrize(
    "body",
    [
        {"detail": "Nope.", "code": "forbidden"},  # no errors at all
        {"detail": "Nope.", "errors": "not a list"},
        {"detail": "Nope.", "errors": ["not a dict", {"loc": "x", "msg": 1}]},
        "<html>a proxy's page</html>",
    ],
)
def test_reasons_are_only_kept_when_they_have_the_apis_shape(monkeypatch, body):
    _reply(monkeypatch, 403, body)
    with pytest.raises(ApiError) as error:
        api_client.get("/grants")
    assert error.value.errors == []
