"""The only way the UI talks to the API. Card M1-07 owns this file.

Pages call `get`, `post` and `delete` with a path such as "/grants". Do not add per-feature
helpers here; keep feature code in your own page or component so teammates do not collide in
this file.
"""

import uuid
from typing import Any

import httpx

from core import auth, config

# Every call sends a new ID in this header (card M5-03). The API puts it on every log line it
# writes for the call and on any audit event, and answers with it, so an error a user reports
# by its reference can be found in the API's logs.
REQUEST_ID_HEADER = "X-Request-ID"


class ApiError(Exception):
    def __init__(
        self,
        status_code: int,
        detail: str,
        code: str = "",
        errors: object = None,
        request_id: str = "",
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code  # 0 means the API could not be reached
        self.detail = detail
        self.request_id = request_id  # the call's X-Request-ID: shown as a reference
        # The API's stable word for the error, such as "token_expired" (api/app/shared/errors.py).
        # Empty when the API couldn't be reached or didn't answer in its own error shape.
        self.code = code
        # A 422's reasons, field by field: [{"loc": ["body", "expires_at"], "msg": ..., ...}].
        # The API's `detail` for a 422 is always "The request is not valid."; these say why.
        # Only entries in that shape are kept; anything else gives an empty list.
        self.errors: list[dict] = [
            e
            for e in (errors if isinstance(errors, list) else [])
            if isinstance(e, dict)
            and isinstance(e.get("loc"), list)
            and isinstance(e.get("msg"), str)
        ]

    @property
    def not_built_yet(self) -> bool:
        return self.status_code == 501


def get(path: str, params: dict[str, Any] | None = None) -> Any:
    return _request("GET", path, params=params)


def post(path: str, json: dict[str, Any] | None = None) -> Any:
    return _request("POST", path, json=json)


def delete(path: str) -> Any:
    return _request("DELETE", path)


def _request(method: str, path: str, **kwargs: Any) -> Any:
    url = f"{config.API_BASE_URL}/api/v1{path}"
    request_id = uuid.uuid4().hex
    headers = {**auth.auth_headers(), REQUEST_ID_HEADER: request_id}
    try:
        response = httpx.request(
            method, url, headers=headers, timeout=config.API_TIMEOUT_SECONDS, **kwargs
        )
    except httpx.HTTPError as exc:
        raise ApiError(
            0, f"Cannot reach the API at {config.API_BASE_URL} ({exc}).", request_id=request_id
        ) from exc

    if response.is_error:
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise ApiError(response.status_code, response.text, request_id=request_id)
        raise ApiError(
            response.status_code,
            str(body.get("detail", response.text)),
            str(body.get("code", "")),
            body.get("errors"),
            request_id=request_id,
        )
    if response.status_code == 204 or not response.content:  # e.g. a DELETE: nothing to read
        return None
    return response.json()
