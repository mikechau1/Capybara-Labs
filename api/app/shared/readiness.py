"""Readiness: can this API answer requests right now? Card M5-03 owns this file.

`GET /health` says the process is up. `GET /ready` says it can do its job:

- database: a `SELECT 1` through the API's own connection pool;
- keycloak: with AUTH_MODE=oidc, the signing keys the API checks tokens with
  (OIDC_JWKS_URL) can be fetched. In dev mode it isn't used.

200 `{"status": "ready", "checks": {...}}` when every check passes, otherwise 503 with
`"not_ready"` and which check failed. A check's result is "ok", "failed" or "not used", never
an error message (those can hold URLs and logins); the reason is logged, by its type, with the
request's ID. Keycloak gets CHECK_TIMEOUT_SECONDS; the query gets the same, and connecting
is bounded by the pool's own connect timeout (db.py, 10 s). The model isn't checked: it costs a
call, and a question fails cleanly without it (503 from /chat).
"""

import logging
from collections.abc import Callable

import httpx
from sqlalchemy import text

from app.config import Settings

log = logging.getLogger(__name__)

CHECK_TIMEOUT_SECONDS = 2.0


def check_database() -> bool:
    from app.db import get_engine  # imported here: get_engine reads the settings on first use

    try:
        with get_engine().connect() as connection:
            milliseconds = int(CHECK_TIMEOUT_SECONDS * 1000)
            connection.execute(text(f"SET LOCAL statement_timeout = {milliseconds}"))
            connection.execute(text("SELECT 1"))
        return True
    except Exception as exc:  # noqa: BLE001 - any failure means "not ready"
        log.warning("readiness: database failed", extra={"error": type(exc).__name__})
        return False


def check_keycloak(settings: Settings) -> bool:
    try:
        httpx.get(settings.oidc_jwks_url, timeout=CHECK_TIMEOUT_SECONDS).raise_for_status()
        return True
    except Exception as exc:  # noqa: BLE001 - any failure means "not ready"
        log.warning("readiness: keycloak failed", extra={"error": type(exc).__name__})
        return False


def readiness(
    settings: Settings,
    database: Callable[[], bool] | None = None,
    keycloak: Callable[[Settings], bool] | None = None,
) -> tuple[int, dict]:
    """(status code, body) for GET /ready. The checks can be replaced (tests)."""
    checks = {"database": "ok" if (database or check_database)() else "failed"}
    if settings.auth_mode == "oidc":
        checks["keycloak"] = "ok" if (keycloak or check_keycloak)(settings) else "failed"
    else:
        checks["keycloak"] = "not used"
    ready = "failed" not in checks.values()
    return (200 if ready else 503), {"status": "ready" if ready else "not_ready", "checks": checks}
