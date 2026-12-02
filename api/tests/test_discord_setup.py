"""Card M4-09: setting up a live demo server. `discord populate` posts the demo conversations
into an empty server; `discord connect` points a source at that server. Discord is never called:
populate writes to FakeDiscord below, which keeps what it is sent as Discord API v10 objects, and
the connector reads the result back through the snapshot replay, as it would read Discord.
"""

import json
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from email.parser import BytesParser
from email.policy import default as email_policy
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import db as app_db
from app.config import Settings
from app.modules.sources import pipeline
from app.modules.sources.connectors import discord as discord_module
from app.modules.sources.connectors import discord_populate as populate_module
from app.modules.sources.connectors.discord import (
    USER_AGENT,
    ChannelRule,
    DiscordConnector,
    DiscordError,
    connect,
)
from app.modules.sources.connectors.discord_populate import (
    POPULATE_PERMISSIONS,
    WEBHOOK_NAME,
    PopulateError,
    populate,
)
from app.modules.sources.connectors.discord_snapshot import (
    DISCORD_EPOCH_MS,
    Snapshot,
    load_snapshot,
    replay_transport,
)
from app.modules.sources.models import Chunk, Source
from app.modules.sources.seed import SOURCES, read_inventory, seed
from app.shared.types import Sensitivity, SourceType

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO = REPO_ROOT / "seed" / "discord" / "demo-server.json"
DOCS = REPO_ROOT / "docs" / "discord-setup.md"
API = "/api/v10"


class FakeDiscord:
    """The part of Discord's REST API populate and connect use, kept in memory. Webhook
    messages look as Discord shows them: the author is the name the webhook posted under."""

    def __init__(self, *, community: bool = True) -> None:
        self.guild = {"id": "1400000000000000001", "name": "Capybara Labs demo"}
        self.community = community
        self.channels: dict[str, dict] = {}
        self.messages: dict[str, list[dict]] = {}
        self.webhooks: dict[str, dict] = {}
        self.posted: list[dict] = []  # every webhook payload
        self.requests: list[tuple[str, str]] = []
        self.refuse_private_webhooks = False
        self.rate_limit_next_post = False
        self.fail_post_number: int | None = None
        self._clock = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
        self._seq = 0

    # State helpers

    def snowflake(self) -> tuple[str, str]:
        self._seq += 1
        self._clock += timedelta(seconds=1)
        ms = int(self._clock.timestamp() * 1000) - DISCORD_EPOCH_MS
        return str((ms << 22) + self._seq), self._clock.isoformat()

    def add_channel(self, name: str, type_: int, parent_id: str | None = None) -> dict:
        channel_id, _ = self.snowflake()
        channel = {
            "id": channel_id,
            "type": type_,
            "guild_id": self.guild["id"],
            "name": name,
            "parent_id": parent_id,
            "position": len(self.channels),
        }
        self.channels[channel_id] = channel
        self.messages.setdefault(channel_id, [])
        return channel

    def add_message(self, channel_id: str, author: dict, content: str, **extra) -> dict:
        message_id, stamp = self.snowflake()
        message = {
            "id": message_id,
            "type": 0,
            "channel_id": channel_id,
            "author": author,
            "content": content,
            "timestamp": stamp,
            "edited_timestamp": None,
            "mentions": [],
            "mention_roles": [],
            "attachments": [],
            "embeds": [],
            "pinned": False,
            "flags": 0,
        } | extra
        self.messages.setdefault(channel_id, []).append(message)
        channel = self.channels[channel_id]
        channel["last_message_id"] = message_id
        if "thread_metadata" in channel:
            channel["message_count"] = channel.get("message_count", 0) + 1
            channel["thread_metadata"]["archived"] = False  # posting unarchives
        return message

    def named(self, name: str) -> dict:
        [channel] = [c for c in self.channels.values() if c["name"] == name]
        return channel

    def snapshot(self) -> Snapshot:
        return Snapshot(guild=dict(self.guild), channels=self.channels, messages=self.messages)

    def client(self) -> httpx.Client:
        return httpx.Client(
            base_url="https://discord.com" + API,
            headers={"Authorization": "Bot seeder", "User-Agent": USER_AGENT},
            transport=httpx.MockTransport(self.handle),
        )

    # The API

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix(API).strip("/")
        self.requests.append((request.method, path))
        params = dict(request.url.params)
        parts = path.split("/")
        match request.method, parts:
            case "GET", ["guilds", _]:
                features = ["COMMUNITY"] if self.community else []
                return httpx.Response(200, json=self.guild | {"features": features})
            case "GET", ["guilds", guild_id, "channels"]:
                if guild_id != self.guild["id"]:
                    return error(404, 10004, "Unknown Guild")
                rooms = [c for c in self.channels.values() if "thread_metadata" not in c]
                return httpx.Response(200, json=rooms)
            case "POST", ["guilds", _, "channels"]:
                body = json.loads(request.content)
                if body["type"] in (5, 15) and not self.community:
                    return error(400, 50035, "Invalid Form Body")
                channel = self.add_channel(body["name"], body["type"], body.get("parent_id"))
                channel["topic"] = body.get("topic")
                return httpx.Response(201, json=channel)
            case "GET", ["guilds", _, "threads", "active"]:
                active = [
                    c
                    for c in self.channels.values()
                    if "thread_metadata" in c and not c["thread_metadata"]["archived"]
                ]
                return httpx.Response(200, json={"threads": active, "members": []})
            case "GET", ["channels", channel_id]:
                return httpx.Response(200, json=self.channels[channel_id])
            case "GET", ["channels", channel_id, "messages"]:
                newest = sorted(self.messages[channel_id], key=lambda m: -int(m["id"]))
                return httpx.Response(200, json=newest[: int(params.get("limit", 50))])
            case "GET", ["channels", channel_id, "threads", "archived", "public"]:
                archived = [
                    c
                    for c in self.channels.values()
                    if c.get("parent_id") == channel_id
                    and c.get("type") == 11
                    and c["thread_metadata"]["archived"]
                ]
                return httpx.Response(200, json={"threads": archived, "has_more": False})
            case "POST", ["channels", channel_id, "webhooks"]:
                hook_id, _ = self.snowflake()
                hook = {"id": hook_id, "token": f"tok{hook_id}", "channel_id": channel_id}
                self.webhooks[hook_id] = hook | {"name": json.loads(request.content)["name"]}
                return httpx.Response(200, json=hook)
            case "DELETE", ["webhooks", hook_id]:
                del self.webhooks[hook_id]
                return httpx.Response(204)
            case "POST", ["webhooks", hook_id, token]:
                return self._execute(request, hook_id, token, params)
            case "POST", ["channels", channel_id, "messages", message_id, "threads"]:
                parent = self.channels[channel_id]
                thread = self._thread(
                    channel_id, json.loads(request.content)["name"], 11, message_id
                )
                if parent["type"] == 5:
                    thread["type"] = 10
                self.add_message(thread["id"], {"id": "0", "username": "system"}, "", type=21)
                return httpx.Response(201, json=thread)
            case "POST", ["channels", channel_id, "threads"]:
                body = json.loads(request.content)
                thread = self._thread(channel_id, body["name"], body["type"])
                if body["type"] == 11:  # Discord says "started a thread" in the channel
                    bot = {"id": "1", "username": "Capybara Seeder", "bot": True}
                    self.add_message(channel_id, bot, body["name"], type=18)
                return httpx.Response(201, json=thread)
            case "PATCH", ["channels", channel_id]:
                body = json.loads(request.content)
                self.channels[channel_id]["thread_metadata"]["archived"] = body["archived"]
                return httpx.Response(200, json=self.channels[channel_id])
        return error(404, 0, f"no fake route for {request.method} {path}")

    def _thread(self, parent_id: str, name: str, type_: int, thread_id: str | None = None):
        new_id, stamp = self.snowflake()
        thread = {
            "id": thread_id or new_id,
            "type": type_,
            "guild_id": self.guild["id"],
            "parent_id": parent_id,
            "owner_id": "1",
            "name": name,
            "message_count": 0,
            "thread_metadata": {
                "archived": False,
                "archive_timestamp": stamp,
                "auto_archive_duration": 4320,
                "locked": False,
            },
        }
        self.channels[thread["id"]] = thread
        self.messages.setdefault(thread["id"], [])
        return thread

    def _execute(self, request: httpx.Request, hook_id: str, token: str, params: dict):
        hook = self.webhooks.get(hook_id)
        if hook is None or hook["token"] != token:
            return error(401, 50027, "Invalid Webhook Token")
        if self.rate_limit_next_post:
            self.rate_limit_next_post = False
            return httpx.Response(429, json={"message": "rate limited", "retry_after": 0.25})
        if self.fail_post_number is not None and len(self.posted) + 1 == self.fail_post_number:
            return error(500, 0, "Internal Server Error")
        payload, files = parse_body(request)
        room = self.channels[hook["channel_id"]]
        if payload.get("thread_name"):
            assert room["type"] == 15, "thread_name is only for forum channels"
            target = self._thread(room["id"], payload["thread_name"], 11)
        elif params.get("thread_id"):
            target = self.channels[params["thread_id"]]
            assert target["parent_id"] == room["id"], "a webhook posts in its own channel"
            if target["type"] == 12 and self.refuse_private_webhooks:
                return error(403, 50001, "Missing Access")
        else:
            assert room["type"] != 15, "a forum message needs thread_name or thread_id"
            target = room
        self.posted.append(payload)
        author = {"id": hook_id, "username": payload["username"], "bot": True, "avatar": None}
        attachments = [{"id": str(i), "filename": name} for i, name in enumerate(files)]
        message = self.add_message(
            target["id"], author, payload.get("content", ""), webhook_id=hook_id
        )
        message["attachments"] = attachments
        if payload.get("thread_name"):  # a forum post's first message has the post's ID
            message["id"] = target["id"]
        return httpx.Response(200, json=message)


def error(status: int, code: int, message: str) -> httpx.Response:
    return httpx.Response(status, json={"message": message, "code": code})


def parse_body(request: httpx.Request) -> tuple[dict, list[str]]:
    kind = request.headers.get("content-type", "")
    if kind.startswith("application/json"):
        return json.loads(request.content), []
    message = BytesParser(policy=email_policy).parsebytes(
        b"Content-Type: " + kind.encode() + b"\r\n\r\n" + request.content
    )
    payload, files = {}, []
    for part in message.iter_parts():
        if part.get_param("name", header="content-disposition") == "payload_json":
            payload = json.loads(part.get_content())
        else:
            files.append(part.get_filename())
    return payload, files


def run_populate(fake: FakeDiscord, snapshot: Snapshot | None = None, **kwargs):
    return populate(
        snapshot or load_snapshot(DEMO),
        fake.guild["id"],
        fake.client,
        sleep=kwargs.pop("sleep", lambda seconds: None),
        say=lambda line: None,
        **kwargs,
    )


def conversations(snapshot: Snapshot) -> dict[str, list[str]]:
    """What the connector makes of every channel in a server, without dates and IDs: thread
    documents by title, day documents joined per channel."""

    def client() -> httpx.Client:
        return httpx.Client(
            base_url="https://discord.com" + API,
            headers={"Authorization": "Bot reader", "User-Agent": USER_AGENT},
            transport=replay_transport(snapshot),
        )

    rooms = {
        c["id"]: ChannelRule(None) for c in snapshot.channels.values() if c["type"] in (0, 5, 15)
    }
    found: dict[str, list[str]] = defaultdict(list)
    for item in DiscordConnector(snapshot.guild["id"], rooms, client).fetch(None):
        title = re.sub(r" on \d{4}-\d{2}-\d{2}$", "", item.title)
        found[title] += [re.sub(r"^\[[^]]+\] ", "", line) for line in item.text.splitlines()]
    return dict(found)


def postable_messages(snapshot: Snapshot) -> int:
    return sum(m["type"] in (0, 19) for ms in snapshot.messages.values() for m in ms)


# populate


def test_populate_recreates_the_demo_server_as_the_connector_reads_it():
    fake = FakeDiscord()
    demo = load_snapshot(DEMO)
    report = run_populate(fake)

    assert conversations(fake.snapshot()) == conversations(demo)
    assert report.messages == postable_messages(demo)
    assert report.threads == 13
    assert report.by_hand == []
    assert "category Engineering" in report.created and "#eng-incidents" in report.created


def test_populate_keeps_the_threads_the_connector_must_skip_or_find_archived():
    fake = FakeDiscord()
    run_populate(fake)
    private = fake.named("contractor rates")
    assert private["type"] == 12 and private["parent_id"] == fake.named("eng-payments")["id"]
    [secret] = fake.messages[private["id"]]
    assert "CANARY-NEVER-INGESTED-02-SKUNK" in secret["content"]
    assert fake.named("Q4 vendor payments hold: daily status")["thread_metadata"]["archived"]
    assert fake.named("eng-incidents")["type"] == 15
    assert fake.named("fin-announcements")["type"] == 5
    assert fake.named("eng-payments")["parent_id"] == fake.named("Engineering")["id"]
    assert fake.named("eng-payments").get("topic") == "Payments services and the ERP export"


def test_populate_posts_as_each_author_pings_nobody_and_removes_its_webhooks():
    fake = FakeDiscord()
    run_populate(fake)
    authors = {p["username"] for p in fake.posted}
    assert {"Omar Haddad", "Maya Chen", "Fiona Walsh", "Capybara Labs"} <= authors
    assert all(p["allowed_mentions"] == {"parse": []} for p in fake.posted)
    assert not any("<@" in p.get("content", "") for p in fake.posted)
    assert fake.webhooks == {}
    assert ("POST", f"guilds/{fake.guild['id']}/channels") in fake.requests


def test_populate_uses_channels_that_already_exist_and_creates_the_rest():
    fake = FakeDiscord()
    mine = fake.add_channel("Engineering", 4)
    general = fake.add_channel("eng-general", 0)  # made by hand, outside the category
    report = run_populate(fake)
    assert "category Engineering" not in report.created and "#eng-general" not in report.created
    assert [c["id"] for c in fake.channels.values() if c["name"] == "eng-general"] == [
        general["id"]
    ]
    assert fake.named("eng-general")["parent_id"] is None  # left where it was put
    assert fake.named("eng-payments")["parent_id"] == mine["id"]
    demo = load_snapshot(DEMO)
    [demo_general] = [c for c in demo.channels.values() if c["name"] == "eng-general"]
    in_general = [m for m in demo.messages[demo_general["id"]] if m["type"] in (0, 19)]
    assert len(fake.messages[general["id"]]) == len(in_general)  # thread starters included


def test_a_category_and_a_voice_channel_may_share_a_name():
    fake = FakeDiscord()
    voice = fake.add_channel("Voice Channels", 4)
    fake.add_channel("General", 2, voice["id"])  # Discord's default voice channel
    report = run_populate(fake)
    assert "category General" in report.created
    assert fake.named("random")["parent_id"] == next(
        c["id"] for c in fake.channels.values() if c["name"] == "General" and c["type"] == 4
    )


def test_populate_refuses_a_channel_that_already_has_messages_and_changes_nothing():
    fake = FakeDiscord()
    room = fake.add_channel("eng-general", 0)
    fake.add_message(room["id"], {"id": "9", "username": "someone"}, "hello")
    with pytest.raises(PopulateError, match="#eng-general already has messages"):
        run_populate(fake)
    assert not [r for r in fake.requests if r[0] != "GET"]


def test_populate_refuses_a_channel_of_the_wrong_kind():
    fake = FakeDiscord()
    fake.add_channel("eng-incidents", 0)
    with pytest.raises(PopulateError, match="text channel, but the demo needs a forum channel"):
        run_populate(fake)
    assert not [r for r in fake.requests if r[0] != "GET"]


def test_populate_asks_for_community_before_creating_anything():
    fake = FakeDiscord(community=False)
    with pytest.raises(PopulateError, match="Enable Community") as raised:
        run_populate(fake)
    assert "#eng-incidents" in str(raised.value) and "#fin-announcements" in str(raised.value)
    assert not [r for r in fake.requests if r[0] != "GET"]


def test_populate_names_a_server_the_bot_is_not_in():
    fake = FakeDiscord()
    with pytest.raises(PopulateError, match="seeder bot is in it"):
        populate(load_snapshot(DEMO), "1399999999999999999", fake.client, say=lambda s: None)


def test_a_refused_private_thread_message_is_left_to_post_by_hand():
    fake = FakeDiscord()
    fake.refuse_private_webhooks = True
    report = run_populate(fake)
    [note] = report.by_hand
    assert "#eng-payments › contractor rates" in note and "Maya Chen" in note
    assert report.messages == postable_messages(load_snapshot(DEMO)) - 1


def test_populate_waits_out_a_rate_limit_and_posts_once():
    fake = FakeDiscord()
    fake.rate_limit_next_post = True
    sleeps: list[float] = []
    report = run_populate(fake, sleep=sleeps.append)
    assert 0.25 in sleeps
    assert len(fake.posted) == report.messages == postable_messages(load_snapshot(DEMO))


def test_a_failed_post_stops_the_run_says_how_far_it_got_and_removes_the_webhooks():
    fake = FakeDiscord()
    fake.fail_post_number = 5  # never retried: the message might have gone through
    with pytest.raises(PopulateError, match="posting 4 messages. To start again"):
        run_populate(fake)
    assert fake.webhooks == {}


def test_populate_command_refuses_the_connectors_read_only_bot(monkeypatch, capsys):
    monkeypatch.setattr(populate_module, "get_settings", lambda: Settings(discord_bot_token="r"))
    monkeypatch.setenv("DISCORD_POPULATE_TOKEN", "r")
    assert populate_module.populate_command("1400000000000000001", DEMO) == 1
    assert "read-only bot" in capsys.readouterr().out


def test_the_setup_guide_invites_the_seeder_with_exactly_populates_permissions():
    assert f"permissions={POPULATE_PERMISSIONS}&" in DOCS.read_text()
    assert WEBHOOK_NAME in DOCS.read_text()


# connect


def populated() -> FakeDiscord:
    fake = FakeDiscord()
    run_populate(fake)
    return fake


def live_client(snapshot: Snapshot, transport: httpx.BaseTransport | None = None):
    def client() -> httpx.Client:
        return httpx.Client(
            base_url="https://discord.com" + API,
            headers={"Authorization": "Bot reader", "User-Agent": USER_AGENT},
            transport=transport or replay_transport(snapshot),
        )

    return client


def seed_config(department: str) -> dict:
    [spec] = [s for s in SOURCES if s.name == f"{department}-discord"]
    return json.loads(json.dumps(spec.config))


def test_connect_finds_the_sources_channels_by_name_on_the_live_server():
    fake = populated()
    config = connect(seed_config("engineering"), fake.guild["id"], live_client(fake.snapshot()))
    assert "replay" not in config
    assert config["guild_id"] == fake.guild["id"]
    assert config["channels"] == {
        fake.named("eng-general")["id"]: {"sensitivity": "public"},
        fake.named("eng-payments")["id"]: {"sensitivity": "internal"},
        fake.named("eng-incidents")["id"]: {"sensitivity": "restricted"},
    }


def test_connect_names_missing_and_doubled_channels():
    fake = FakeDiscord()
    fake.add_channel("eng-general", 0)
    fake.add_channel("eng-payments", 0)
    fake.add_channel("eng-payments", 0)
    with pytest.raises(DiscordError, match="no text, announcement or forum channel named #eng-inc"):
        connect(seed_config("engineering"), fake.guild["id"], live_client(fake.snapshot()))
    fake.add_channel("eng-incidents", 15)
    with pytest.raises(DiscordError, match="more than one channel named #eng-payments"):
        connect(seed_config("engineering"), fake.guild["id"], live_client(fake.snapshot()))


def test_connect_checks_the_bot_can_read_every_channel():
    fake = populated()
    blocked = fake.named("eng-payments")["id"]
    replay = replay_transport(fake.snapshot())

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/channels/{blocked}/messages"):
            return error(403, 50001, "Missing Access")
        return replay.handle_request(request)

    transport = httpx.MockTransport(handle)
    with pytest.raises(DiscordError, match=f"can't read channel {blocked}"):
        connect(
            seed_config("engineering"), fake.guild["id"], live_client(fake.snapshot(), transport)
        )


def test_connect_names_a_server_the_bot_is_not_in():
    fake = populated()
    with pytest.raises(DiscordError, match="is the bot in it"):
        connect(seed_config("finance"), "1399999999999999999", live_client(fake.snapshot()))


def test_connect_then_ingest_puts_the_live_canaries_in_their_own_pools(
    db: Session, monkeypatch, tmp_path, capsys
):
    fake = populated()
    live = fake.snapshot()

    def http(base_url: str, token: str, snapshot: Snapshot | None = None) -> httpx.Client:
        return live_client(snapshot or live)()

    monkeypatch.setattr(discord_module, "_http", http)
    monkeypatch.setattr(discord_module, "get_settings", lambda: Settings(discord_bot_token="r"))
    monkeypatch.setattr(app_db, "get_engine", lambda: db.connection())
    seed(db)
    for name in ("engineering-discord", "finance-discord"):
        assert discord_module.main(["connect", "--source", name, "--guild", fake.guild["id"]]) == 0
    assert "python -m app.modules.sources.cli --source finance-discord" in capsys.readouterr().out

    result = seed(db)  # running the seed again leaves connected sources alone
    assert result.sources_updated == 0
    sources = db.scalars(select(Source).where(Source.source_type == SourceType.DISCORD)).all()
    assert all("replay" not in s.config for s in sources)

    for source in sources:
        pipeline.ingest_source(db, source, pipeline.connector_for(source))
    for canary in [c for c in read_inventory() if c.source_type == SourceType.DISCORD]:
        pools = db.execute(
            select(Chunk.department_id, Chunk.sensitivity).where(Chunk.text.contains(canary.canary))
        ).all()
        assert set(pools) == {(canary.department, canary.sensitivity)}, canary.canary
    for never in ("CANARY-NEVER-INGESTED-01-GECKO", "CANARY-NEVER-INGESTED-02-SKUNK"):
        assert db.scalar(select(Chunk.id).where(Chunk.text.contains(never))) is None

    # A recording of the live server goes in a new file: the old one is another server's.
    other = tmp_path / "demo-server.json"
    other.write_text(DEMO.read_text())
    record = ["record", "--source", "engineering-discord", "--out"]
    assert discord_module.main([*record, str(other)]) == 1
    assert "Record into a new file" in capsys.readouterr().out
    fresh = tmp_path / "recording.json"
    assert discord_module.main([*record, str(fresh)]) == 0
    assert load_snapshot(fresh).guild["id"] == fake.guild["id"]


def test_a_connected_source_keeps_its_rules_and_other_settings():
    fake = populated()
    config = seed_config("finance") | {"note": "kept"}
    general = next(iter(config["channels"]))
    config["channels"][general] = {}  # no sensitivity: the source default applies
    result = connect(config, fake.guild["id"], live_client(fake.snapshot()))
    assert result["note"] == "kept"
    assert result["channels"][fake.named("fin-announcements")["id"]] == {}
    assert {r.get("sensitivity") for r in result["channels"].values()} == {
        None,
        Sensitivity.INTERNAL.value,
        Sensitivity.RESTRICTED.value,
    }
