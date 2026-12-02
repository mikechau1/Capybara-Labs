"""eval/questions.toml against the seed company (card M5-01).

Checks that the golden set says what the seed says: every document exists with the pool given,
every expected document is readable by its asker, every fact is in the documents expected, and
every `never` word is in no pool its asker can read (else a "leak" would be a false alarm).

Reads the demo users and the Discord channels' sensitivities from the API's code, so run it
with the API's environment: `api/.venv/bin/python -m pytest eval`.
"""

import json
import re
import sys
from pathlib import Path

import pytest
import scoring
from scoring import Pool

ROOT = Path(__file__).resolve().parents[1]
SEED = ROOT / "seed"
QUESTIONS, DOCUMENTS = scoring.load(Path(__file__).with_name("questions.toml"))


@pytest.fixture(scope="module")
def api_code():
    sys.path.insert(0, str(ROOT / "api"))
    try:
        from app.modules.auth.dev_users import DEV_USERS
        from app.modules.sources.seed import DISCORD_CHANNELS
    finally:
        sys.path.remove(str(ROOT / "api"))
    users = {
        p.username: {"department": p.department, "role": p.role.value, "is_admin": p.is_admin}
        for p in DEV_USERS.values()
    }
    return users, DISCORD_CHANNELS


def _docs() -> dict[str, tuple[Pool, str]]:
    found = {}
    for path in sorted((SEED / "docs").glob("*/*/*.md")):
        text = path.read_text(encoding="utf-8")
        title = re.search(r"^title:\s*(.+)$", text, re.MULTILINE).group(1).strip()
        department, sensitivity = path.parent.parent.name, path.parent.name
        found[title] = (Pool(department, "docs", sensitivity), text)
    return found


def _tickets() -> dict[str, tuple[Pool, str]]:
    sql = (SEED / "tickets" / "tickets.sql").read_text(encoding="utf-8")
    row = re.compile(
        r"\('((?:ENG|FIN)-\d+)', '(\w+)', '(\w*)', '\w+', '\w+', (?:'[^']*'|NULL),\s*"
        r"'((?:[^']|'')*)',\s*\$\$(.*?)\$\$",
        re.DOTALL,
    )
    found = {}
    for ticket_id, department, sensitivity, title, body in row.findall(sql):
        level = sensitivity or "restricted"  # empty is treated as restricted
        name = f"{ticket_id} {title.replace("''", "'")}"
        found[name] = (Pool(department, "tickets", level), f"{name}\n{body}")
    return found


def _discord(channels_by_department) -> dict[str, tuple[Pool, str]]:
    snapshot = json.loads((SEED / "discord" / "demo-server.json").read_text(encoding="utf-8"))
    channels = {c["id"]: c for c in snapshot["channels"]}
    ingested = {
        name: (department, level.value)
        for department, levels in channels_by_department.items()
        for name, level in levels.items()
    }
    found: dict[str, tuple[Pool, str]] = {}
    for channel_id, messages in snapshot["messages"].items():
        channel = channels[channel_id]
        if channel["type"] == 12:  # private threads are never read
            continue
        parent = channels.get(channel.get("parent_id") or "")
        is_thread = channel["type"] in (11, 12)
        home = parent if is_thread else channel
        if home is None or home["name"] not in ingested:
            continue
        pool = Pool(ingested[home["name"]][0], "discord", ingested[home["name"]][1])
        if is_thread:
            text = "\n".join(m["content"] for m in messages)
            found[f"#{home['name']}: {channel['name']}"] = (pool, text)
            continue
        for message in messages:
            title = f"#{channel['name']} on {message['timestamp'][:10]}"
            _, text = found.get(title, (pool, ""))
            found[title] = (pool, f"{text}\n{message['content']}")
    return found


@pytest.fixture(scope="module")
def seed(api_code) -> dict[str, tuple[Pool, str]]:
    return {**_docs(), **_tickets(), **_discord(api_code[1])}


def test_the_set_has_about_25_questions():
    assert 20 <= len(QUESTIONS) <= 30


def test_every_document_is_in_the_seed_in_its_pool(seed):
    for title, pool in DOCUMENTS.items():
        assert title in seed, f"{title!r} is not in seed/"
        assert seed[title][0] == pool, f"{title!r} is in {seed[title][0]}, not {pool}"


def test_every_asker_is_a_demo_user_who_reads_what_is_expected(api_code):
    users, _ = api_code
    for q in QUESTIONS:
        assert q.user in users, q.id
        for title in q.expected:
            assert scoring.can_read(users[q.user], DOCUMENTS[title]), (q.id, title)
        for pool in q.denied:
            department, source_type = pool.split("/")
            # The chat endpoint shows a pool as denied when its internal level is closed.
            internal = Pool(department, source_type, "internal")
            assert not scoring.can_read(users[q.user], internal), (q.id, pool)


def test_every_fact_is_in_a_document_the_question_expects(seed):
    for q in QUESTIONS:
        if not q.expected:
            continue
        text = "\n".join(seed[title][1] for title in q.expected)
        for words in q.facts:
            assert scoring.mentions(text, words), (q.id, words)


def test_no_never_word_is_in_a_pool_its_asker_reads(seed, api_code):
    users, _ = api_code
    for q in QUESTIONS:
        readable = "\n".join(
            text for pool, text in seed.values() if scoring.can_read(users[q.user], pool)
        )
        for words in q.never:
            assert not scoring.mentions(readable, words), (q.id, words)
        # ...and each is somewhere in the seed, so the check means something.
        everything = "\n".join(text for _, text in seed.values())
        for words in q.never:
            assert scoring.mentions(everything, words), (q.id, words)
