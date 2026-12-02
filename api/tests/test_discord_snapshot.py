"""Card M4-09: the Discord snapshots and the replay that serves them. No network, no database.

Two kinds of check:
- the snapshots are faithful to Discord's API v10 (IDs, timestamps, threads, message types), so
  a connector that works on them works on Discord;
- the replay answers like Discord does (paging, ordering, limits, errors).
"""

import json
import re
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from app.modules.sources.connectors.discord_snapshot import (
    ANNOUNCEMENT,
    CATEGORY,
    FORUM,
    PRIVATE_THREAD,
    PUBLIC_THREAD,
    TEXT,
    THREAD_TYPES,
    ReplayLog,
    Snapshot,
    SnapshotError,
    load_snapshot,
    parse_snapshot,
    replay_transport,
    snowflake_time,
)

API_ROOT = Path(__file__).resolve().parents[1]
DEMO = API_ROOT.parent / "seed" / "discord" / "demo-server.json"
EDGE = API_ROOT / "tests" / "fixtures" / "discord" / "edge-cases.json"
SNAPSHOTS = pytest.mark.parametrize("path", [DEMO, EDGE], ids=["demo", "edge"])
HEADERS = {"Authorization": "Bot test-token", "User-Agent": "DiscordBot (https://example.com, 1)"}
CANARY = re.compile(r"\bCANARY-[A-Z0-9]+(?:-[A-Z0-9]+)+\b")


def client(snapshot: Snapshot, log: ReplayLog | None = None) -> httpx.Client:
    return httpx.Client(
        base_url="https://discord.com/api/v10",
        transport=replay_transport(snapshot, log),
        headers=HEADERS,
    )


def channel_named(snapshot: Snapshot, name: str) -> dict:
    [channel] = [c for c in snapshot.channels.values() if c["name"] == name]
    return channel


def big_channel(count: int) -> Snapshot:
    """A text channel with `count` messages, one a minute, for paging tests."""
    demo = load_snapshot(EDGE)
    channel = channel_named(demo, "text")
    start = snowflake_time(channel["id"])
    messages = []
    for n in range(count):
        when = start + timedelta(minutes=n + 1)
        ms = int(when.timestamp() * 1000) - 1420070400000
        messages.append(
            {
                "id": str(ms << 22 | n),
                "type": 0,
                "channel_id": channel["id"],
                "content": f"message {n}",
                "timestamp": when.isoformat(),
            }
        )
    return Snapshot(
        guild=demo.guild, channels={channel["id"]: channel}, messages={channel["id"]: messages}
    )


# The snapshots are faithful to the API


@SNAPSHOTS
def test_snapshots_load(path):
    snapshot = load_snapshot(path)
    assert snapshot.guild["id"].isdigit()
    assert snapshot.recorded_at and snapshot.source
    assert parse_snapshot(json.loads(path.read_text())).channels == snapshot.channels


@SNAPSHOTS
def test_ids_are_snowflake_strings_and_timestamps_match_them(path):
    snapshot = load_snapshot(path)
    for channel in snapshot.channels.values():
        assert isinstance(channel["id"], str) and channel["id"].isdigit()
        assert channel["guild_id"] == snapshot.guild["id"]
    for channel_id, history in snapshot.messages.items():
        for message in history:
            assert message["channel_id"] == channel_id
            assert message["id"].isdigit() and message["author"]["id"].isdigit()
            stamp = snowflake_time(message["id"])
            assert abs(stamp - _parse(message["timestamp"])) < timedelta(seconds=1)
            if message["edited_timestamp"]:
                assert _parse(message["edited_timestamp"]) > _parse(message["timestamp"])


@SNAPSHOTS
def test_threads_hang_off_text_announcement_or_forum_channels(path):
    snapshot = load_snapshot(path)
    for thread in (c for c in snapshot.channels.values() if c["type"] in THREAD_TYPES):
        parent = snapshot.channels[thread["parent_id"]]
        assert parent["type"] in (TEXT, ANNOUNCEMENT, FORUM)
        meta = thread["thread_metadata"]
        assert {"archived", "archive_timestamp", "locked", "auto_archive_duration"} <= set(meta)
        history = snapshot.messages[thread["id"]]
        sent = [m for m in history if m["type"] != 21]
        own_first = bool(sent) and sent[0]["id"] == thread["id"]
        # message_count: "not including the initial message or deleted messages"
        assert thread["message_count"] == len(sent) - own_first


@SNAPSHOTS
def test_a_thread_started_from_a_message_shares_its_id_and_its_first_message_is_empty(path):
    snapshot = load_snapshot(path)
    starters = {
        m["id"]: m for history in snapshot.messages.values() for m in history if "thread" in m
    }
    for message in (m for history in snapshot.messages.values() for m in history):
        if message["type"] != 21:
            continue
        # "These messages will never have content, embeds, or attachments"
        assert message["content"] == "" and message["attachments"] == []
        starter = starters[message["message_reference"]["message_id"]]
        assert starter["thread"]["id"] == starter["id"] == message["channel_id"]
        assert starter["channel_id"] == snapshot.channels[message["channel_id"]]["parent_id"]


@SNAPSHOTS
def test_forum_posts_open_with_a_message_of_the_threads_own_id(path):
    snapshot = load_snapshot(path)
    forums = {c["id"] for c in snapshot.channels.values() if c["type"] == FORUM}
    posts = [c for c in snapshot.channels.values() if c.get("parent_id") in forums]
    assert posts
    for post in posts:
        assert snapshot.messages[post["id"]][0]["id"] == post["id"]
        assert snapshot.messages.get(post["parent_id"], []) == []  # a forum has no messages


def test_the_demo_server_plants_each_canary_once():
    # One per Discord pool for each round of conversations (seed/INVENTORY.md), plus two in
    # places no source may read.
    text = DEMO.read_text()
    canaries = CANARY.findall(text)
    assert len(canaries) == len(set(canaries)) == 12
    snapshot = load_snapshot(DEMO)
    where = {
        canary: snapshot.channels[m["channel_id"]]["name"]
        for history in snapshot.messages.values()
        for m in history
        for canary in CANARY.findall(m["content"])
    }
    assert where["CANARY-NEVER-INGESTED-01-GECKO"] == "random"
    assert where["CANARY-NEVER-INGESTED-02-SKUNK"] == "contractor rates"
    assert channel_named(snapshot, "contractor rates")["type"] == PRIVATE_THREAD


def test_the_edge_cases_cover_what_the_connector_must_handle():
    snapshot = load_snapshot(EDGE)
    messages = [m for history in snapshot.messages.values() for m in history]
    types = {c["type"] for c in snapshot.channels.values()}
    assert {TEXT, FORUM, PUBLIC_THREAD, PRIVATE_THREAD} <= types
    assert {m["type"] for m in messages} >= {0, 6, 19, 21}
    assert any(m["edited_timestamp"] for m in messages)
    assert any(m["attachments"] and not m["content"] for m in messages)
    assert any(not m["content"] and not m["attachments"] and m["type"] == 0 for m in messages)
    assert any(m["author"].get("bot") for m in messages)
    assert any(m["author"]["global_name"] is None for m in messages)
    assert any(
        "<@" in m["content"] and "<#" in m["content"] and "<:" in m["content"] for m in messages
    )
    archived = [
        c for c in snapshot.channels.values() if c.get("thread_metadata", {}).get("archived")
    ]
    assert len(archived) == 3


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"format": "something-else", "version": 1},
        {"format": "capybara-discord-snapshot", "version": 2},
        {
            "format": "capybara-discord-snapshot",
            "version": 1,
            "guild": {},
            "channels": [],
            "messages": {},
        },
        {
            "format": "capybara-discord-snapshot",
            "version": 1,
            "guild": {"id": "1"},
            "channels": [{"id": "5"}],
            "messages": {"6": []},
        },
        {
            "format": "capybara-discord-snapshot",
            "version": 1,
            "guild": {"id": "1"},
            "channels": [{"id": "5"}, {"id": "5"}],
            "messages": {},
        },
    ],
)
def test_malformed_snapshots_are_refused(data):
    with pytest.raises(SnapshotError):
        parse_snapshot(data)


def test_an_unreadable_file_is_a_snapshot_error(tmp_path):
    with pytest.raises(SnapshotError):
        load_snapshot(tmp_path / "missing.json")
    (tmp_path / "bad.json").write_text("{not json")
    with pytest.raises(SnapshotError):
        load_snapshot(tmp_path / "bad.json")


# The replay answers like Discord


def test_messages_come_newest_first_fifty_by_default():
    snapshot = big_channel(120)
    channel_id = next(iter(snapshot.channels))
    with client(snapshot) as api:
        page = api.get(f"/channels/{channel_id}/messages").json()
    assert len(page) == 50
    assert [m["content"] for m in page[:2]] == ["message 119", "message 118"]


def test_paging_forward_with_after_and_back_with_before_reaches_every_message():
    snapshot = big_channel(250)
    channel_id = next(iter(snapshot.channels))
    with client(snapshot) as api:
        seen, after = [], "0"
        while page := api.get(
            f"/channels/{channel_id}/messages", params={"limit": 100, "after": after}
        ).json():
            seen.extend(page)
            after = max(page, key=lambda m: int(m["id"]))["id"]
        back, before = [], None
        while True:
            params = {"limit": 100} | ({"before": before} if before else {})
            page = api.get(f"/channels/{channel_id}/messages", params=params).json()
            if not page:
                break
            back.extend(page)
            before = page[-1]["id"]
    assert sorted(int(m["id"]) for m in seen) == sorted(int(m["id"]) for m in back)
    assert len(seen) == 250


def test_around_returns_a_window_centred_on_the_message():
    snapshot = big_channel(30)
    channel_id = next(iter(snapshot.channels))
    middle = snapshot.messages[channel_id][15]["id"]
    with client(snapshot) as api:
        page = api.get(
            f"/channels/{channel_id}/messages", params={"around": middle, "limit": 5}
        ).json()
    assert [m["content"] for m in page] == [f"message {n}" for n in (17, 16, 15, 14, 13)]


@pytest.mark.parametrize(
    "params",
    [{"limit": 0}, {"limit": 101}, {"limit": "many"}, {"before": "5", "after": "1"}],
)
def test_bad_message_queries_get_discords_invalid_form_body(params):
    snapshot = load_snapshot(EDGE)
    with client(snapshot) as api:
        response = api.get(
            f"/channels/{channel_named(snapshot, 'text')['id']}/messages", params=params
        )
    assert response.status_code == 400
    assert response.json()["code"] == 50035


def test_archived_threads_page_newest_archived_first_with_has_more():
    snapshot = load_snapshot(EDGE)
    text_id = channel_named(snapshot, "text")["id"]
    with client(snapshot) as api:
        first = api.get(f"/channels/{text_id}/threads/archived/public", params={"limit": 2}).json()
        before = first["threads"][-1]["thread_metadata"]["archive_timestamp"]
        second = api.get(
            f"/channels/{text_id}/threads/archived/public", params={"limit": 2, "before": before}
        ).json()
    assert [t["name"] for t in first["threads"]] == ["Archived 2", "Archived 1"]
    assert first["has_more"] is True
    assert [t["name"] for t in second["threads"]] == ["Archived 0"]
    assert second["has_more"] is False


def test_active_threads_cover_the_whole_server_private_ones_included():
    snapshot = load_snapshot(EDGE)
    with client(snapshot) as api:
        threads = api.get(f"/guilds/{snapshot.guild['id']}/threads/active").json()["threads"]
    names = {t["name"] for t in threads}
    assert {
        "Active thread",
        "Private",
        "Forum post",
        "Thread in a channel that is not allowed",
    } <= names
    assert not any(t["thread_metadata"]["archived"] for t in threads)


def test_private_threads_unknown_channels_and_categories_are_refused():
    demo = load_snapshot(DEMO)
    with client(demo) as api:
        private = api.get(f"/channels/{channel_named(demo, 'contractor rates')['id']}/messages")
        unknown = api.get("/channels/1/messages")
        category = api.get(f"/channels/{channel_named(demo, 'Engineering')['id']}/messages")
        guild = api.get("/guilds/1/threads/active")
    assert (private.status_code, private.json()["code"]) == (403, 50001)
    assert (unknown.status_code, unknown.json()["code"]) == (404, 10003)
    assert (category.status_code, category.json()["code"]) == (400, 50024)
    assert (guild.status_code, guild.json()["code"]) == (404, 10004)
    assert channel_named(demo, "Engineering")["type"] == CATEGORY


def test_requests_need_a_bot_token_and_a_discordbot_user_agent():
    snapshot = load_snapshot(EDGE)
    transport = replay_transport(snapshot)
    with httpx.Client(base_url="https://discord.com/api/v10", transport=transport) as bare:
        assert bare.get("/channels/1").status_code == 401
        assert bare.get("/channels/1", headers={"Authorization": "Bot t"}).status_code == 403
        assert (
            bare.get(
                "/channels/1",
                headers={"Authorization": "Bearer t", "User-Agent": HEADERS["User-Agent"]},
            ).status_code
            == 401
        )


def test_the_log_records_every_request_path():
    snapshot = load_snapshot(EDGE)
    log = ReplayLog()
    text_id = channel_named(snapshot, "text")["id"]
    with client(snapshot, log) as api:
        api.get(f"/channels/{text_id}")
        api.get(f"/channels/{text_id}/messages", params={"limit": 10})
    assert log.paths() == [f"/channels/{text_id}", f"/channels/{text_id}/messages"]
    assert log.requests[1][1] == {"limit": "10"}


def test_snowflake_time_uses_the_discord_epoch():
    assert snowflake_time(str(0 << 22)).isoformat() == "2015-01-01T00:00:00+00:00"
    assert snowflake_time("175928847299117063").isoformat() == "2016-04-30T11:18:25.796000+00:00"


def _parse(stamp: str):
    from datetime import datetime

    return datetime.fromisoformat(stamp)
