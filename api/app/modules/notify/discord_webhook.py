"""Discord channel webhook notifier. Card M4-06 owns this file.

Each department stores the webhook of its approvals channel (`departments.owner_webhook_url`).
A new access request posts there: who asked, for what, their justification, and a link to the
app's Access requests inbox. Nothing can be approved from Discord.

The message is built so the requester's text can't do anything but be read: the justification
sits in a code block (no links, formatting or mentions render there), the name is escaped, and
`allowed_mentions` is empty, so even an "@everyone" in it pings nobody.

Best effort: an unreachable webhook, an error status or a timeout (5 s) is logged and dropped,
never raised. Logs name the department and the error type, never the webhook address (it works
like a password) or the request's text.

Set, clear or try a department's webhook (from api/, or `docker compose run --rm api ...`):

    python -m app.modules.notify.discord_webhook set --department finance   # asks for the URL
    python -m app.modules.notify.discord_webhook test --department finance  # posts a test
    python -m app.modules.notify.discord_webhook clear --department finance

In Discord: Edit Channel → Integrations → Webhooks → New Webhook → Copy Webhook URL.
"""

import argparse
import getpass
import json
import logging
import re
import urllib.error
import urllib.request
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.notify.base import AccessRequestNotice
from app.modules.sources.models import Department

log = logging.getLogger(__name__)

# Only Discord's own webhook addresses are accepted, so a mistyped or hostile value can't make
# the API post request details anywhere else.
WEBHOOK_URL = re.compile(
    r"^https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api/(?:v\d+/)?webhooks/\d+/[\w-]+$"
)
TIMEOUT_SECONDS = 5.0
USER_AGENT = "DiscordBot (https://example.com/capybara-labs, 1.0)"
SENDER_NAME = "Capybara Labs"
_MARKDOWN = re.compile(r"([\\*_~`|>#\[\]()<@:\-])")

Sender = Callable[[str, dict], int]  # (url, payload) -> HTTP status; raises if unreachable


def valid_webhook_url(url: str) -> bool:
    return bool(WEBHOOK_URL.fullmatch(url.strip()))


def send_json(url: str, payload: dict) -> int:
    """POST `payload` as JSON; the HTTP status. Raises on a network failure or timeout."""
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status
    except urllib.error.HTTPError as exc:  # an answer, just not a success
        exc.close()  # it holds the response and its connection
        return exc.code


class DiscordWebhookNotifier:
    def __init__(self, webhook_urls: dict[str, str], send: Sender | None = None) -> None:
        self.webhook_urls = webhook_urls  # department -> webhook address
        self._send = send or send_json

    @classmethod
    def from_db(cls, db: Session, department: str) -> "DiscordWebhookNotifier":
        """The notifier for one department, its webhook read now (the session may be gone by
        the time the message is sent)."""
        url = db.scalar(select(Department.owner_webhook_url).where(Department.id == department))
        return cls({department: url} if url else {})

    def notify_department_owners(self, department: str, notice: AccessRequestNotice) -> None:
        # Checked and sent in the same form: a stray space or newline would pass the check
        # (which strips) and then fail every send.
        url = (self.webhook_urls.get(department) or "").strip()
        if not url:
            log.info("no owner webhook for this department", extra={"department": department})
            return
        if not valid_webhook_url(url):
            log.warning("owner webhook is not a Discord webhook", extra={"department": department})
            return
        try:
            status = self._send(url, payload(notice))
        except Exception as exc:  # best effort: nothing here may reach the request
            log.warning(
                "owner notification failed",
                extra={"department": department, "error_type": type(exc).__name__},
            )
            return
        if not 200 <= status < 300:
            log.warning(
                "owner notification refused", extra={"department": department, "status": status}
            )


def payload(notice: AccessRequestNotice) -> dict:
    return {
        "username": SENDER_NAME,
        "content": message(notice),
        "allowed_mentions": {"parse": []},
    }


def message(notice: AccessRequestNotice) -> str:
    """Under Discord's 2000 characters: the justification is at most 1000 (card M4-04)."""
    who = (
        f"{_plain(notice.requester_name, 100)} "
        f"({_plain(notice.requester_department, 50)}, {_plain(notice.requester_role, 20)})"
    )
    what = f"{_plain(notice.department_name, 100)} · {_plain(notice.source_type, 20)}"
    return "\n".join(
        [
            f"**New access request** for {what}",
            f"From {who}. Justification:",
            "```text",
            _in_code_block(notice.justification[:1000]),
            "```",
            f"Approve or deny it in the app: <{notice.inbox_url}>",
        ]
    )


def _plain(text: str, limit: int) -> str:
    """One line of untrusted text, shown as written: no markdown, links or mentions."""
    return _MARKDOWN.sub(r"\\\1", " ".join(text.split())[:limit])


def _in_code_block(text: str) -> str:
    # Backticks are the only way out of a code block; a lookalike keeps the text readable.
    return text.replace("`", "ˋ").strip() or "(none)"


# Command line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Department owner webhooks (card M4-06).")
    parser.add_argument("command", choices=["set", "clear", "test"])
    parser.add_argument("--department", required=True, help="department id, e.g. finance")
    args = parser.parse_args(argv)

    from app.db import get_engine

    with Session(get_engine()) as db:
        department = db.get(Department, args.department)
        if department is None:
            print(f"There is no department {args.department!r}.")
            return 1
        if args.command == "set":
            url = getpass.getpass("Webhook URL (not shown, not printed): ").strip()
            if not valid_webhook_url(url):
                print("That isn't a Discord webhook URL (https://discord.com/api/webhooks/...).")
                return 1
            department.owner_webhook_url = url
            db.commit()
            print(f"{department.id}: webhook saved. Try it with: test --department {department.id}")
            return 0
        if args.command == "clear":
            department.owner_webhook_url = None
            db.commit()
            print(f"{department.id}: webhook removed; its owners won't be notified.")
            return 0
        url = (department.owner_webhook_url or "").strip()
        if not url:
            print(f"{department.id} has no webhook. Set one with: set --department {department.id}")
            return 1
        try:
            status = send_json(url, {"username": SENDER_NAME, "content": _TEST})
        except Exception as exc:
            print(f"{department.id}: Discord can't be reached ({type(exc).__name__}).")
            return 1
        if not 200 <= status < 300:
            print(f"{department.id}: Discord refused the test message (HTTP {status}).")
            return 1
        print(f"{department.id}: test message posted.")
        return 0


_TEST = "Test from Capybara Labs: new access requests for this department will appear here."


if __name__ == "__main__":
    raise SystemExit(main())
