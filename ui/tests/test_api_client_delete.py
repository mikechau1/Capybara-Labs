"""`api_client.delete`: an empty 204 reply is None, an error is an ApiError."""

import httpx
import pytest

from core import api_client


def _reply(response: httpx.Response):
    def request(method, url, **kwargs):
        assert method == "DELETE"
        assert url.endswith("/api/v1/conversations/c1")
        return response

    return request


def test_an_empty_reply_is_none(monkeypatch):
    request = httpx.Request("DELETE", "http://api/api/v1/conversations/c1")
    monkeypatch.setattr(httpx, "request", _reply(httpx.Response(204, request=request)))
    assert api_client.delete("/conversations/c1") is None


def test_an_error_is_raised(monkeypatch):
    request = httpx.Request("DELETE", "http://api/api/v1/conversations/c1")
    response = httpx.Response(
        404, json={"detail": "No conversation with that ID."}, request=request
    )
    monkeypatch.setattr(httpx, "request", _reply(response))
    with pytest.raises(api_client.ApiError) as err:
        api_client.delete("/conversations/c1")
    assert err.value.status_code == 404
