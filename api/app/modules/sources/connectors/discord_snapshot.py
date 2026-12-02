"""Saved copies of a Discord server, and a stand-in for Discord's API that serves them.
Card M4-09 owns this file.

A snapshot is a JSON file holding a server's channels (threads included) and their messages,
exactly as Discord's REST API (v10) returns them:

    {"format": "capybara-discord-snapshot", "version": 1, "recorded_at": "...", "source": "...",
     "guild": {"id": "...", "name": "..."},
     "channels": [<channel objects, threads included>],
     "messages": {"<channel or thread id>": [<message objects>]}}

`replay_transport(snapshot)` answers the API calls the Discord connector (and `discord connect`)
makes, from the snapshot,
with Discord's documented behaviour (newest first, `limit` 1 to 100, `before`/`after`/`around`
exclusive, archived threads newest-archived first with `has_more`) and Discord's error shapes.
Plugged into an httpx client, the connector runs exactly as against Discord. That is how:
- tests run without Discord (api/tests/fixtures/discord/), and
- the demo falls back to a saved copy of the demo server (seed/discord/demo-server.json) when
  there is no bot token or no network.

Like a bot that hasn't been added to them, the replay can't read private threads (403).
"""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx

FORMAT = "capybara-discord-snapshot"
VERSION = 1
API_PREFIX = "/api/v10"
DISCORD_EPOCH_MS = 1420070400000

TEXT, CATEGORY, ANNOUNCEMENT = 0, 4, 5
ANNOUNCEMENT_THREAD, PUBLIC_THREAD, PRIVATE_THREAD, FORUM = 10, 11, 12, 15
THREAD_TYPES = frozenset({ANNOUNCEMENT_THREAD, PUBLIC_THREAD, PRIVATE_THREAD})


class SnapshotError(ValueError):
    """The file is not a snapshot this code can read."""


def snowflake_time(snowflake: str) -> datetime:
    """When a Discord ID was created: (id >> 22) + the Discord epoch, in milliseconds."""
    return datetime.fromtimestamp(((int(snowflake) >> 22) + DISCORD_EPOCH_MS) / 1000, UTC)


@dataclass
class Snapshot:
    guild: dict[str, Any]
    channels: dict[str, dict[str, Any]]
    messages: dict[str, list[dict[str, Any]]]
    recorded_at: str = ""
    source: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "format": FORMAT,
            "version": VERSION,
            "recorded_at": self.recorded_at,
            "source": self.source,
            "guild": self.guild,
            "channels": list(self.channels.values()),
            "messages": self.messages,
        }


def load_snapshot(path: str | Path) -> Snapshot:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SnapshotError(f"can't read the Discord snapshot {str(path)!r}") from exc
    return parse_snapshot(data)


def parse_snapshot(data: Any) -> Snapshot:
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise SnapshotError("not a Discord snapshot (format is not capybara-discord-snapshot)")
    if data.get("version") != VERSION:
        raise SnapshotError(f"unsupported Discord snapshot version {data.get('version')!r}")
    guild, channels, messages = data.get("guild"), data.get("channels"), data.get("messages")
    if not isinstance(guild, dict) or not isinstance(guild.get("id"), str):
        raise SnapshotError("the snapshot has no guild id")
    if not isinstance(channels, list) or not isinstance(messages, dict):
        raise SnapshotError("the snapshot needs a channels list and a messages object")
    by_id = {c["id"]: c for c in channels if isinstance(c, dict) and isinstance(c.get("id"), str)}
    if len(by_id) != len(channels):
        raise SnapshotError("every channel needs a string id, and ids must be unique")
    for channel_id, history in messages.items():
        if channel_id not in by_id or not isinstance(history, list):
            raise SnapshotError(f"messages for unknown channel {channel_id!r}")
    return Snapshot(
        guild=guild,
        channels=by_id,
        messages={k: list(v) for k, v in messages.items()},
        recorded_at=str(data.get("recorded_at", "")),
        source=str(data.get("source", "")),
    )


# The replay server


@dataclass
class ReplayLog:
    """Every request the replay answered, as (path without the API prefix, query params)."""

    requests: list[tuple[str, dict[str, str]]] = field(default_factory=list)

    def paths(self) -> list[str]:
        return [path for path, _ in self.requests]


def replay_transport(snapshot: Snapshot, log: ReplayLog | None = None) -> httpx.MockTransport:
    """An httpx transport that answers Discord API v10 calls from `snapshot`."""

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = {k: v[-1] for k, v in parse_qs(request.url.query.decode()).items()}
        if log is not None:
            log.requests.append((path.removeprefix(API_PREFIX), params))
        if not request.headers.get("Authorization", "").startswith("Bot "):
            return _error(401, 0, "401: Unauthorized")
        if not request.headers.get("User-Agent", "").startswith("DiscordBot ("):
            return _error(403, 0, "requests need a DiscordBot (url, version) User-Agent")
        if request.method != "GET" or not path.startswith(API_PREFIX + "/"):
            return _error(404, 0, "404: Not Found")
        return _route(snapshot, path.removeprefix(API_PREFIX).strip("/").split("/"), params)

    return httpx.MockTransport(handle)


def _route(snapshot: Snapshot, parts: list[str], params: dict[str, str]) -> httpx.Response:
    match parts:
        case ["guilds", guild_id, "channels"]:
            if guild_id != snapshot.guild["id"]:
                return _error(404, 10004, "Unknown Guild")
            rooms = [c for c in snapshot.channels.values() if c.get("type") not in THREAD_TYPES]
            return httpx.Response(200, json=rooms)  # Discord leaves threads out of this list
        case ["guilds", guild_id, "threads", "active"]:
            if guild_id != snapshot.guild["id"]:
                return _error(404, 10004, "Unknown Guild")
            threads = [
                c
                for c in snapshot.channels.values()
                if c.get("type") in THREAD_TYPES and not c["thread_metadata"]["archived"]
            ]
            return httpx.Response(200, json={"threads": threads, "members": []})
        case ["channels", channel_id]:
            channel = snapshot.channels.get(channel_id)
            if channel is None:
                return _error(404, 10003, "Unknown Channel")
            return httpx.Response(200, json=channel)
        case ["channels", channel_id, "messages"]:
            return _messages(snapshot, channel_id, params)
        case ["channels", channel_id, "threads", "archived", "public"]:
            return _archived_threads(snapshot, channel_id, params)
    return _error(404, 0, "404: Not Found")


def _messages(snapshot: Snapshot, channel_id: str, params: dict[str, str]) -> httpx.Response:
    channel = snapshot.channels.get(channel_id)
    if channel is None:
        return _error(404, 10003, "Unknown Channel")
    if channel.get("type") == PRIVATE_THREAD:
        return _error(403, 50001, "Missing Access")
    if channel.get("type") == CATEGORY:
        return _error(400, 50024, "Cannot execute action on this channel type")
    try:
        limit = int(params.get("limit", "50"))
    except ValueError:
        return _invalid("limit", "Value is not int.")
    if not 1 <= limit <= 100:
        return _invalid("limit", "int value should be less than or equal to 100.")
    anchors = [name for name in ("before", "after", "around") if name in params]
    if len(anchors) > 1:
        return _invalid(anchors[1], "before, after and around are mutually exclusive")

    history = sorted(snapshot.messages.get(channel_id, []), key=lambda m: int(m["id"]))
    if not anchors:
        page = history[-limit:]
    elif anchors[0] == "before":
        page = [m for m in history if int(m["id"]) < int(params["before"])][-limit:]
    elif anchors[0] == "after":
        page = [m for m in history if int(m["id"]) > int(params["after"])][:limit]
    else:  # around: up to `limit` messages centred on the given id
        centre = sum(1 for m in history if int(m["id"]) < int(params["around"]))
        start = max(0, centre - limit // 2)
        page = history[start : start + limit]
    return httpx.Response(200, json=list(reversed(page)))  # newest first, as Discord returns


def _archived_threads(
    snapshot: Snapshot, channel_id: str, params: dict[str, str]
) -> httpx.Response:
    channel = snapshot.channels.get(channel_id)
    if channel is None:
        return _error(404, 10003, "Unknown Channel")
    if channel.get("type") not in (TEXT, ANNOUNCEMENT, FORUM):
        return _error(400, 50024, "Cannot execute action on this channel type")
    try:
        limit = int(params.get("limit", "50"))
        before = datetime.fromisoformat(params["before"]) if "before" in params else None
    except ValueError:
        return _invalid("before", "Could not interpret the value as an ISO8601 timestamp.")
    if limit < 2:
        return _invalid("limit", "int value should be greater than or equal to 2.")

    def archived_at(thread: dict) -> datetime:
        return datetime.fromisoformat(thread["thread_metadata"]["archive_timestamp"])

    threads = sorted(
        (
            c
            for c in snapshot.channels.values()
            if c.get("parent_id") == channel_id
            and c.get("type") in (ANNOUNCEMENT_THREAD, PUBLIC_THREAD)
            and c["thread_metadata"]["archived"]
            and (before is None or archived_at(c) < before)
        ),
        key=archived_at,
        reverse=True,  # "ordered by archive_timestamp, in descending order"
    )
    return httpx.Response(
        200, json={"threads": threads[:limit], "members": [], "has_more": len(threads) > limit}
    )


def _error(status: int, code: int, message: str) -> httpx.Response:
    return httpx.Response(status, json={"message": message, "code": code})


def _invalid(field_name: str, message: str) -> httpx.Response:
    return httpx.Response(
        400,
        json={
            "message": "Invalid Form Body",
            "code": 50035,
            "errors": {
                field_name: {"_errors": [{"code": "BASE_TYPE_INVALID", "message": message}]}
            },
        },
    )
