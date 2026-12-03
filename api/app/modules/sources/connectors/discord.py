"""Discord connector: allow-listed channels only, pulled over the REST API. Card M4-09 owns this.

No always-on bot: each run reads history over Discord's REST API (v10) with httpx and stops.
Setup (bot, Message Content intent, permissions, IDs): docs/discord-setup.md.

One source per department. Its config lists the channels to read and the sensitivity of each:

    {"guild_id": "1302...",
     "channels": {"1566...082": {"sensitivity": "public"},
                  "1566...087": {"sensitivity": "internal"}},
     "replay": "seed/discord/demo-server.json"}       # optional: read a saved copy instead

  A saved copy's server, channel and message IDs may be made up (the demo one is hand-written),
  so its items link to discord.example, a reserved domain, instead of discord.com: the UI offers
  "Open the original" only for links that can open (ui/components/document_viewer.py), as for
  the mock tickets. Items read live link to Discord.

- Only listed channels are ever requested, plus one server-wide "active threads" call whose
  results are filtered to threads of listed channels. Listed channels must be text,
  announcement or forum channels in that server.
- Private threads are never read, even in a listed channel.
- A thread or forum post is one document: `thread:<thread id>`, linking to the thread. A thread
  started from a message also holds that message. Messages outside threads are one document per
  channel per UTC day: `channel:<channel id>:<YYYY-MM-DD>`, linking to the day's first message.
- Every message is one line, `[YYYY-MM-DD HH:MM] Name: text`, so the pipeline's chunker breaks
  long threads between messages. The title (`#channel: thread name`) is embedded with every
  chunk (card M2-04), so each piece of a long thread still carries it. There is no overlap.
- Mentions become names (`@Maya Chen`, `#eng-payments`), custom emoji become `:name:`, and
  attachments become `[attachment: file.pdf]`. System messages (pins, "started a thread") and
  messages with no text and no attachments are left out.
- Sensitivity is the channel's, from the config: a thread gets its channel's label. A channel
  listed without one gets the source default, else restricted (card M2-04).

Each run re-reads every listed channel and builds every document, so edited and deleted
messages are picked up on the next run. Only documents whose content changed are handed to the
pipeline. To save requests, a thread whose name, message count, last message, archive time and
starter message are all unchanged since the last run is not re-read. An edit to an older message
in such a thread is picked up when the thread next changes, or by `ingest --full`.

Errors an admin can fix (a refused token, a channel the bot can't see) are `ConnectorError`s:
they fail the run, which keeps every stored document, and never quote message text.

Commands (`python -m app.modules.sources.connectors.discord <command>`):

    populate --guild <server id>     # post the demo conversations into an empty server
                                     # (discord_populate.py; needs a separate seeder bot)
    connect --source engineering-discord --guild <server id>
                                     # read that server live: finds the source's channels by
                                     # name, checks the bot can read them, drops "replay"
    record --source engineering-discord --out recording.json
                                     # a saved copy of what the source can read (test
                                     # fixtures, demo fallback); merges into the file if it
                                     # exists and is from the same server
"""

import argparse
import hashlib
import json
import logging
import re
import time
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from app.config import get_settings
from app.modules.sources.connectors.base import ConnectorError, SourceItem
from app.modules.sources.connectors.discord_snapshot import (
    ANNOUNCEMENT,
    ANNOUNCEMENT_THREAD,
    FORUM,
    PUBLIC_THREAD,
    TEXT,
    Snapshot,
    SnapshotError,
    load_snapshot,
    replay_transport,
    snowflake_time,
)
from app.shared.types import Sensitivity

log = logging.getLogger(__name__)

# api/app/modules/sources/connectors/discord.py -> the repo root (/ in the API container).
REPO_ROOT = Path(__file__).resolve().parents[5]
USER_AGENT = "DiscordBot (https://example.com/capybara-labs, 1.0)"
DISCORD_LINK = "https://discord.com/channels"
REPLAY_LINK = "https://discord.example/channels"  # a saved copy's IDs open nothing
READABLE_CHANNELS = (TEXT, ANNOUNCEMENT, FORUM)
READABLE_THREADS = (ANNOUNCEMENT_THREAD, PUBLIC_THREAD)  # never PRIVATE_THREAD
CONTENT_TYPES = (0, 19)  # DEFAULT, REPLY; everything else is a system message
PAGE = 100  # Discord's maximum page size
_CURSOR_VERSION = 1
_MAX_WAIT = 60.0  # seconds; a longer rate-limit wait fails the run instead of hanging it


class DiscordError(ConnectorError):
    """Discord can't be read for a reason an admin can fix. Never quotes message text."""


@dataclass(frozen=True)
class ChannelRule:
    sensitivity: Sensitivity | None


class DiscordConnector:
    def __init__(
        self,
        guild_id: str,
        channels: dict[str, ChannelRule],
        client: Callable[[], httpx.Client],
        *,
        sleep: Callable[[float], None] = time.sleep,
        link_base: str = DISCORD_LINK,
    ) -> None:
        self.guild_id = guild_id
        self.link_base = link_base
        self.channels = channels
        self._client = client
        self._sleep = sleep
        self._present: set[str] | None = None
        self._cursor: dict[str, Any] | None = None

    @classmethod
    def from_config(cls, config: dict[str, Any], *, root: Path | None = None) -> "DiscordConnector":
        """Build from a source's config (see the module docstring)."""
        guild_id, rules = _parse_config(config)
        settings = get_settings()
        if config.get("replay"):
            snapshot = _load_replay(str(config["replay"]), root or REPO_ROOT)
            return cls(
                guild_id,
                rules,
                lambda: _http(settings.discord_api_base, "replay", snapshot),
                link_base=REPLAY_LINK,
            )
        if not settings.discord_bot_token:
            raise DiscordError("DISCORD_BOT_TOKEN is not set (see docs/discord-setup.md)")
        token = settings.discord_bot_token
        return cls(guild_id, rules, lambda: _http(settings.discord_api_base, token))

    # Connector contract (connectors/base.py)

    def fetch(self, cursor: str | None) -> Iterator[SourceItem]:
        """Yield every document that changed since the cursor (all of them if None)."""
        self._present, self._cursor = None, None
        previous = _read_cursor(cursor)
        docs: dict[str, str] = {}
        threads: dict[str, str] = {}
        with self._client() as api:
            reader = _Reader(api, self.guild_id, self._sleep)
            for channel_id in sorted(self.channels, key=int):
                for item, thread_key in self._channel_items(reader, channel_id, previous):
                    if isinstance(item, str):  # an unchanged thread: carried forward
                        docs[item] = previous["docs"][item]
                        threads[item.removeprefix("thread:")] = thread_key
                        continue
                    digest = _digest(item)
                    docs[item.external_id] = digest
                    if thread_key:
                        threads[item.external_id.removeprefix("thread:")] = thread_key
                    if previous["docs"].get(item.external_id) != digest:
                        yield item
        self._present = set(docs)
        self._cursor = {"v": _CURSOR_VERSION, "docs": docs, "threads": threads}

    def next_cursor(self) -> str | None:
        if self._cursor is None:  # fetch didn't finish: read everything next time
            return None
        return json.dumps(self._cursor, sort_keys=True, separators=(",", ":"))

    def current_ids(self) -> set[str]:
        if self._present is None:
            for _ in self.fetch(None):
                pass
        return set(self._present or ())

    # Reading one channel

    def _channel_items(
        self, reader: "_Reader", channel_id: str, previous: dict[str, Any]
    ) -> Iterator[tuple[SourceItem | str, str | None]]:
        channel = reader.channel(channel_id)
        if channel.get("guild_id") != self.guild_id:
            raise DiscordError(f"channel {channel_id} is not in server {self.guild_id}")
        if channel.get("type") not in READABLE_CHANNELS:
            raise DiscordError(
                f"channel {channel_id} is not a text, announcement or forum channel; list those"
            )
        rule = self.channels[channel_id]
        names = reader.channel_names
        threads = reader.threads_of(channel_id)
        thread_ids = {t["id"] for t in threads}

        messages = [] if channel["type"] == FORUM else reader.messages(channel_id)
        starters = {m["id"]: m for m in messages if m["id"] in thread_ids}
        loose = [m for m in messages if m["id"] not in starters]
        self._warn_if_text_is_missing(channel_id, messages)

        for thread in threads:
            starter = starters.get(thread["id"])
            key = _thread_key(thread, starter)
            external_id = f"thread:{thread['id']}"
            if previous["threads"].get(thread["id"]) == key and external_id in previous["docs"]:
                yield external_id, key
                continue
            history = [m for m in reader.messages(thread["id"]) if m.get("type") != 21]
            item = _document(
                external_id=external_id,
                title=f"#{channel['name']}: {thread['name']}",
                link=f"{self.link_base}/{self.guild_id}/{thread['id']}",
                messages=([starter] if starter else []) + history,
                names=names,
                sensitivity=rule.sensitivity,
                fallback_time=snowflake_time(thread["id"]),
            )
            if item is not None:
                yield item, key

        by_day: dict[str, list[dict]] = defaultdict(list)
        for message in loose:
            by_day[_parse_time(message["timestamp"]).date().isoformat()].append(message)
        for day, day_messages in sorted(by_day.items()):
            item = _document(
                external_id=f"channel:{channel_id}:{day}",
                title=f"#{channel['name']} on {day}",
                link=f"{self.link_base}/{self.guild_id}/{channel_id}/{day_messages[0]['id']}",
                messages=day_messages,
                names=names,
                sensitivity=rule.sensitivity,
                fallback_time=snowflake_time(day_messages[0]["id"]),
            )
            if item is not None:
                yield item, None

    def _warn_if_text_is_missing(self, channel_id: str, messages: list[dict]) -> None:
        ordinary = [m for m in messages if m.get("type") in CONTENT_TYPES]
        if len(ordinary) >= 3 and not any(m.get("content") for m in ordinary):
            log.warning(
                "every message came back without text; is the Message Content intent on?",
                extra={"channel_id": channel_id},
            )

    # Recording

    def record(self) -> Snapshot:
        """A snapshot of everything this source may read: its channels, threads and messages."""
        channels: dict[str, dict] = {}
        messages: dict[str, list[dict]] = {}
        with self._client() as api:
            reader = _Reader(api, self.guild_id, self._sleep)
            for channel_id in sorted(self.channels, key=int):
                channel = reader.channel(channel_id)
                if channel.get("guild_id") != self.guild_id:
                    raise DiscordError(f"channel {channel_id} is not in server {self.guild_id}")
                channels[channel_id] = channel
                messages[channel_id] = (
                    [] if channel["type"] == FORUM else reader.messages(channel_id)
                )
                for thread in reader.threads_of(channel_id):
                    channels[thread["id"]] = thread
                    messages[thread["id"]] = reader.messages(thread["id"])
        return Snapshot(
            guild={"id": self.guild_id, "name": ""},
            channels=channels,
            messages=messages,
            recorded_at=datetime.now(UTC).isoformat(),
            source="Recorded from Discord with `discord record` (card M4-09).",
        )


def _parse_config(config: dict[str, Any]) -> tuple[str, dict[str, ChannelRule]]:
    guild_id = config.get("guild_id")
    channels = config.get("channels")
    if not isinstance(guild_id, str) or not guild_id.isdigit():
        raise DiscordError("the source config needs a guild_id (the server ID, as a string)")
    if not isinstance(channels, dict) or not channels:
        raise DiscordError("the source config needs a non-empty channels list")
    rules: dict[str, ChannelRule] = {}
    for channel_id, rule in channels.items():
        if not str(channel_id).isdigit() or not isinstance(rule, dict):
            raise DiscordError(f"channel {channel_id!r} in the config is not a channel ID")
        label = rule.get("sensitivity")
        if label is not None and label not in {s.value for s in Sensitivity}:
            raise DiscordError(f"channel {channel_id} has an unknown sensitivity {label!r}")
        rules[str(channel_id)] = ChannelRule(Sensitivity(label) if label else None)
    return guild_id, rules


# Connecting a source to a live server


def connect(
    config: dict[str, Any],
    guild_id: str,
    client: Callable[[], httpx.Client],
    *,
    root: Path | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """The config that reads the same channels, found by name, live on server `guild_id`.

    The names come from the source's replay file, or from Discord if it is already live. Each
    channel keeps its rule (its sensitivity). Every channel is read once before anything is
    returned, so a missing permission shows up here rather than in the next sync. The config
    that comes back has no "replay": the source reads Discord from then on, and the seed leaves
    it alone. Raises DiscordError, naming what to fix, and changes nothing.
    """
    if not guild_id.isdigit():
        raise DiscordError(f"{guild_id!r} is not a server ID (a long number)")
    _, rules = _parse_config(config)
    old_rules: dict[str, Any] = config["channels"]
    with client() as api:
        reader = _Reader(api, guild_id, sleep)
        if config.get("replay"):
            saved = _load_replay(str(config["replay"]), root or REPO_ROOT).channels
            names = {cid: saved[cid]["name"] for cid in rules if cid in saved}
            unknown = sorted(set(rules) - set(names))
            if unknown:
                raise DiscordError(f"channels {unknown} are not in the replay file")
        else:
            names = {cid: reader.channel(cid).get("name", "") for cid in rules}

        try:
            server = reader.get(f"/guilds/{guild_id}/channels", None)
        except DiscordError as exc:
            raise DiscordError(
                f"can't list the channels of server {guild_id}; is the bot in it? ({exc})"
            ) from None
        found: dict[str, list[str]] = defaultdict(list)
        for channel in server:
            if channel.get("type") in READABLE_CHANNELS:
                found[channel["name"]].append(channel["id"])
        missing = sorted(n for n in names.values() if not found.get(n))
        if missing:
            raise DiscordError(
                "server {} has no text, announcement or forum channel named {}".format(
                    guild_id, ", ".join(f"#{n}" for n in missing)
                )
            )
        twice = sorted(n for n in names.values() if len(found[n]) > 1)
        if twice:
            raise DiscordError(
                "server {} has more than one channel named {}; rename all but one".format(
                    guild_id, ", ".join(f"#{n}" for n in twice)
                )
            )

        channels = {found[names[old]][0]: dict(old_rules[old]) for old in rules}
        for channel_id in channels:  # read each once: View Channels and Read Message History
            if reader.channel(channel_id).get("type") == FORUM:
                reader.get(f"/channels/{channel_id}/threads/archived/public", channel_id, limit=2)
            else:
                reader.get(f"/channels/{channel_id}/messages", channel_id, limit=1)

    kept = {k: v for k, v in config.items() if k not in ("replay", "guild_id", "channels")}
    return kept | {"guild_id": guild_id, "channels": channels}


# Talking to Discord


def _http(base_url: str, token: str, snapshot: Snapshot | None = None) -> httpx.Client:
    return httpx.Client(
        base_url=base_url,
        headers={"Authorization": f"Bot {token}", "User-Agent": USER_AGENT},
        timeout=httpx.Timeout(10.0),
        transport=replay_transport(snapshot) if snapshot is not None else None,
    )


def _load_replay(path: str, root: Path) -> Snapshot:
    relative = Path(path)
    full = (root / relative).resolve()
    if relative.is_absolute() or ".." in relative.parts or not full.is_relative_to(root.resolve()):
        raise DiscordError(f"replay file {path!r} must be inside the repo")
    try:
        return load_snapshot(full)
    except SnapshotError as exc:
        raise DiscordError(f"replay file {path!r}: {exc}") from None


class _Reader:
    """GET requests with Discord's paging, rate limits and errors handled. One per run."""

    def __init__(self, api: httpx.Client, guild_id: str, sleep: Callable[[float], None]) -> None:
        self.api = api
        self.guild_id = guild_id
        self.sleep = sleep
        self.channel_names: dict[str, str] = {}
        self._active: list[dict] | None = None

    def channel(self, channel_id: str) -> dict:
        channel = self.get(f"/channels/{channel_id}", channel_id)
        self.channel_names[channel_id] = channel.get("name", "")
        return channel

    def messages(self, channel_id: str) -> list[dict]:
        """Every message, oldest first. Pages forward with `after` and sorts by ID itself:
        Discord doesn't document the order of a page fetched with `after`."""
        found: dict[str, dict] = {}
        after = "0"
        while True:
            page = self.get(f"/channels/{channel_id}/messages", channel_id, limit=PAGE, after=after)
            for message in page:
                found[message["id"]] = message
            if len(page) < PAGE:
                break
            after = max((m["id"] for m in page), key=int)
        return sorted(found.values(), key=lambda m: int(m["id"]))

    def threads_of(self, channel_id: str) -> list[dict]:
        """The channel's public threads, active and archived, oldest first."""
        if self._active is None:
            self._active = self.get(f"/guilds/{self.guild_id}/threads/active", None)["threads"]
        threads = {t["id"]: t for t in self._active if t.get("parent_id") == channel_id}
        before: str | None = None
        while True:
            params: dict[str, Any] = {"limit": PAGE} | ({"before": before} if before else {})
            page = self.get(f"/channels/{channel_id}/threads/archived/public", channel_id, **params)
            for thread in page["threads"]:
                threads[thread["id"]] = thread
            if not page.get("has_more") or not page["threads"]:
                break
            before = page["threads"][-1]["thread_metadata"]["archive_timestamp"]
        for thread in threads.values():
            self.channel_names[thread["id"]] = thread.get("name", "")
        return sorted(
            (t for t in threads.values() if t.get("type") in READABLE_THREADS),
            key=lambda t: int(t["id"]),
        )

    def get(self, path: str, channel_id: str | None, **params: Any) -> Any:
        failures = 0
        while True:
            try:
                response = self.api.get(path, params=params or None)
            except httpx.TransportError as exc:
                failures += 1
                if failures > 3:
                    raise DiscordError(f"Discord can't be reached ({type(exc).__name__})") from None
                self.sleep(2.0 ** (failures - 1))
                continue
            if response.status_code == 429:
                wait = _retry_after(response)
                failures += 1
                if wait > _MAX_WAIT or failures > 5:
                    raise DiscordError(f"Discord rate limit: asked to wait {wait:.0f} s")
                log.info("Discord rate limit; waiting", extra={"seconds": wait})
                self.sleep(wait)
                continue
            if response.status_code >= 500:
                failures += 1
                if failures > 3:
                    raise DiscordError(f"Discord server error {response.status_code}")
                self.sleep(2.0 ** (failures - 1))
                continue
            if response.is_success:
                return response.json()
            raise _refused(response, channel_id)


def _retry_after(response: httpx.Response) -> float:
    try:
        return float(response.json().get("retry_after"))
    except (ValueError, TypeError, AttributeError):
        try:
            return float(response.headers.get("Retry-After", "1"))
        except ValueError:
            return 1.0


def _refused(response: httpx.Response, channel_id: str | None) -> DiscordError:
    try:
        code = response.json().get("code")
    except ValueError:
        code = None
    where = f"channel {channel_id}" if channel_id else f"server activity ({response.url.path})"
    if response.status_code == 401:
        return DiscordError("Discord refused the bot token (401); check DISCORD_BOT_TOKEN")
    if response.status_code == 403:
        return DiscordError(
            f"the bot can't read {where} (403, code {code}): it needs View Channels and "
            "Read Message History there"
        )
    if response.status_code == 404:
        return DiscordError(
            f"Discord doesn't know {where} (404, code {code}): fix the ID or take it off the list"
        )
    return DiscordError(
        f"Discord refused a request for {where} ({response.status_code}, code {code})"
    )


# Building documents


def _document(
    *,
    external_id: str,
    title: str,
    link: str,
    messages: list[dict],
    names: dict[str, str],
    sensitivity: Sensitivity | None,
    fallback_time: datetime,
) -> SourceItem | None:
    lines, times = [], []
    for message in messages:
        line = _line(message, names)
        if line:
            lines.append(line)
            times.append(_parse_time(message.get("edited_timestamp") or message["timestamp"]))
    if not lines:
        return None
    return SourceItem(
        external_id=external_id,
        title=title,
        text="\n".join(lines),
        updated_at=max(times, default=fallback_time),
        link=link,
        sensitivity=sensitivity,
    )


_USER = re.compile(r"<@!?(\d+)>")
_ROLE = re.compile(r"<@&\d+>")
_CHANNEL = re.compile(r"<#(\d+)>")
_EMOJI = re.compile(r"<a?:(\w+):\d+>")
_TIMESTAMP = re.compile(r"<t:(-?\d+)(?::[tTdDfFR])?>")


def _line(message: dict, names: dict[str, str]) -> str | None:
    if message.get("type") not in CONTENT_TYPES:
        return None
    people = {u["id"]: _display_name(u) for u in message.get("mentions", [])}
    text = message.get("content") or ""
    text = _USER.sub(lambda m: f"@{people.get(m.group(1), 'someone')}", text)
    text = _ROLE.sub("@role", text)
    text = _CHANNEL.sub(lambda m: f"#{names.get(m.group(1)) or 'a channel'}", text)
    text = _EMOJI.sub(lambda m: f":{m.group(1)}:", text)
    text = _TIMESTAMP.sub(lambda m: _unix(int(m.group(1))), text)
    files = [f"[attachment: {a.get('filename', 'file')}]" for a in message.get("attachments", [])]
    body = " ".join(part for part in [text.strip(), *files] if part)
    if not body:
        return None
    when = _parse_time(message["timestamp"]).strftime("%Y-%m-%d %H:%M")
    return f"[{when}] {_display_name(message.get('author') or {})}: {body}"


def _display_name(user: dict) -> str:
    return user.get("global_name") or user.get("username") or "someone"


def _unix(seconds: int) -> str:
    try:
        return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%d %H:%M UTC")
    except (OverflowError, OSError, ValueError):
        return "a date"


def _parse_time(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp).astimezone(UTC)


def _thread_key(thread: dict, starter: dict | None) -> str:
    """What must change before a thread is worth re-reading (see the module docstring)."""
    meta = thread.get("thread_metadata", {})
    parts = [
        thread.get("name", ""),
        str(thread.get("message_count")),
        str(thread.get("last_message_id")),
        str(meta.get("archive_timestamp")),
        _sha(json.dumps(starter, sort_keys=True)) if starter else "",
    ]
    return _sha("\x1f".join(parts))


def _digest(item: SourceItem) -> str:
    sensitivity = item.sensitivity.value if item.sensitivity else ""
    return _sha(
        "\x1f".join([item.title, item.text, item.link, item.updated_at.isoformat(), sensitivity])
    )


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _read_cursor(cursor: str | None) -> dict[str, Any]:
    empty: dict[str, Any] = {"docs": {}, "threads": {}}
    if not cursor:
        return empty
    try:
        data = json.loads(cursor)
    except ValueError:
        return empty
    if not isinstance(data, dict) or data.get("v") != _CURSOR_VERSION:
        return empty
    docs, threads = data.get("docs"), data.get("threads")
    if not isinstance(docs, dict) or not isinstance(threads, dict):
        return empty
    return {"docs": docs, "threads": threads}


# Command line


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Discord connector tools (card M4-09).")
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("record", help="save what a Discord source can read")
    record.add_argument("--source", required=True, help="name of a registered Discord source")
    record.add_argument("--out", required=True, help="snapshot file; merged into if it exists")
    connect_cmd = commands.add_parser(
        "connect", help="point a Discord source at a live server, finding its channels by name"
    )
    connect_cmd.add_argument("--source", required=True, help="name of a registered Discord source")
    connect_cmd.add_argument("--guild", required=True, help="the server ID")
    populate = commands.add_parser(
        "populate", help="post the demo conversations into an empty server, with a seeder bot"
    )
    populate.add_argument("--guild", required=True, help="the server ID")
    populate.add_argument(
        "--snapshot",
        default=str(REPO_ROOT / "seed" / "discord" / "demo-server.json"),
        help="snapshot to post (default: the saved demo server)",
    )
    args = parser.parse_args(argv)
    if args.command == "populate":
        from app.modules.sources.connectors.discord_populate import populate_command

        return populate_command(args.guild, Path(args.snapshot))
    if args.command == "connect":
        return _connect_command(args.source, args.guild)
    return _record_command(args.source, Path(args.out))


def _discord_source(db: Any, name: str) -> Any:
    from sqlalchemy import select

    from app.modules.sources.models import Source
    from app.shared.types import SourceType

    source = db.scalar(select(Source).where(Source.name == name))
    if source is None or source.source_type != SourceType.DISCORD:
        print(f"{name}: no Discord source with that name")
        return None
    return source


def _record_command(name: str, out: Path) -> int:
    from sqlalchemy.orm import Session

    from app.db import get_engine

    with Session(get_engine()) as db:
        source = _discord_source(db, name)
        if source is None:
            return 1
        config = dict(source.config)
    try:
        snapshot = DiscordConnector.from_config(config).record()
    except ConnectorError as exc:
        print(f"{name}: {exc}")
        return 1
    if out.exists():
        try:
            snapshot = merge_snapshots(load_snapshot(out), snapshot)
        except SnapshotError as exc:
            print(f"{name}: can't merge into {out}: {exc}. Record into a new file instead.")
            return 1
    out.write_text(json.dumps(snapshot.to_json(), indent=2, ensure_ascii=False) + "\n")
    print(f"{name}: saved {len(snapshot.channels)} channels and threads to {out}")
    return 0


def _connect_command(name: str, guild_id: str) -> int:
    from sqlalchemy.orm import Session

    from app.db import get_engine

    settings = get_settings()
    if not settings.discord_bot_token:
        print("DISCORD_BOT_TOKEN is not set (see docs/discord-setup.md)")
        return 1
    token = settings.discord_bot_token
    with Session(get_engine()) as db:
        source = _discord_source(db, name)
        if source is None:
            return 1
        try:
            config = connect(
                dict(source.config), guild_id, lambda: _http(settings.discord_api_base, token)
            )
        except ConnectorError as exc:
            print(f"{name}: {exc}")
            return 1
        source.config = config  # a whole new dict, so the change is saved
        db.commit()
    print(f"{name}: now reads server {guild_id} live:")
    for channel_id, rule in config["channels"].items():
        print(f"  {channel_id}  {rule.get('sensitivity') or '(source default)'}")
    print(f"Ingest it now with: python -m app.modules.sources.cli --source {name}")
    return 0


def merge_snapshots(old: Snapshot, new: Snapshot) -> Snapshot:
    """`old` with `new`'s channels and messages added or replaced (same server only)."""
    if old.guild["id"] != new.guild["id"]:
        raise SnapshotError("the two snapshots are from different servers")
    return Snapshot(
        guild=old.guild | {k: v for k, v in new.guild.items() if v},
        channels=old.channels | new.channels,
        messages=old.messages | new.messages,
        recorded_at=new.recorded_at,
        source=new.source,
    )


if __name__ == "__main__":
    raise SystemExit(main())
