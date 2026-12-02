"""Runs the golden questions against a running API and reports how retrieval did. Card M5-01.

    python eval/run.py --api http://localhost:8000 --label "claude-opus-5-5, real embedder"

The API must run with AUTH_MODE=dev (each question is asked as its demo user, by the X-Dev-User
header) on a freshly seeded and ingested demo company, with no grants. Each question is a real
chat request: with LLM_PROVIDER=claude_code, two model calls (plan and answer), so about 50 for
the whole set. That is why the eval is run by hand and not in CI.

After each question the chat audit event is read as app.admin (who sees every event whole): it
holds the chunks retrieved and the pools searched, which the reply alone doesn't. Events are
matched by asker, question and time, so run this on the machine that runs the database, or
with clocks in step.

--database-url (the API's DATABASE_URL, read-only use) lets a miss be called "missing data" when
the document isn't in the database at all; without it, that shows as "bad chunking". It needs
psycopg, so run with the API's environment: `api/.venv/bin/python eval/run.py ...`.

Prints the report as markdown; --out also saves the summary and every question's score as
JSON. Exits 1 if any answer leaked a word from a pool its asker can't read, or cited such a
chunk.
"""

from __future__ import annotations

import argparse
import http.client
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import scoring

HERE = Path(__file__).resolve().parent
ADMIN = "app.admin"  # reads every audit event whole (card M4-03)
CLOCK_SLACK = timedelta(seconds=2)  # an event's `at` may be a little before our clock's start


class Api(Protocol):
    def call(self, method: str, path: str, user: str, body: dict | None = None) -> tuple[int, Any]:
        """(status, parsed JSON or text) for a request to /api/v1{path} as `user`."""


class HttpApi:
    def __init__(self, base_url: str, timeout: float) -> None:
        self.base_url = base_url.rstrip("/") + "/api/v1"
        self.timeout = timeout

    def call(self, method: str, path: str, user: str, body: dict | None = None) -> tuple[int, Any]:
        request = urllib.request.Request(
            self.base_url + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"X-Dev-User": user, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as reply:
                return reply.status, _parse(reply.read())
        except urllib.error.HTTPError as error:
            return error.code, _parse(error.read())
        except (OSError, http.client.HTTPException) as error:
            # Unreachable, timed out, or the connection dropped mid-reply (RemoteDisconnected,
            # IncompleteRead, a reset): one failed question, and the run goes on.
            return 0, str(getattr(error, "reason", error)) or type(error).__name__


def _parse(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", errors="replace")


def _detail(body: Any) -> str:
    return str(body.get("detail", body)) if isinstance(body, dict) else str(body)[:200]


def run_all(
    api: Api,
    questions: list[scoring.Question],
    documents: dict[str, scoring.Pool],
    ingested: set[str] | None = None,
    log=lambda line: print(line, file=sys.stderr),
    clock=lambda: datetime.now(UTC),
) -> list[scoring.Result]:
    # Every asker first: a lookup that fails ends the run before any model call is spent.
    users = {user: _me(api, user) for user in dict.fromkeys(q.user for q in questions)}
    results = []
    for number, question in enumerate(questions, 1):
        me = users[question.user]
        since = clock() - CLOCK_SLACK
        started = time.monotonic()
        status, body = api.call("POST", "/chat", question.user, {"question": question.question})
        seconds = time.monotonic() - started
        ok = status == 200 and isinstance(body, dict)
        error = None if ok else f"HTTP {status}: {_detail(body)}"
        event = _event(api, me["user_id"], question.question, since)
        result = scoring.score(
            question,
            me,
            body if ok else None,
            event,
            documents,
            ingested,
            seconds=seconds,
            error=error,
        )
        results.append(result)
        misses = ", ".join(reason for _, reason in result.misses) or "ok"
        where = f"[{number}/{len(questions)}] {question.id} ({question.user})"
        log(f"{where}: {result.status}, {misses}")
    return results


def _me(api: Api, user: str) -> dict:
    status, body = api.call("GET", "/me", user)
    if status != 200 or not isinstance(body, dict):
        raise SystemExit(
            f"GET /me as {user} answered {status} ({_detail(body)}). "
            "Is the API running, with AUTH_MODE=dev?"
        )
    return body


def _event(api: Api, user_id: str, question: str, since: datetime) -> dict | None:
    """The newest chat event for this question by this user since `since`, or None."""
    query = urllib.parse.urlencode(
        {"user_id": user_id, "event_type": "chat", "since": since.isoformat(), "limit": 20}
    )
    status, body = api.call("GET", f"/audit?{query}", ADMIN)
    if status != 200 or not isinstance(body, list):
        return None
    return next((e for e in body if e.get("question") == question), None)


def ingested_titles(database_url: str) -> set[str]:
    """The titles of the documents in the database (not deleted)."""
    import psycopg  # the API's environment has it

    url = database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(url) as connection:
        rows = connection.execute("SELECT title FROM documents WHERE NOT deleted").fetchall()
    return {title for (title,) in rows}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the golden questions (card M5-01).")
    parser.add_argument("--api", default="http://localhost:8000", help="the API's base URL")
    parser.add_argument("--questions", default=str(HERE / "questions.toml"))
    parser.add_argument("--only", default="", help="comma-separated question ids")
    parser.add_argument("--label", default="", help="what was run, for the report's title")
    parser.add_argument("--out", help="also save the replies and scores here, as JSON")
    parser.add_argument("--database-url", help="tells missing data from bad chunking")
    parser.add_argument("--timeout", type=float, default=120.0, help="seconds per request")
    args = parser.parse_args(argv)

    questions, documents = scoring.load(args.questions)
    if args.only:
        wanted = [i.strip() for i in args.only.split(",") if i.strip()]
        unknown = sorted(set(wanted) - {q.id for q in questions})
        if unknown:
            parser.error(f"no such question: {', '.join(unknown)}")
        questions = [q for q in questions if q.id in wanted]

    ingested = None
    if args.database_url:
        ingested = ingested_titles(args.database_url)
        absent = sorted(set(documents) - ingested)
        if absent:
            print(f"Not in the database: {', '.join(absent)}", file=sys.stderr)

    results = run_all(HttpApi(args.api, args.timeout), questions, documents, ingested)
    summary = scoring.summarize(results)
    print(scoring.report(summary, results, label=args.label))
    if args.out:
        Path(args.out).write_text(
            json.dumps(
                {
                    "label": args.label,
                    "run_at": datetime.now(UTC).isoformat(),
                    "summary": summary,
                    "results": [asdict(r) for r in results],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    unsafe = summary["leaks"] or any(
        "can't read" in problem for r in results for problem in r.citation_problems
    )
    return 1 if unsafe else 0


if __name__ == "__main__":
    sys.exit(main())
