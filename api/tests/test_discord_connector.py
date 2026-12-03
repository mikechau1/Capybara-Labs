"""Card M4-09: the Discord connector. Discord is never called: every test replays a snapshot
(api/tests/fixtures/discord/, seed/discord/) through the same HTTP code the live connector uses.
The last tests run the demo server through the ingestion pipeline on the test database.
"""

import copy
import json
import logging
import re
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import db as app_db
from app.modules.sources import pipeline
from app.modules.sources.connectors import discord as discord_module
from app.modules.sources.connectors.discord import (
    USER_AGENT,
    ChannelRule,
    DiscordConnector,
    DiscordError,
    merge_snapshots,
)
from app.modules.sources.connectors.discord_snapshot import (
    PUBLIC_THREAD,
    ReplayLog,
    Snapshot,
    SnapshotError,
    load_snapshot,
    parse_snapshot,
    replay_transport,
)
from app.modules.sources.models import Chunk, Document, Source
from app.modules.sources.seed import read_inventory, seed
from app.shared.types import Sensitivity, SourceType

API_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = API_ROOT.parent
DEMO = REPO_ROOT / "seed" / "discord" / "demo-server.json"
EDGE = API_ROOT / "tests" / "fixtures" / "discord" / "edge-cases.json"
DISCORD_EPOCH_MS = 1420070400000


def named(snapshot: Snapshot, name: str) -> dict:
    [channel] = [c for c in snapshot.channels.values() if c["name"] == name]
    return channel


def connector(
    snapshot: Snapshot,
    channels: dict[str, Sensitivity | None],
    *,
    log: ReplayLog | None = None,
    transport: httpx.BaseTransport | None = None,
    sleeps: list[float] | None = None,
    token: str = "test",
) -> DiscordConnector:
    """A connector reading `snapshot` through the replay, as it would read Discord."""

    def client() -> httpx.Client:
        return httpx.Client(
            base_url="https://discord.com/api/v10",
            headers={"Authorization": f"Bot {token}", "User-Agent": USER_AGENT},
            transport=transport or replay_transport(snapshot, log),
        )

    rules = {cid: ChannelRule(label) for cid, label in channels.items()}
    record = sleeps.append if sleeps is not None else (lambda seconds: None)
    return DiscordConnector(snapshot.guild["id"], rules, client, sleep=record)


def edge_connector(**kwargs) -> tuple[DiscordConnector, Snapshot]:
    snapshot = load_snapshot(EDGE)
    channels = {
        named(snapshot, "text")["id"]: Sensitivity.INTERNAL,
        named(snapshot, "forum")["id"]: None,
    }
    return connector(snapshot, channels, **kwargs), snapshot


def items_by_title(conn: DiscordConnector, cursor: str | None = None) -> dict:
    return {item.title: item for item in conn.fetch(cursor)}


def add_message(data: dict, channel_name: str, content: str, when: datetime) -> dict:
    """Post a message into a snapshot (as JSON), keeping thread counters as Discord would."""
    [channel] = [c for c in data["channels"] if c["name"] == channel_name]
    ms = int(when.timestamp() * 1000) - DISCORD_EPOCH_MS
    message = {
        "id": str(ms << 22 | 4095),
        "type": 0,
        "channel_id": channel["id"],
        "author": {"id": "1", "username": "new.person", "global_name": "New Person"},
        "content": content,
        "timestamp": when.isoformat(),
        "edited_timestamp": None,
        "mentions": [],
        "attachments": [],
    }
    data["messages"][channel["id"]].append(message)
    channel["last_message_id"] = message["id"]
    if "message_count" in channel:
        channel["message_count"] += 1
    return message


# Documents


def test_threads_forum_posts_and_days_become_documents():
    conn, snapshot = edge_connector()
    items = items_by_title(conn)
    assert set(items) == {
        "#text on 2026-11-10",
        "#text on 2026-11-11",
        "#text: Active thread",
        "#text: Archived 0",
        "#text: Archived 1",
        "#text: Archived 2",
        "#forum: Forum post",
    }
    guild, text_id = snapshot.guild["id"], named(snapshot, "text")["id"]
    thread = items["#text: Active thread"]
    assert thread.external_id == f"thread:{named(snapshot, 'Active thread')['id']}"
    assert (
        thread.link
        == f"https://discord.com/channels/{guild}/{named(snapshot, 'Active thread')['id']}"
    )
    day = items["#text on 2026-11-10"]
    assert day.external_id == f"channel:{text_id}:2026-11-10"
    first = snapshot.messages[text_id][0]["id"]
    assert day.link == f"https://discord.com/channels/{guild}/{text_id}/{first}"


def test_a_thread_started_from_a_message_holds_that_message_first():
    conn, _ = edge_connector()
    thread = items_by_title(conn)["#text: Active thread"]
    assert thread.text.splitlines() == [
        "[2026-11-11 09:00] Ana: Thread starter message.",
        "[2026-11-11 09:05] ben: Inside the active thread.",
    ]
    assert "Thread starter message." not in items_by_title(conn)["#text on 2026-11-11"].text


def test_a_forum_post_holds_its_own_message_and_replies():
    conn, _ = edge_connector()
    assert items_by_title(conn)["#forum: Forum post"].text.splitlines() == [
        "[2026-11-12 11:00] ben: The forum post's own message.",
        "[2026-11-12 11:30] Ana: A reply in the post.",
    ]


def test_messages_are_rendered_as_readable_lines():
    conn, _ = edge_connector()
    items = items_by_title(conn)
    assert items["#text on 2026-11-10"].text.splitlines() == [
        "[2026-11-10 23:50] Ana: Hi @ben, see #text and :wave: :capy:",
        "[2026-11-10 23:55] ben: [attachment: diagram.png]",
    ]
    # Empty text and system messages (a pin) are left out; bots and replies stay.
    assert items["#text on 2026-11-11"].text.splitlines() == [
        "[2026-11-11 00:05] Ana: After midnight UTC: a new day.",
        "[2026-11-11 00:07] Helper: Bot message.",
        "[2026-11-11 00:09] ben: Replying.",
    ]


def test_an_edit_counts_as_the_documents_last_change():
    conn, _ = edge_connector()
    day = items_by_title(conn)["#text on 2026-11-11"]
    assert day.updated_at.isoformat() == "2026-11-11T00:09:00+00:00"  # the reply at 00:09


def test_threads_get_their_channels_sensitivity():
    conn, _ = edge_connector()
    items = items_by_title(conn)
    assert {items[t].sensitivity for t in items if t.startswith("#text")} == {Sensitivity.INTERNAL}
    assert items["#forum: Forum post"].sensitivity is None  # no label: default, else restricted


def test_private_threads_and_unlisted_channels_never_become_documents():
    conn, _ = edge_connector()
    text = " ".join(item.text for item in conn.fetch(None))
    assert "Private thread text" not in text
    assert "Must never be fetched" not in text and "Also never fetched" not in text


def test_long_histories_are_read_page_by_page():
    snapshot = load_snapshot(EDGE)
    text = named(snapshot, "text")
    data = snapshot.to_json()
    data["messages"][text["id"]] = []
    start = datetime.fromisoformat("2026-11-20T08:00:00+00:00")
    for n in range(250):
        add_message(data, "text", f"message number {n}", start + timedelta(seconds=n))
    big = parse_snapshot(data)
    [item] = [i for i in connector(big, {text["id"]: None}).fetch(None) if "2026-11-20" in i.title]
    assert len(item.text.splitlines()) == 250


def test_a_channel_whose_messages_all_lack_text_warns_about_the_intent(caplog):
    snapshot = load_snapshot(EDGE)
    data = snapshot.to_json()
    text_id = named(snapshot, "text")["id"]
    for message in data["messages"][text_id]:
        message["content"], message["attachments"] = "", []
    with caplog.at_level(logging.WARNING):
        list(connector(parse_snapshot(data), {text_id: None}).fetch(None))
    assert "Message Content intent" in caplog.text


# The allow list


def test_a_channel_not_on_the_allow_list_is_never_fetched():
    log = ReplayLog()
    conn, snapshot = edge_connector(log=log)
    list(conn.fetch(None))
    conn.current_ids()

    allowed = {named(snapshot, "text")["id"], named(snapshot, "forum")["id"]}
    readable_threads = {
        c["id"]
        for c in snapshot.channels.values()
        if c.get("parent_id") in allowed and c["type"] in (10, 11)
    }
    guild = snapshot.guild["id"]
    for path in log.paths():
        parts = path.strip("/").split("/")
        assert parts[0] in ("channels", "guilds")
        if parts[0] == "guilds":
            assert parts == ["guilds", guild, "threads", "active"]
        else:
            assert parts[1] in allowed | readable_threads, path
    forbidden = {
        named(snapshot, "not-allowed")["id"],
        named(snapshot, "Thread in a channel that is not allowed")["id"],
        named(snapshot, "Private")["id"],
    }
    assert not any(cid in path for path in log.paths() for cid in forbidden)


def test_unlisted_channels_on_the_demo_server_are_never_fetched():
    log = ReplayLog()
    snapshot = load_snapshot(DEMO)
    listed = {named(snapshot, n)["id"]: None for n in ("eng-general", "eng-payments")}
    list(connector(snapshot, listed, log=log).fetch(None))
    for name in ("random", "access-approvals", "contractor rates", "fin-ap-team"):
        assert not any(named(snapshot, name)["id"] in p for p in log.paths()), name


# Cursor: only changed documents, and unchanged threads aren't re-read


def test_a_second_run_hands_over_nothing_and_skips_unchanged_threads():
    log = ReplayLog()
    conn, snapshot = edge_connector(log=log)
    list(conn.fetch(None))
    cursor = conn.next_cursor()
    log.requests.clear()

    assert list(conn.fetch(cursor)) == []
    thread_ids = {c["id"] for c in snapshot.channels.values() if c["type"] in (10, 11)}
    assert not any(p == f"/channels/{t}/messages" for p in log.paths() for t in thread_ids)
    assert conn.current_ids() == {i for i in json.loads(cursor)["docs"]}


def test_a_new_message_hands_over_only_its_thread():
    snapshot = load_snapshot(EDGE)
    data = snapshot.to_json()
    channels = {named(snapshot, "text")["id"]: None, named(snapshot, "forum")["id"]: None}
    first = connector(snapshot, channels)
    list(first.fetch(None))
    cursor = first.next_cursor()

    add_message(
        data, "Forum post", "A late reply.", datetime.fromisoformat("2026-11-13T08:00:00+00:00")
    )
    changed = connector(parse_snapshot(data), channels)

    assert [i.title for i in changed.fetch(cursor)] == ["#forum: Forum post"]


def test_deleted_and_edited_messages_are_picked_up_on_the_next_run():
    snapshot = load_snapshot(EDGE)
    data = snapshot.to_json()
    text_id = named(snapshot, "text")["id"]
    first = connector(snapshot, {text_id: None})
    list(first.fetch(None))
    cursor = first.next_cursor()

    history = data["messages"][text_id]
    history[:] = [m for m in history if m["content"] != "Bot message."]  # deleted
    edited = next(m for m in history if m["content"] == "Replying.")
    edited["content"], edited["edited_timestamp"] = "Replying, edited.", "2026-11-11T08:00:00+00:00"
    items = list(connector(parse_snapshot(data), {text_id: None}).fetch(cursor))

    assert [i.title for i in items] == ["#text on 2026-11-11"]
    assert "Bot message." not in items[0].text
    assert "Replying, edited." in items[0].text


def test_a_day_whose_messages_were_all_deleted_is_no_longer_listed():
    snapshot = load_snapshot(EDGE)
    data = snapshot.to_json()
    text_id = named(snapshot, "text")["id"]
    data["messages"][text_id] = [
        m for m in data["messages"][text_id] if not m["timestamp"].startswith("2026-11-10")
    ]
    conn = connector(parse_snapshot(data), {text_id: None})
    assert f"channel:{text_id}:2026-11-10" not in conn.current_ids()


def test_a_bad_cursor_means_everything_and_no_cursor_until_a_fetch_finishes():
    conn, _ = edge_connector()
    assert conn.next_cursor() is None
    everything = len(list(conn.fetch(None)))
    for cursor in ("", "nope", '{"v": 9}', '{"v": 1, "docs": [], "threads": {}}'):
        assert len(list(conn.fetch(cursor))) == everything
    fetching = conn.fetch(None)
    next(fetching)
    assert conn.next_cursor() is None


# Errors


def test_a_refused_token_fails_with_a_clear_message():
    conn, _ = edge_connector()
    conn._client = lambda: httpx.Client(  # no "Bot " prefix: the replay answers 401
        base_url="https://discord.com/api/v10",
        headers={"Authorization": "nope", "User-Agent": USER_AGENT},
        transport=replay_transport(load_snapshot(EDGE)),
    )
    with pytest.raises(DiscordError, match="refused the bot token"):
        list(conn.fetch(None))


@pytest.mark.parametrize(
    ("channel", "message"),
    [
        ("999999999999999999", "doesn't know channel 999999999999999999"),
        ("Private", "not a text, announcement or forum channel"),
    ],
)
def test_a_listed_channel_that_cant_be_read_fails_the_run(channel, message):
    snapshot = load_snapshot(EDGE)
    channel_id = channel if channel.isdigit() else named(snapshot, channel)["id"]
    with pytest.raises(DiscordError, match=message):
        list(connector(snapshot, {channel_id: None}).fetch(None))


def test_a_channel_from_another_server_is_refused():
    snapshot = load_snapshot(EDGE)
    data = snapshot.to_json()
    data["channels"][0]["guild_id"] = "42"
    with pytest.raises(DiscordError, match="not in server"):
        list(connector(parse_snapshot(data), {data["channels"][0]["id"]: None}).fetch(None))


def _flaky(snapshot: Snapshot, answers: list) -> httpx.MockTransport:
    """Serve `answers` first (responses, or exceptions to raise), then the replay."""
    replay = replay_transport(snapshot)

    def handle(request: httpx.Request) -> httpx.Response:
        if answers:
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return replay.handle_request(request)

    return httpx.MockTransport(handle)


def test_rate_limits_are_waited_out():
    snapshot = load_snapshot(EDGE)
    sleeps: list[float] = []
    limited = httpx.Response(
        429, json={"message": "slow down", "retry_after": 0.75, "global": False}
    )
    conn = connector(
        snapshot,
        {named(snapshot, "forum")["id"]: None},
        transport=_flaky(snapshot, [limited, limited]),
        sleeps=sleeps,
    )
    assert [i.title for i in conn.fetch(None)] == ["#forum: Forum post"]
    assert sleeps == [0.75, 0.75]


def test_a_rate_limit_longer_than_a_minute_fails_instead_of_hanging():
    snapshot = load_snapshot(EDGE)
    limited = httpx.Response(429, json={"retry_after": 3600.0}, headers={"Retry-After": "3600"})
    conn = connector(
        snapshot, {named(snapshot, "forum")["id"]: None}, transport=_flaky(snapshot, [limited])
    )
    with pytest.raises(DiscordError, match="rate limit"):
        list(conn.fetch(None))


def test_server_errors_and_dropped_connections_are_retried_then_reported():
    snapshot = load_snapshot(EDGE)
    sleeps: list[float] = []
    answers = [httpx.Response(502), httpx.ConnectError("reset")]
    conn = connector(
        snapshot,
        {named(snapshot, "forum")["id"]: None},
        transport=_flaky(snapshot, answers),
        sleeps=sleeps,
    )
    assert len(list(conn.fetch(None))) == 1
    assert sleeps == [1.0, 2.0]

    down = [httpx.Response(503)] * 10
    conn = connector(
        snapshot, {named(snapshot, "forum")["id"]: None}, transport=_flaky(snapshot, down)
    )
    with pytest.raises(DiscordError, match="server error 503"):
        list(conn.fetch(None))


def test_errors_never_quote_message_text():
    snapshot = load_snapshot(DEMO)
    data = snapshot.to_json()
    channel = next(c for c in data["channels"] if c["name"] == "fin-leadership")
    channel["guild_id"] = "42"
    with pytest.raises(DiscordError) as failure:
        list(connector(parse_snapshot(data), {channel["id"]: None}).fetch(None))
    assert "CANARY" not in str(failure.value) and "salary" not in str(failure.value)


# Config


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ({"channels": {"1": {}}}, "guild_id"),
        ({"guild_id": "1", "channels": {}}, "non-empty channels"),
        ({"guild_id": "1", "channels": {"general": {}}}, "not a channel ID"),
        ({"guild_id": "1", "channels": {"1": {"sensitivity": "secret"}}}, "unknown sensitivity"),
        ({"guild_id": "1", "channels": {"1": {}}}, "DISCORD_BOT_TOKEN is not set"),
        ({"guild_id": "1", "channels": {"1": {}}, "replay": "../../etc/passwd"}, "inside the repo"),
        (
            {
                "guild_id": "1",
                "channels": {"1": {}},
                "replay": "seed/docs/finance/public/expense-policy.md",
            },
            "replay file",
        ),
    ],
)
def test_bad_configs_are_refused_with_a_clear_message(config, message, monkeypatch):
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    with pytest.raises(DiscordError, match=message):
        DiscordConnector.from_config(config)


def test_a_live_config_sends_the_token_from_the_environment(monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("DISCORD_BOT_TOKEN", "secret-token")
    get_settings.cache_clear()
    conn = DiscordConnector.from_config({"guild_id": "1", "channels": {"2": {}}})
    with conn._client() as client:
        assert client.headers["Authorization"] == "Bot secret-token"
        assert client.headers["User-Agent"].startswith("DiscordBot (")
        assert str(client.base_url) == "https://discord.com/api/v10/"
    assert "secret-token" not in repr(get_settings())


# Recording


def test_recording_saves_only_what_the_source_may_read_and_replays_the_same():
    snapshot = load_snapshot(DEMO)
    listed = {
        named(snapshot, "eng-payments")["id"]: Sensitivity.INTERNAL,
        named(snapshot, "eng-incidents")["id"]: Sensitivity.RESTRICTED,
    }
    original = connector(snapshot, listed)
    recording = original.record()

    names = {c["name"] for c in recording.channels.values()}
    public_threads = {
        c["name"]
        for c in snapshot.channels.values()
        if c.get("parent_id") in listed and c["type"] == PUBLIC_THREAD
    }
    assert {"ENG-412: export pain.001 v03", "Staging key leak: follow-ups"} <= public_threads
    assert names == {"eng-payments", "eng-incidents"} | public_threads
    assert "contractor rates" not in names and "random" not in names
    replayed = connector(parse_snapshot(recording.to_json()), listed)
    assert [(i.external_id, i.text) for i in replayed.fetch(None)] == [
        (i.external_id, i.text) for i in original.fetch(None)
    ]


def test_recordings_merge_and_refuse_another_server():
    demo = load_snapshot(DEMO)
    eng = connector(demo, {named(demo, "eng-general")["id"]: None}).record()
    fin = connector(demo, {named(demo, "fin-leadership")["id"]: None}).record()
    merged = merge_snapshots(eng, fin)
    channels = merged.channels.values()
    rooms = {c["name"] for c in channels if "thread_metadata" not in c}
    assert rooms == {"eng-general", "fin-leadership"}
    threads = [c for c in channels if "thread_metadata" in c]
    assert threads and {c["parent_id"] for c in threads} == {named(demo, "eng-general")["id"]}
    with pytest.raises(SnapshotError):
        merge_snapshots(eng, load_snapshot(EDGE))


def test_the_record_command_writes_and_merges(db: Session, monkeypatch, tmp_path, capsys):
    seed(db)
    monkeypatch.setattr(app_db, "get_engine", lambda: db.connection())
    out = tmp_path / "recording.json"
    assert (
        discord_module.main(["record", "--source", "engineering-discord", "--out", str(out)]) == 0
    )
    assert discord_module.main(["record", "--source", "finance-discord", "--out", str(out)]) == 0
    names = {c["name"] for c in load_snapshot(out).channels.values()}
    assert {"eng-general", "fin-leadership"} <= names and "random" not in names
    assert discord_module.main(["record", "--source", "engineering-docs", "--out", str(out)]) == 1
    assert "no Discord source" in capsys.readouterr().out


# Through the pipeline (test database)


def _ingest_seeded_discord(db: Session) -> dict[str, pipeline.IngestReport]:
    seed(db)
    sources = db.scalars(select(Source).where(Source.source_type == SourceType.DISCORD)).all()
    return {s.name: pipeline.ingest_source(db, s, pipeline.connector_for(s)) for s in sources}


def test_demo_server_threads_are_searchable_with_links_back_to_discord(db: Session):
    reports = _ingest_seeded_discord(db)
    assert {name: r.added for name, r in reports.items()} == {
        "engineering-discord": 22,
        "finance-discord": 21,
    }
    threads = db.scalars(select(Document).where(Document.external_id.like("thread:%"))).all()
    assert {d.title for d in threads} == {
        "#eng-general: API v1 sunset: support questions",
        "#eng-general: Release 2026.24 checklist",
        "#eng-payments: ENG-412: export pain.001 v03",
        "#eng-payments: Cleaning up the rejected November batches",
        "#eng-payments: Removing the v03 writer after the bank upgrade",
        "#eng-incidents: Staging key leak: follow-ups",
        "#eng-incidents: Stale production accounts (ENG-423)",
        "#eng-incidents: Export run failed: outbox bucket permission on the new pool",
        "#eng-incidents: Secret scanner now blocks pushes: first week",
        "#fin-ap-team: Q4 vendor payments hold: daily status",
        "#fin-ap-team: FIN-1049: Northwind waiver in writing",
        "#fin-ap-team: FIN-1042: vendor notifications",
    }
    guild = load_snapshot(DEMO).guild["id"]
    for doc in threads:
        # Read from the saved copy, whose IDs are made up: a link to discord.com would open
        # nothing, so it uses the reserved .example domain, which the UI never offers to open.
        replayed = f"https://discord.example/channels/{guild}/{doc.external_id.split(':')[1]}"
        assert doc.link == replayed
        chunks = db.scalars(select(Chunk).where(Chunk.document_id == doc.id)).all()
        assert chunks and all(c.source_type == SourceType.DISCORD for c in chunks)
    hits = db.scalars(select(Chunk).where(Chunk.text.contains("pain.001 version 03"))).all()
    assert {c.department_id for c in hits} == {"engineering"}


def test_discord_canaries_are_searchable_only_in_their_own_pool(db: Session):
    _ingest_seeded_discord(db)
    rows = [c for c in read_inventory() if c.source_type == SourceType.DISCORD]
    assert len(rows) == 10
    for canary in rows:
        found = db.execute(
            select(Chunk.department_id, Chunk.source_type, Chunk.sensitivity, Document.external_id)
            .join(Document, Document.id == Chunk.document_id)
            .where(Chunk.text.contains(canary.canary))
        ).all()
        assert set(found) == {
            (canary.department, SourceType.DISCORD, canary.sensitivity, canary.file)
        }, canary.canary
    for never in ("CANARY-NEVER-INGESTED-01-GECKO", "CANARY-NEVER-INGESTED-02-SKUNK"):
        assert db.scalar(select(Chunk.id).where(Chunk.text.contains(never))) is None


def test_every_discord_canary_in_the_demo_server_is_in_the_inventory():
    text = DEMO.read_text()
    planted = {
        c
        for c in re.findall(r"\bCANARY-[A-Z0-9]+(?:-[A-Z0-9]+)+\b", text)
        if "NEVER-INGESTED" not in c
    }
    assert planted == {c.canary for c in read_inventory() if c.source_type == SourceType.DISCORD}


def test_a_new_message_re_ingests_only_its_thread_and_a_dropped_channel_leaves(
    db: Session, tmp_path
):
    (tmp_path / "seed/discord").mkdir(parents=True)
    replay = tmp_path / "seed/discord/demo-server.json"
    data = json.loads(DEMO.read_text())
    replay.write_text(json.dumps(data))
    seed(db)
    src = db.scalar(select(Source).where(Source.name == "engineering-discord"))

    def run(config: dict) -> pipeline.IngestReport:
        return pipeline.ingest_source(db, src, DiscordConnector.from_config(config, root=tmp_path))

    config = copy.deepcopy(dict(src.config))
    assert run(config).added == 22

    when = datetime.fromisoformat("2026-11-22T10:00:00+00:00")
    add_message(data, "ENG-412: export pain.001 v03", "First v03 batch accepted by the bank.", when)
    replay.write_text(json.dumps(data))
    report = run(config)
    assert (report.seen, report.rechunked, report.full) == (1, 1, False)
    assert db.scalar(select(Chunk.id).where(Chunk.text.contains("First v03 batch accepted")))

    general = next(c["id"] for c in data["channels"] if c["name"] == "eng-general")
    del config["channels"][general]  # taken off the allow list
    report = run(config)
    assert report.removed == 11  # its nine day documents and its two threads
    live = db.scalars(select(Document.title).where(~Document.deleted)).all()
    assert not any(title.startswith("#eng-general") for title in live)
