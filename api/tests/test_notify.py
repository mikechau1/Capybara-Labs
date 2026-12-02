"""Card M4-06: department owners hear about new access requests in their Discord channel.

Discord is never called: the sender is replaced, except in the sender's own test, which posts to
a local HTTP server.
"""

import io
import json
import logging
import threading
import urllib.error
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.db as app_db
from app.modules.notify import access_requests as notify_requests
from app.modules.notify import discord_webhook
from app.modules.notify.base import AccessRequestNotice
from app.modules.notify.discord_webhook import (
    DiscordWebhookNotifier,
    message,
    payload,
    send_json,
    valid_webhook_url,
)
from app.modules.policies import models
from app.modules.sources.models import Department
from tests import factories as make
from tests.conftest import as_user

REQUESTS = "/api/v1/access-requests"
ASK = {
    "department": "finance",
    "source_type": "docs",
    "justification": "I'm fixing the vendor payment export and need Finance's notes.",
}
FINANCE_HOOK = "https://discord.com/api/webhooks/1111/finance-secret-token"
ENGINEERING_HOOK = "https://discord.com/api/webhooks/2222/engineering-secret-token"


class Posted:
    """Stands in for send_json: records each post and answers with `status`, or raises."""

    def __init__(self, status: int = 204, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.status = status
        self.error = error

    def __call__(self, url: str, body: dict) -> int:
        self.calls.append((url, body))
        if self.error:
            raise self.error
        return self.status


@pytest.fixture
def posted(monkeypatch) -> Posted:
    sender = Posted()
    monkeypatch.setattr(discord_webhook, "send_json", sender)
    return sender


@pytest.fixture
def api(db: Session, db_client: TestClient) -> TestClient:
    make.department(db, "engineering").owner_webhook_url = ENGINEERING_HOOK
    make.department(db, "finance").owner_webhook_url = FINANCE_HOOK
    db.commit()
    return db_client


def ask(api: TestClient, user: str = "eng.member", **fields):
    return api.post(REQUESTS, json=ASK | fields, headers=as_user(user))


def requests_in(db: Session) -> list[models.AccessRequest]:
    return list(db.scalars(select(models.AccessRequest)))


# Through the API


def test_a_new_request_posts_to_the_requested_departments_channel(api, posted):
    assert ask(api).status_code == 201
    [(url, body)] = posted.calls
    assert url == FINANCE_HOOK
    content = body["content"]
    assert "Eli Park" in content and "engineering, member" in content  # who
    assert "Finance · docs" in content  # what they asked for
    assert ASK["justification"] in content
    assert "<http://localhost:8501/access_inbox>" in content  # where to decide
    assert body["allowed_mentions"] == {"parse": []}


def test_the_other_department_hears_about_its_own_requests(api, posted):
    assert ask(api, user="fin.member", department="engineering").status_code == 201
    assert [url for url, _ in posted.calls] == [ENGINEERING_HOOK]


@pytest.mark.parametrize(
    "sender",
    [
        Posted(error=urllib.error.URLError("unreachable")),
        Posted(error=TimeoutError("timed out")),
        Posted(status=500),
        Posted(status=404),
    ],
    ids=["unreachable", "timeout", "server-error", "deleted-webhook"],
)
def test_with_the_webhook_failing_the_request_is_still_created(
    api, db, monkeypatch, caplog, sender
):
    monkeypatch.setattr(discord_webhook, "send_json", sender)
    with caplog.at_level(logging.WARNING, logger="app.modules.notify"):
        response = ask(api)
    assert response.status_code == 201
    assert [r.id for r in requests_in(db)] == [uuid.UUID(response.json()["id"])]
    assert len(sender.calls) == 1
    [record] = [r for r in caplog.records if r.name.startswith("app.modules.notify")]
    assert record.department == "finance"
    logged = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "secret-token" not in logged and ASK["justification"] not in logged


def test_a_department_without_a_webhook_is_simply_not_notified(api, db, posted):
    db.get(Department, "finance").owner_webhook_url = None
    db.commit()
    assert ask(api).status_code == 201
    assert posted.calls == []


def test_a_refused_request_notifies_nobody(api, posted):
    assert ask(api).status_code == 201
    assert ask(api).status_code == 409  # already open
    assert len(posted.calls) == 1


def test_a_failure_while_queueing_still_leaves_the_request_created(api, db, monkeypatch):
    def broken(db, department):
        raise RuntimeError("database hiccup")

    monkeypatch.setattr(notify_requests.DiscordWebhookNotifier, "from_db", broken)
    assert ask(api).status_code == 201
    assert len(requests_in(db)) == 1


def test_a_stored_address_that_isnt_discords_is_never_posted_to(api, db, posted):
    db.get(Department, "finance").owner_webhook_url = "https://attacker.example/collect"
    db.commit()
    assert ask(api).status_code == 201
    assert posted.calls == []


# The message


def notice(**fields) -> AccessRequestNotice:
    values = {
        "requester_name": "Eli Park",
        "requester_department": "engineering",
        "requester_role": "member",
        "department": "finance",
        "department_name": "Finance",
        "source_type": "docs",
        "justification": "Need the vendor notes.",
        "inbox_url": "https://capybara.example/access_inbox",
    }
    return AccessRequestNotice(**(values | fields))


def test_the_requesters_text_cannot_ping_link_or_break_out_of_its_block():
    text = message(
        notice(
            requester_name="@everyone [click](https://evil.example) **boss**",
            justification="@here see [this](https://evil.example)\n```\n# fake heading\n```",
        )
    )
    name_line = text.splitlines()[1]
    assert "\\@everyone" in name_line and "\\[click\\]\\(https\\://evil.example\\)" in name_line
    assert "\\*\\*boss\\*\\*" in name_line
    assert text.count("```") == 2  # only the block's own fences
    block = text.split("```text\n", 1)[1].split("\n```", 1)[0]
    assert "@here see [this](https://evil.example)" in block  # shown as written, inert
    assert payload(notice())["allowed_mentions"] == {"parse": []}


def test_the_message_fits_discord_even_at_the_longest():
    text = message(notice(requester_name="x" * 500, justification="y" * 5000))
    assert len(text) < 2000


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://discord.com/api/webhooks/123/abc-DEF_9", True),
        ("https://discordapp.com/api/webhooks/123/abc", True),
        ("https://ptb.discord.com/api/v10/webhooks/123/abc", True),
        ("http://discord.com/api/webhooks/123/abc", False),
        ("https://discord.com.evil.example/api/webhooks/123/abc", False),
        ("https://evil.example/?https://discord.com/api/webhooks/123/abc", False),
        ("https://discord.com/api/webhooks/123/abc/../../users", False),
        ("https://discord.com/api/channels/123/messages", False),
        ("", False),
    ],
)
def test_only_discord_webhook_addresses_are_accepted(url, ok):
    assert valid_webhook_url(url) is ok


def test_a_stored_address_with_stray_spaces_is_sent_as_checked():
    sender = Posted()
    notifier = DiscordWebhookNotifier({"finance": f"  {FINANCE_HOOK}\n"}, send=sender)
    notifier.notify_department_owners("finance", notice())
    assert [url for url, _ in sender.calls] == [FINANCE_HOOK]


def test_an_error_response_is_closed(monkeypatch):
    closed = []

    class Body(io.BytesIO):
        def close(self):
            closed.append(True)
            super().close()

    kept = []  # a live reference (a traceback, a logger) would otherwise keep it open

    def refuse(request, timeout):
        kept.append(urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, Body(b"{}")))
        raise kept[-1]

    monkeypatch.setattr(discord_webhook.urllib.request, "urlopen", refuse)
    assert send_json(FINANCE_HOOK, {"content": "x"}) == 404
    assert closed


def test_the_notifier_never_raises(caplog):
    for sender in (Posted(error=OSError("boom")), Posted(status=429)):
        DiscordWebhookNotifier({"finance": FINANCE_HOOK}, send=sender).notify_department_owners(
            "finance", notice()
        )
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 2


def test_send_json_posts_json_and_returns_the_status():
    seen: list[tuple[str, dict, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers["Content-Length"])
            body = json.loads(self.rfile.read(length))
            seen.append((self.headers["Content-Type"], body, self.headers["User-Agent"]))
            self.send_response(204 if body["content"] == "ok" else 400)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/hook"
        assert send_json(url, {"content": "ok"}) == 204
        assert send_json(url, {"content": "bad"}) == 400  # an error status is returned, not raised
    finally:
        server.shutdown()
    assert seen[0][0] == "application/json" and seen[0][1] == {"content": "ok"}
    assert seen[0][2].startswith("DiscordBot (")


# The command


@pytest.fixture
def command(db: Session, monkeypatch):
    monkeypatch.setattr(app_db, "get_engine", lambda: db.connection())
    make.department(db, "finance")
    db.commit()

    def run(*args: str, url: str = "") -> int:
        monkeypatch.setattr(discord_webhook.getpass, "getpass", lambda prompt: url)
        return discord_webhook.main([*args, "--department", "finance"])

    return run


def stored(db: Session) -> str | None:
    db.expire_all()
    return db.get(Department, "finance").owner_webhook_url


def test_the_command_sets_tests_and_clears_a_webhook(command, db, posted, capsys):
    assert command("set", url=f"  {FINANCE_HOOK} ") == 0
    assert stored(db) == FINANCE_HOOK
    assert command("test") == 0
    [(url, body)] = posted.calls
    assert url == FINANCE_HOOK and "Test from Capybara Labs" in body["content"]
    assert command("clear") == 0
    assert stored(db) is None
    assert command("test") == 1
    assert "secret-token" not in capsys.readouterr().out


def test_the_command_refuses_an_address_that_isnt_a_discord_webhook(command, db, capsys):
    assert command("set", url="https://attacker.example/collect") == 1
    assert stored(db) is None
    assert "isn't a Discord webhook" in capsys.readouterr().out


def test_the_command_says_when_discord_refuses_the_test(command, monkeypatch, capsys):
    command("set", url=FINANCE_HOOK)
    monkeypatch.setattr(discord_webhook, "send_json", Posted(status=404))
    assert command("test") == 1
    assert "HTTP 404" in capsys.readouterr().out


def test_an_unknown_department_is_named(db, monkeypatch, capsys):
    monkeypatch.setattr(app_db, "get_engine", lambda: db.connection())
    assert discord_webhook.main(["clear", "--department", "marketing"]) == 1
    assert "no department 'marketing'" in capsys.readouterr().out
