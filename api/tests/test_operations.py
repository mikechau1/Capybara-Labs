"""Card M5-03: operational hardening. A request traced end to end by its ID, a clear error when
the model is down, the per-user chat limit, and the readiness check."""

import logging

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select

from app.config import Settings
from app.modules.audit.models import AuditEvent
from app.modules.chat import rate_limit
from app.modules.chat.rate_limit import RateLimiter
from app.modules.chat.router import get_chat_llm, get_rate_limiter
from app.modules.llm import RetryingLLM
from app.modules.llm.base import LLMUnavailable
from app.modules.llm.stub import StubLLM
from app.shared import readiness
from tests.conftest import as_user
from tests.test_chat_pipeline import build_company

CHAT = "/api/v1/chat"
QUESTION = {"question": "What do the engineering docs say about the export job?"}


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def company(db):
    return build_company(db)


@pytest.fixture
def api(db_client: TestClient) -> TestClient:
    db_client.app.dependency_overrides[get_chat_llm] = lambda: RetryingLLM(
        StubLLM(), pause_seconds=0
    )
    return db_client


# One request, end to end (card M5-03 "Done when")


class _ModelDown(StubLLM):
    def answer(self, *args, **kwargs):
        raise LLMUnavailable("connection refused")


def test_with_the_model_down_the_user_is_told_and_the_request_is_traceable(company, api, caplog):
    api.app.dependency_overrides[get_chat_llm] = lambda: RetryingLLM(_ModelDown(), pause_seconds=0)
    headers = as_user("eng.member") | {"X-Request-ID": "trace-me-0001"}
    with caplog.at_level(logging.INFO):
        response = api.post(CHAT, json=QUESTION, headers=headers)

    # The user: a sentence, not a stack trace or the provider's words.
    assert response.status_code == 503
    body = response.json()
    assert (
        body["detail"] == "The assistant couldn't answer right now. Please try again in a minute."
    )
    assert "connection refused" not in response.text
    # The same ID in the reply, on the log lines, and on the audit event.
    assert response.headers["X-Request-ID"] == body["request_id"] == "trace-me-0001"
    failed = [r for r in caplog.records if r.getMessage() == "chat answer failed"]
    assert [r.request_id for r in failed] == ["trace-me-0001"]
    request_line = [r for r in caplog.records if r.getMessage() == "POST /api/v1/chat 503"]
    assert [r.request_id for r in request_line] == ["trace-me-0001"]
    event = company.scalars(select(AuditEvent).where(AuditEvent.type == "chat")).one()
    assert event.request_id == "trace-me-0001" and event.detail["status"] == "failed"


# The chat limit


def test_a_user_may_ask_the_limit_in_a_minute_then_is_told_when_to_ask_again():
    clock = FakeClock()
    limiter = RateLimiter(3, clock=clock)
    asked = []
    for _ in range(3):  # at 0 s, 10 s and 20 s
        asked.append(limiter.wait_for("u1"))
        clock.now += 10
    assert asked == [None, None, None]
    assert limiter.wait_for("u1") == pytest.approx(30)  # at 30 s: the first leaves at 60 s
    clock.now += 30
    assert limiter.wait_for("u1") is None  # at 60 s it has: one free place
    assert limiter.wait_for("u1") == pytest.approx(10)  # the next leaves at 70 s


def test_each_user_has_their_own_limit_and_zero_turns_it_off():
    clock = FakeClock()
    limiter = RateLimiter(1, clock=clock)
    assert limiter.wait_for("u1") is None
    assert limiter.wait_for("u2") is None
    assert limiter.wait_for("u1") is not None
    off = RateLimiter(0, clock=clock)
    assert all(off.wait_for("u1") is None for _ in range(100))


def test_users_who_stopped_asking_are_forgotten():
    clock = FakeClock()
    limiter = RateLimiter(5, clock=clock)
    for user in ("u1", "u2", "u3"):
        limiter.wait_for(user)
    clock.now += rate_limit.WINDOW_SECONDS
    limiter.wait_for("u4")
    assert set(limiter._asked) == {"u4"}


def test_the_endpoint_refuses_a_question_over_the_limit_before_any_model_call(company, api):
    stub = StubLLM()
    api.app.dependency_overrides[get_chat_llm] = lambda: RetryingLLM(stub, pause_seconds=0)
    limiter = RateLimiter(2)  # one per process, like the real one
    api.app.dependency_overrides[get_rate_limiter] = lambda: limiter
    member = as_user("eng.member")
    assert [api.post(CHAT, json=QUESTION, headers=member).status_code for _ in range(2)] == [
        200,
        200,
    ]
    refused = api.post(CHAT, json=QUESTION, headers=member)

    assert refused.status_code == 429
    assert refused.json()["code"] == "too_many_requests"
    seconds = int(refused.headers["Retry-After"])
    assert 1 <= seconds <= 60
    assert refused.json()["detail"].endswith(f"Try again in {seconds} seconds.")
    assert len([c for c in stub.calls if c.operation == "plan"]) == 2  # never planned
    assert len(company.scalars(select(AuditEvent).where(AuditEvent.type == "chat")).all()) == 2
    # Someone else isn't held up by it.
    assert api.post(CHAT, json=QUESTION, headers=as_user("fin.member")).status_code == 200


def test_the_limit_is_ten_a_minute_unless_set(monkeypatch):
    monkeypatch.delenv("CHAT_RATE_LIMIT_PER_MINUTE", raising=False)
    assert Settings(environment="test").chat_rate_limit_per_minute == 10
    with pytest.raises(ValueError):
        Settings(environment="test", chat_rate_limit_per_minute=-1)


# Readiness


def _settings(**fields) -> Settings:
    return Settings(environment="test", **fields)


@pytest.mark.parametrize(
    ("auth_mode", "database", "keycloak", "status", "checks"),
    [
        ("dev", True, False, 200, {"database": "ok", "keycloak": "not used"}),
        ("dev", False, True, 503, {"database": "failed", "keycloak": "not used"}),
        ("oidc", True, True, 200, {"database": "ok", "keycloak": "ok"}),
        ("oidc", True, False, 503, {"database": "ok", "keycloak": "failed"}),
    ],
)
def test_ready_means_every_check_passed(auth_mode, database, keycloak, status, checks):
    code, body = readiness.readiness(
        _settings(auth_mode=auth_mode), lambda: database, lambda s: keycloak
    )
    assert (code, body["checks"]) == (status, checks)
    assert body["status"] == ("ready" if status == 200 else "not_ready")


def test_the_database_check_runs_a_query_through_the_apis_pool(db_engine, monkeypatch):
    # A query, not only a connection: a database can accept logins and still not answer.
    import app.db

    ran: list[str] = []

    def record(conn, cursor, statement, *args):
        ran.append(statement)

    monkeypatch.setattr(app.db, "get_engine", lambda: db_engine)
    event.listen(db_engine, "before_cursor_execute", record)
    try:
        assert readiness.check_database() is True
    finally:
        event.remove(db_engine, "before_cursor_execute", record)
    assert "SELECT 1" in ran


def test_a_database_that_cant_be_reached_is_not_ready_and_says_nothing_more(monkeypatch, caplog):
    import app.db

    nowhere = create_engine(
        "postgresql+psycopg://user:SECRET@127.0.0.1:9/none", connect_args={"connect_timeout": 1}
    )
    monkeypatch.setattr(app.db, "get_engine", lambda: nowhere)
    with caplog.at_level(logging.WARNING):
        assert readiness.check_database() is False
    [record] = [r for r in caplog.records if r.getMessage() == "readiness: database failed"]
    assert record.error == "OperationalError"
    assert "SECRET" not in caplog.text


def test_the_keycloak_check_fetches_the_signing_keys(monkeypatch):
    asked = []

    def fake_get(url, timeout):
        asked.append((url, timeout))
        status = 200 if url.endswith("/certs") else 404
        return httpx.Response(status, json={}, request=httpx.Request("GET", url))

    monkeypatch.setattr(readiness.httpx, "get", fake_get)
    good = _settings(auth_mode="oidc", oidc_jwks_url="http://idp:8080/realms/r/certs")
    assert readiness.check_keycloak(good) is True
    assert asked == [("http://idp:8080/realms/r/certs", readiness.CHECK_TIMEOUT_SECONDS)]
    assert readiness.check_keycloak(_settings(oidc_jwks_url="http://idp/nothing")) is False


def test_the_ready_endpoint_answers_503_with_the_failed_check(client, monkeypatch):
    monkeypatch.setattr(readiness, "check_database", lambda: False)
    response = client.get("/ready")
    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {"database": "failed", "keycloak": "not used"},
    }
    monkeypatch.setattr(readiness, "check_database", lambda: True)
    assert client.get("/ready").json()["status"] == "ready"
