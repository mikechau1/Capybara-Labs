"""Post a snapshot's conversations into an empty Discord server, to set up the live demo.
Card M4-09 owns this file.

    python -m app.modules.sources.connectors.discord populate --guild <server id>

It recreates seed/discord/demo-server.json (or --snapshot) in the server:
- Categories and channels are found by name, and created if missing. Announcement and forum
  channels need the server's Community setting on.
- Messages are posted in their original order through a temporary webhook per channel, under
  each author's name, so search shows "Omar Haddad: ..." rather than one bot's name. Mentions
  become plain "@Name" text and nobody is pinged; attachments become small placeholder files
  with the original names; replies become plain messages.
- Threads, forum posts and private threads are made as in the snapshot, and archived threads
  are archived at the end. The webhooks are deleted at the end; their messages stay.
- Discord stamps each message with the time it is posted, so the dates are today's.

It posts only into empty channels, so the demo is never posted twice.

Posting needs a bot that may write, which the connector's read-only bot must never be: a
separate application (e.g. "Capybara Seeder"), invited with POPULATE_PERMISSIONS for this one
run and removed afterwards. Its token is asked for, or read from DISCORD_POPULATE_TOKEN, and
never saved. See docs/discord-setup.md.
"""

import getpass
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

import httpx

from app.config import get_settings
from app.modules.sources.connectors.discord import (
    _CHANNEL,
    _EMOJI,
    _ROLE,
    _USER,
    CONTENT_TYPES,
    _display_name,
    _http,
    _parse_time,
    _retry_after,
)
from app.modules.sources.connectors.discord_snapshot import (
    ANNOUNCEMENT,
    CATEGORY,
    FORUM,
    PRIVATE_THREAD,
    TEXT,
    THREAD_TYPES,
    Snapshot,
    SnapshotError,
    load_snapshot,
    snowflake_time,
)

# Discord permission bits: https://discord.com/developers/docs/topics/permissions
MANAGE_CHANNELS = 1 << 4
VIEW_CHANNEL = 1 << 10
SEND_MESSAGES = 1 << 11
READ_MESSAGE_HISTORY = 1 << 16
MANAGE_WEBHOOKS = 1 << 29
MANAGE_THREADS = 1 << 34
CREATE_PUBLIC_THREADS = 1 << 35
CREATE_PRIVATE_THREADS = 1 << 36
SEND_MESSAGES_IN_THREADS = 1 << 38
# What the seeder bot is invited with. Never Administrator, and never the connector's bot.
POPULATE_PERMISSIONS = (
    MANAGE_CHANNELS
    | VIEW_CHANNEL
    | SEND_MESSAGES
    | READ_MESSAGE_HISTORY
    | MANAGE_WEBHOOKS
    | MANAGE_THREADS
    | CREATE_PUBLIC_THREADS
    | CREATE_PRIVATE_THREADS
    | SEND_MESSAGES_IN_THREADS
)

ROOMS = (TEXT, ANNOUNCEMENT, FORUM)
KINDS = {
    TEXT: "text channel",
    2: "voice channel",
    CATEGORY: "category",
    ANNOUNCEMENT: "announcement channel",
    13: "stage channel",
    FORUM: "forum channel",
    16: "media channel",
}
WEBHOOK_NAME = "Capybara demo seed"
PLACEHOLDER = b"Placeholder file posted with the Capybara Labs demo conversations.\n"
_MAX_WAIT = 60.0  # seconds; a longer rate-limit wait stops the run instead of hanging it


class PopulateError(RuntimeError):
    """The server can't be filled for a reason the person running it can fix."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class PopulateReport:
    created: list[str] = field(default_factory=list)  # e.g. "#eng-incidents", "category Finance"
    messages: int = 0
    threads: int = 0  # threads, forum posts and private threads
    by_hand: list[str] = field(default_factory=list)  # what Discord refused, to post yourself


def populate(
    snapshot: Snapshot,
    guild_id: str,
    client: Callable[[], httpx.Client],
    *,
    sleep: Callable[[float], None] = time.sleep,
    say: Callable[[str], None] = print,
) -> PopulateReport:
    """Recreate `snapshot` in server `guild_id` (see the module docstring)."""
    if not guild_id.isdigit():
        raise PopulateError(f"{guild_id!r} is not a server ID (a long number)")
    with client() as http:
        return _Populator(snapshot, guild_id, _Api(http, sleep), say).run()


class _Populator:
    def __init__(self, snapshot: Snapshot, guild_id: str, api: "_Api", say: Callable) -> None:
        self.snap = snapshot
        self.guild_id = guild_id
        self.api = api
        self.say = say
        self.ids: dict[str, str] = {}  # snapshot channel or thread ID -> the server's
        self.hooks: dict[str, tuple[str, str]] = {}  # server channel ID -> webhook (id, token)
        self.report = PopulateReport()

    def run(self) -> PopulateReport:
        channels = self.snap.channels.values()
        categories = sorted(
            (c for c in channels if c.get("type") == CATEGORY), key=lambda c: c.get("position", 0)
        )
        rooms = sorted(
            (c for c in channels if c.get("type") in ROOMS), key=lambda c: c.get("position", 0)
        )
        threads = sorted(
            (
                c
                for c in channels
                if c.get("type") in THREAD_TYPES
                and self.snap.channels.get(c.get("parent_id"), {}).get("type") in ROOMS
            ),
            key=lambda c: int(c["id"]),
        )
        missing = self._match(categories + rooms)
        self._check_empty(rooms)
        self._check_community(missing)
        events = self._events(rooms, threads)
        try:
            for channel in missing:
                self._create(channel)
            for *_, action in events:
                action()
            for thread in threads:
                if thread.get("thread_metadata", {}).get("archived") and thread["id"] in self.ids:
                    self.api.call(
                        "PATCH",
                        f"/channels/{self.ids[thread['id']]}",
                        json={"archived": True},
                        what=f"archive {self._where(thread['id'])}",
                    )
        except PopulateError as exc:
            if self.report.created or self.report.messages:
                raise PopulateError(
                    f"{exc}. Stopped after creating {len(self.report.created)} channels and "
                    f"posting {self.report.messages} messages. To start again, delete the "
                    "channels it filled (or use a new server)",
                    exc.status,
                ) from None
            raise
        finally:
            self._delete_webhooks()
        return self.report

    # Before changing anything

    def _match(self, wanted: list[dict]) -> list[dict]:
        """Map the snapshot's categories and channels onto the server's, by name. Returns the
        ones the server lacks."""
        try:
            server = self.api.call(
                "GET", f"/guilds/{self.guild_id}/channels", what="list the server's channels"
            )
        except PopulateError as exc:
            if exc.status in (403, 404):
                raise PopulateError(
                    f"can't see server {self.guild_id}: check the ID, and that the seeder bot "
                    f"is in it ({exc})",
                    exc.status,
                ) from None
            raise
        # Categories are matched with categories, everything else with everything else, so a
        # "General" category and Discord's default "General" voice channel don't clash.
        by_name: dict[tuple[bool, str], list[dict]] = {}
        for channel in server:
            key = (channel.get("type") == CATEGORY, channel["name"])
            by_name.setdefault(key, []).append(channel)
        missing = []
        for channel in wanted:
            same = by_name.get((channel["type"] == CATEGORY, channel["name"]), [])
            if len(same) > 1:
                raise PopulateError(
                    f"the server has more than one channel named {_label(channel)}; rename all "
                    "but one"
                )
            if not same:
                missing.append(channel)
            elif same[0]["type"] != channel["type"]:
                raise PopulateError(
                    f"{_label(channel)} exists as a {_kind(same[0])}, but the demo needs a "
                    f"{_kind(channel)}: rename or delete it, and populate will create it"
                )
            else:
                self.ids[channel["id"]] = same[0]["id"]
        return missing

    def _check_empty(self, rooms: list[dict]) -> None:
        active = self.api.call(
            "GET", f"/guilds/{self.guild_id}/threads/active", what="list the server's threads"
        )["threads"]
        busy = []
        for room in rooms:
            live = self.ids.get(room["id"])
            if live is None:
                continue
            what = f"read #{room['name']}"
            if any(t.get("parent_id") == live for t in active):
                busy.append(room)
            elif room["type"] == FORUM:
                path = f"/channels/{live}/threads/archived/public"
                if self.api.call("GET", path, params={"limit": 2}, what=what)["threads"]:
                    busy.append(room)
            elif self.api.call("GET", f"/channels/{live}/messages", params={"limit": 1}, what=what):
                busy.append(room)
        if busy:
            raise PopulateError(
                "{} already {} messages. populate only fills empty channels, so the demo is "
                "never posted twice: use a new server, or delete those channels and populate "
                "will create them".format(
                    ", ".join(_label(r) for r in busy), "has" if len(busy) == 1 else "have"
                )
            )

    def _check_community(self, missing: list[dict]) -> None:
        needs = [c for c in missing if c["type"] in (ANNOUNCEMENT, FORUM)]
        if not needs:
            return
        guild = self.api.call("GET", f"/guilds/{self.guild_id}", what="read the server")
        if "COMMUNITY" not in guild.get("features", []):
            raise PopulateError(
                "{} must be created, and Discord only has {} in Community servers: turn on "
                "Server Settings → Enable Community, then run populate again".format(
                    ", ".join(_label(c) for c in needs),
                    " and ".join(sorted({_kind(c) + "s" for c in needs})),
                )
            )

    def _events(self, rooms: list[dict], threads: list[dict]) -> list[tuple]:
        """Everything to post, as (when, order, id, action), oldest first. A thread is made
        before its messages."""
        events: list[tuple] = []

        def add(message: dict, order: int, action: Callable[[], Any]) -> None:
            events.append((_when(message), order, int(message["id"]), action))

        thread_ids = {t["id"] for t in threads}
        for thread in threads:
            parent = self.snap.channels[thread["parent_id"]]
            history = [m for m in self._history(thread["id"]) if _postable(m)]
            if parent["type"] == FORUM:  # a forum post opens with its first message
                if not history:
                    continue  # Discord can't make an empty post
                opener = next((m for m in history if m["id"] == thread["id"]), history[0])
                add(opener, 0, partial(self._forum_post, thread, opener))
                history = [m for m in history if m is not opener]
            else:
                starter = next(
                    (m for m in self._history(parent["id"]) if m["id"] == thread["id"]), None
                )
                if starter is not None and _postable(starter):
                    add(starter, 0, partial(self._thread_from, thread, starter))
                else:
                    when = snowflake_time(thread["id"])
                    events.append((when, 0, int(thread["id"]), partial(self._thread, thread)))
            for message in history:
                add(message, 1, partial(self._post, thread["id"], message))
        for room in rooms:
            for message in self._history(room["id"]):
                if message["id"] not in thread_ids and _postable(message):
                    add(message, 1, partial(self._post, room["id"], message))
        return sorted(events, key=lambda e: e[:3])

    def _history(self, channel_id: str) -> list[dict]:
        return sorted(self.snap.messages.get(channel_id, []), key=lambda m: int(m["id"]))

    # Changing the server

    def _create(self, channel: dict) -> None:
        body: dict[str, Any] = {"name": channel["name"], "type": channel["type"]}
        if channel.get("topic"):
            body["topic"] = channel["topic"]
        if channel.get("parent_id") in self.ids:
            body["parent_id"] = self.ids[channel["parent_id"]]
        try:
            made = self.api.call(
                "POST", f"/guilds/{self.guild_id}/channels", json=body, what="create channels"
            )
        except PopulateError as exc:
            if exc.status == 400 and channel["type"] in (ANNOUNCEMENT, FORUM):
                raise PopulateError(
                    f"Discord won't create {_label(channel)}, a {_kind(channel)}: turn on "
                    f"Server Settings → Enable Community first ({exc})",
                    exc.status,
                ) from None
            raise
        self.ids[channel["id"]] = made["id"]
        self.report.created.append(_label(channel))
        self.say(f"created {_label(channel)}")

    def _thread(self, thread: dict) -> None:
        """A thread with no starter message (Discord posts its own "started a thread")."""
        body: dict[str, Any] = {"name": thread["name"], "type": thread["type"]}
        if thread["type"] == PRIVATE_THREAD:
            body["invitable"] = False
        parent = self.ids[thread["parent_id"]]
        made = self.api.call(
            "POST", f"/channels/{parent}/threads", json=body, what="create threads"
        )
        self._made(thread, made["id"])

    def _thread_from(self, thread: dict, starter: dict) -> None:
        sent = self._post(thread["parent_id"], starter)
        if sent is None:
            return self._thread(thread)
        parent = self.ids[thread["parent_id"]]
        made = self.api.call(
            "POST",
            f"/channels/{parent}/messages/{sent['id']}/threads",
            json={"name": thread["name"]},
            what="create threads",
        )
        self._made(thread, made["id"])

    def _forum_post(self, thread: dict, opener: dict) -> None:
        sent = self._post(thread["parent_id"], opener, thread_name=thread["name"])
        if sent is not None:
            self._made(thread, sent["channel_id"])  # the post's first message is in the post

    def _made(self, thread: dict, live_id: str) -> None:
        self.ids[thread["id"]] = live_id
        self.report.threads += 1
        self.say(f"started {self._where(thread['id'])}")

    def _post(
        self, channel_id: str, message: dict, *, thread_name: str | None = None
    ) -> dict | None:
        channel = self.snap.channels[channel_id]
        in_thread = channel["type"] in THREAD_TYPES
        if in_thread and channel_id not in self.ids:
            return None  # its thread couldn't be made
        hook_id, hook_token = self._hook(channel["parent_id"] if in_thread else channel_id)
        author = _display_name(message.get("author") or {})
        payload: dict[str, Any] = {
            "username": author[:80],
            "content": self._text(message),
            "allowed_mentions": {"parse": []},  # nobody is pinged
        }
        if thread_name:
            payload["thread_name"] = thread_name
        params = {"wait": "true"} | ({"thread_id": self.ids[channel_id]} if in_thread else {})
        names = [a.get("filename") or "file" for a in message.get("attachments", [])]
        if not payload["content"] and not names:
            return None
        if names:
            payload["attachments"] = [{"id": i, "filename": n} for i, n in enumerate(names)]
            body: dict[str, Any] = {
                "data": {"payload_json": json.dumps(payload)},
                "files": [
                    (f"files[{i}]", (n, PLACEHOLDER, "text/plain")) for i, n in enumerate(names)
                ],
            }
        else:
            body = {"json": payload}
        try:
            sent = self.api.call(
                "POST",
                f"/webhooks/{hook_id}/{hook_token}",
                params=params,
                what="post messages",
                **body,
            )
        except PopulateError:
            if channel["type"] != PRIVATE_THREAD:
                raise
            self.report.by_hand.append(
                f"in {self._where(channel_id)} (private), post as {author}: {payload['content']}"
            )
            return None
        self.report.messages += 1
        return sent

    def _hook(self, room_id: str) -> tuple[str, str]:
        live = self.ids[room_id]
        if live not in self.hooks:
            made = self.api.call(
                "POST",
                f"/channels/{live}/webhooks",
                json={"name": WEBHOOK_NAME},
                what="add webhooks",
            )
            self.hooks[live] = (made["id"], made["token"])
        return self.hooks[live]

    def _delete_webhooks(self) -> None:
        for hook_id, _ in self.hooks.values():
            try:
                self.api.call("DELETE", f"/webhooks/{hook_id}", what="delete webhooks")
            except PopulateError as exc:
                self.say(
                    f"couldn't delete the webhook {WEBHOOK_NAME!r} ({exc}); remove it in Edit "
                    "Channel → Integrations"
                )

    def _text(self, message: dict) -> str:
        people = {u["id"]: _display_name(u) for u in message.get("mentions", [])}
        text = message.get("content") or ""
        text = _USER.sub(lambda m: f"@{people.get(m.group(1), 'someone')}", text)
        text = _ROLE.sub("@role", text)
        text = _CHANNEL.sub(self._channel_mention, text)
        text = _EMOJI.sub(lambda m: f":{m.group(1)}:", text)
        return text.strip()

    def _channel_mention(self, match: Any) -> str:
        old = match.group(1)
        if old in self.ids:
            return f"<#{self.ids[old]}>"
        return f"#{self.snap.channels.get(old, {}).get('name') or 'a channel'}"

    def _where(self, channel_id: str) -> str:
        channel = self.snap.channels[channel_id]
        if channel["type"] in THREAD_TYPES:
            return f"#{self.snap.channels[channel['parent_id']]['name']} › {channel['name']}"
        return f"#{channel['name']}"


def _postable(message: dict) -> bool:
    return message.get("type") in CONTENT_TYPES  # not system messages ("started a thread")


def _when(message: dict) -> datetime:
    return _parse_time(message["timestamp"])


def _label(channel: dict) -> str:
    if channel.get("type") == CATEGORY:
        return f"category {channel['name']}"
    return f"#{channel['name']}"


def _kind(channel: dict) -> str:
    return KINDS.get(channel.get("type"), f"channel of type {channel.get('type')}")


# Talking to Discord


class _Api:
    """Discord REST calls with rate limits handled. Only reads are retried after a server or
    network error: a write might have gone through, and posting it again would double it."""

    def __init__(self, http: httpx.Client, sleep: Callable[[float], None]) -> None:
        self.http = http
        self.sleep = sleep

    def call(self, method: str, path: str, *, what: str, **kwargs: Any) -> Any:
        failures = 0
        while True:
            failures += 1
            try:
                response = self.http.request(method, path, **kwargs)
            except httpx.TransportError as exc:
                if method != "GET" or failures > 3:
                    raise PopulateError(
                        f"Discord can't be reached ({type(exc).__name__}) trying to {what}"
                    ) from None
                self.sleep(2.0 ** (failures - 1))
                continue
            if response.status_code == 429:
                wait = _retry_after(response)
                if wait > _MAX_WAIT or failures > 8:
                    raise PopulateError(f"Discord rate limit: asked to wait {wait:.0f} s", 429)
                self.sleep(wait)
                continue
            if response.status_code >= 500 and method == "GET" and failures <= 3:
                self.sleep(2.0 ** (failures - 1))
                continue
            if response.is_success:
                self._pace(response)
                return response.json() if response.content else None
            raise _refused(response, what)

    def _pace(self, response: httpx.Response) -> None:
        """Wait out a used-up rate limit bucket instead of running into a 429."""
        if response.headers.get("X-RateLimit-Remaining") == "0":
            try:
                self.sleep(min(float(response.headers["X-RateLimit-Reset-After"]), _MAX_WAIT))
            except (KeyError, ValueError):
                pass


def _refused(response: httpx.Response, what: str) -> PopulateError:
    try:
        body = response.json()
        code, reason = body.get("code"), body.get("message")
    except (ValueError, AttributeError):
        code, reason = None, None
    status = response.status_code
    if status == 401:
        return PopulateError("Discord refused the seeder bot's token (401)", status)
    if status == 403:
        return PopulateError(
            f"the seeder bot isn't allowed to {what} (403, code {code}): invite it with "
            f"permissions={POPULATE_PERMISSIONS}, and add its role to any private category",
            status,
        )
    return PopulateError(f"Discord refused to {what} ({status}, code {code}: {reason})", status)


# Command line (`discord populate`, see discord.py)


def populate_command(guild_id: str, snapshot_path: Path) -> int:
    try:
        snapshot = load_snapshot(snapshot_path)
    except SnapshotError as exc:
        print(f"populate: {exc}")
        return 1
    token = os.environ.get("DISCORD_POPULATE_TOKEN") or getpass.getpass(
        "Seeder bot token (not saved): "
    )
    token = token.strip()
    if not token:
        print("populate: no seeder bot token given")
        return 1
    settings = get_settings()
    if token == settings.discord_bot_token:
        print(
            "populate: that is the connector's read-only bot (DISCORD_BOT_TOKEN). Posting needs "
            "a separate seeder bot; see docs/discord-setup.md"
        )
        return 1
    try:
        report = populate(snapshot, guild_id, lambda: _http(settings.discord_api_base, token))
    except PopulateError as exc:
        print(f"populate: {exc}")
        return 1
    print(
        f"Posted {report.messages} messages and started {report.threads} threads"
        + (f"; created {', '.join(report.created)}" if report.created else "")
        + "."
    )
    for note in report.by_hand:
        print(f"Discord refused one message; post it yourself {note}")
    print(
        "Next: remove the seeder bot (Server Settings → Integrations), then run `discord "
        "connect` for each Discord source (docs/discord-setup.md)."
    )
    return 0
