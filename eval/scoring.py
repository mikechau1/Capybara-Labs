"""Scoring for the golden questions (card M5-01).

Pure functions, no network: run.py feeds them what the API returned, and test_scoring.py feeds
them made-up replies. Standard library only, so any Python 3.12 runs the eval.

What each question is scored on:
- Retrieval: was each expected document among the chunks retrieved (the chat audit event's
  `chunks_retrieved`, named through `document_titles`), and among the answer's sources?
- A miss gets a reason:
    missing data   the document isn't in the database (known only with --database-url)
    bad plan       its pool wasn't searched: the planner aimed elsewhere
    bad chunking   its pool was searched, but none of its chunks ranked high enough
    not cited      it was retrieved, but the answer didn't cite it
  A ticket count that used no metric, the wrong one, or the right one without the question's
  filters, is a bad plan. With no audit event, it is "no audit event", as for documents.
- Citations: every [n] in the answer's text (not in its code) has a source n, and every cited
  chunk is from a pool the asker may read.
- Denials: the reply names each pool the question expects to be denied.
- Facts: the answer contains the expected words, and none of the `never` words (a leak).
"""

from __future__ import annotations

import re
import tomllib
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

SENSITIVITIES = ("public", "internal", "restricted")
SOURCE_TYPES = ("docs", "discord", "tickets")
READS_RESTRICTED = frozenset({"manager", "owner"})  # roles that read their own restricted pools
REASONS = ("missing data", "bad plan", "bad chunking", "not cited")
_KEYS = {"id", "user", "question", "expected", "denied", "facts", "never", "metric", "why"}
# How the answer step writes an answer (api/app/shared/answer_text.py, `to_markdown`), read
# back here with the standard library only, as its `plain_text` reads it:
# - code blocks are fenced with 3 or more backticks, and inline code is a run of backticks up to
#   the next run as long, on the same line. Text holds no backtick (it is written &#96;), so
#   every backtick run is code;
# - in text, every punctuation character is backslash-escaped, a line break is a backslash at a
#   line's end, word joiners (U+2060) break up links and emoji codes, and the only unescaped
#   brackets are the citation markers [n].
_FENCE_LINE = re.compile(r"(`{3,})[A-Za-z0-9_+.#-]*")
_INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")
# One left-to-right pass over text: an escaped character, a line-break mark, or a marker.
_TEXT_TOKENS = re.compile(r"\\([!-/:-@\[-`{-~])|(\\\n)|\[([0-9]+)\]")
WORD_JOINER = "\u2060"


@dataclass(frozen=True, order=True)
class Pool:
    department: str
    source_type: str
    sensitivity: str

    @classmethod
    def parse(cls, text: str) -> Pool:
        parts = text.split("/")
        if len(parts) != 3 or parts[1] not in SOURCE_TYPES or parts[2] not in SENSITIVITIES:
            raise ValueError(f"{text!r} is not department/source_type/sensitivity")
        return cls(*parts)

    def __str__(self) -> str:
        return f"{self.department}/{self.source_type}/{self.sensitivity}"


@dataclass(frozen=True)
class MetricChoice:
    """A metric that answers a ticket count, and the parameters it must use. `params` None
    accepts any; otherwise the metric's parameters (the chat audit event's
    `detail.metric.params`) must be exactly these: one missing ignores the question's filter,
    an extra one narrows the count."""

    name: str
    params: tuple[tuple[str, str], ...] | None = None

    def fits(self, used: dict) -> bool:
        if used.get("name") != self.name:
            return False
        if self.params is None:
            return True
        given = {str(k).strip().lower(): str(v).strip().lower() for k, v in
                 (used.get("params") or {}).items()}  # fmt: skip
        return given == {k.lower(): v.lower() for k, v in self.params}


@dataclass(frozen=True)
class Question:
    id: str
    user: str
    question: str
    expected: tuple[str, ...] = ()
    denied: tuple[str, ...] = ()  # "department/source_type"
    facts: tuple[tuple[str, ...], ...] = ()  # each: alternatives, any one is enough
    never: tuple[tuple[str, ...], ...] = ()
    metric: tuple[MetricChoice | str, ...] = ()  # a plain name: that metric, any parameters
    why: str = ""


@dataclass
class Result:
    id: str
    user: str
    status: str  # the reply's status, or "error"
    seconds: float
    expected: int = 0
    retrieved: list[str] = field(default_factory=list)  # expected documents retrieved
    cited: list[str] = field(default_factory=list)  # expected documents cited
    misses: list[tuple[str, str]] = field(default_factory=list)  # (what, reason)
    citation_problems: list[str] = field(default_factory=list)
    denied_missing: list[str] = field(default_factory=list)
    denied_extra: list[str] = field(default_factory=list)  # shown, not expected: for reading
    denied_expected: int = 0
    facts_found: int = 0
    facts_total: int = 0
    leaks: list[str] = field(default_factory=list)
    metric_ok: bool | None = None  # None: not a ticket count
    error: str | None = None


# Loading


def load(path: str | Path) -> tuple[list[Question], dict[str, Pool]]:
    """The questions and the document catalogue. ValueError lists every problem in the file."""
    data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    problems: list[str] = []
    documents: dict[str, Pool] = {}
    for title, pool in data.get("documents", {}).items():
        try:
            documents[title] = Pool.parse(pool)
        except ValueError as exc:
            problems.append(f"document {title!r}: {exc}")
    questions = []
    for raw in data.get("question", []):
        try:
            questions.append(_question(raw))
        except (KeyError, TypeError, ValueError) as exc:
            problems.append(f"question {raw.get('id', '?')!r}: {exc}")
    problems += check(questions, documents)
    if problems:
        raise ValueError("\n".join(problems))
    return questions, documents


def _question(raw: dict) -> Question:
    unknown = set(raw) - _KEYS
    if unknown:
        raise ValueError(f"unknown keys {sorted(unknown)}")
    for key in ("id", "user", "question"):
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            raise ValueError(f"{key} must be a non-empty string")
    return Question(
        id=raw["id"],
        user=raw["user"],
        question=raw["question"],
        expected=tuple(_strings(raw.get("expected", []), "expected")),
        denied=tuple(_strings(raw.get("denied", []), "denied")),
        facts=tuple(_alternatives(raw.get("facts", []), "facts")),
        never=tuple(_alternatives(raw.get("never", []), "never")),
        metric=tuple(_metric_choices(raw.get("metric", []))),
        why=raw.get("why", ""),
    )


def _strings(value, key: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ValueError(f"{key} must be a list of non-empty strings")
    return value


def _metric_choices(value) -> list[MetricChoice]:
    """`metric`: names, or tables {name = "...", params = {...}}."""
    if not isinstance(value, list):
        raise ValueError("metric must be a list")
    choices = []
    for item in value:
        if isinstance(item, str) and item:
            choices.append(MetricChoice(item))
        elif (
            isinstance(item, dict)
            and set(item) <= {"name", "params"}
            and isinstance(item.get("name"), str)
            and item["name"]
            and isinstance(item.get("params", {}), dict)
            and all(isinstance(v, str) for v in item.get("params", {}).values())
        ):
            # `params = {}` means exactly none: a count over everything.
            params = tuple(sorted(item["params"].items())) if "params" in item else None
            choices.append(MetricChoice(item["name"], params))
        else:
            raise ValueError("metric must hold names, or {name, params} tables of strings")
    return choices


def _alternatives(value, key: str) -> list[tuple[str, ...]]:
    if not isinstance(value, list):
        raise ValueError(f"{key} must be a list")
    groups = [tuple(_strings(v, key)) if isinstance(v, list) else (v,) for v in value]
    if not all(group and all(isinstance(w, str) and w for w in group) for group in groups):
        raise ValueError(f"{key} must hold words, or lists of alternative words")
    return groups


def check(questions: list[Question], documents: dict[str, Pool]) -> list[str]:
    """What's wrong with the file as a whole: repeated ids, unknown documents, bad pools."""
    problems = []
    for qid, count in Counter(q.id for q in questions).items():
        if count > 1:
            problems.append(f"question id {qid!r} is used {count} times")
    for q in questions:
        problems += [
            f"{q.id}: no document {t!r} in [documents]" for t in q.expected if t not in documents
        ]
        for pool in q.denied:
            department, _, source_type = pool.partition("/")
            if not department or source_type not in SOURCE_TYPES:
                problems.append(f"{q.id}: denied {pool!r} is not department/source_type")
    return problems


# The demo's access rules


def can_read(me: dict, pool: Pool) -> bool:
    """Whether the asker reads `pool` under the demo's default rules, with no grants: public
    everywhere, their own department's internal pools, and its restricted ones for a manager or
    owner. Being an app admin opens no content."""
    if pool.sensitivity == "public":
        return True
    if pool.department != me["department"]:
        return False
    return pool.sensitivity == "internal" or me["role"] in READS_RESTRICTED


# Text


def _pieces(markdown: str) -> list[tuple[bool, str]]:
    """The answer's markdown as (is_code, text) pieces, in order."""
    pieces: list[tuple[bool, str]] = []
    lines = markdown.split("\n")
    text: list[str] = []
    i = 0
    while i < len(lines):
        fence = _FENCE_LINE.fullmatch(lines[i])
        if fence is None:
            text.append(lines[i])
            i += 1
            continue
        if text:
            pieces += _inline_pieces("\n".join(text))
            text = []
        end = i + 1
        while end < len(lines) and lines[end] != fence.group(1):
            end += 1
        pieces.append((True, "\n" + "\n".join(lines[i + 1 : end]) + "\n"))
        i = end + 1
    if text:
        pieces += _inline_pieces("\n".join(text))
    return pieces


def _inline_pieces(text: str) -> list[tuple[bool, str]]:
    pieces, pos = [], 0
    for match in _INLINE_CODE.finditer(text):
        pieces += [(False, text[pos : match.start()]), (True, match.group(2))]
        pos = match.end()
    return [*pieces, (False, text[pos:])]


def plain(markdown: str) -> str:
    """The answer's words, for matching: in text, escapes, word joiners and line-break marks
    removed and &#96; back to a backtick; code as it is (the facts may be in code)."""
    out = []
    for is_code, text in _pieces(markdown):
        if not is_code:
            # Our own backticks first, as a character no escape can produce, then one pass.
            text = text.replace("&#96;", "\x02").replace(WORD_JOINER, "")
            text = _TEXT_TOKENS.sub(
                lambda m: m.group(1) or ("\n" if m.group(2) else m.group(0)), text
            )
            text = text.replace("\x02", "`")
        out.append(text)
    return "".join(out)


def mentions(text: str, words: tuple[str, ...]) -> bool:
    """Whether `text` contains any of `words` as a whole word, ignoring case."""
    return any(re.search(rf"(?<!\w){re.escape(word)}(?!\w)", text, re.IGNORECASE) for word in words)


def markers(markdown: str) -> list[int]:
    """The citation markers [n] in the answer's text. Brackets in code are code (#46 review)."""
    return [
        int(m.group(3))
        for is_code, text in _pieces(markdown)
        if not is_code
        for m in _TEXT_TOKENS.finditer(text)
        if m.group(3)
    ]


# Scoring one question


def score(
    question: Question,
    me: dict,
    response: dict | None,
    event: dict | None,
    documents: dict[str, Pool],
    ingested: set[str] | None = None,
    *,
    seconds: float = 0.0,
    error: str | None = None,
) -> Result:
    """One question's result. `response` is the chat reply (None if the request failed),
    `event` its chat audit event (None if there was none), `ingested` the document titles in
    the database (None if unknown)."""
    result = Result(
        id=question.id,
        user=question.user,
        status=response["status"] if response is not None else "error",
        seconds=seconds,
        expected=len(question.expected),
        error=error,
        facts_total=len(question.facts),
        denied_expected=len(question.denied),
    )
    _score_retrieval(result, question, response, event, documents, ingested)
    if question.metric and event is None:
        result.misses.append(("ticket count", "no audit event"))  # unknown, not the plan
    elif question.metric:
        used = (event.get("detail") or {}).get("metric") or {}
        choices = [c if isinstance(c, MetricChoice) else MetricChoice(c) for c in question.metric]
        result.metric_ok = any(choice.fits(used) for choice in choices)
        if not result.metric_ok:
            result.misses.append(("ticket count", "bad plan"))
    if response is None:
        return result

    answer = plain(response["answer"])
    result.facts_found = sum(1 for words in question.facts if mentions(answer, words))
    result.leaks = [" / ".join(words) for words in question.never if mentions(answer, words)]

    numbers = {source["number"] for source in response["sources"]}
    result.citation_problems = [
        f"[{n}] has no source" for n in sorted(set(markers(response["answer"])) - numbers)
    ]
    for chunk in (event or {}).get("chunks_cited", []):
        pool = Pool(chunk["department"], chunk["source_type"], chunk["sensitivity"])
        if not can_read(me, pool):
            result.citation_problems.append(f"cites a {pool} chunk the asker can't read")

    shown = {f"{d['department']}/{d['source_type']}" for d in response["denied"]}
    result.denied_missing = sorted(set(question.denied) - shown)
    result.denied_extra = sorted(shown - set(question.denied))
    return result


def _score_retrieval(
    result: Result,
    question: Question,
    response: dict | None,
    event: dict | None,
    documents: dict[str, Pool],
    ingested: set[str] | None,
) -> None:
    if not question.expected:
        return
    if event is None:
        result.misses += [(title, "no audit event") for title in question.expected]
        return
    titles = event.get("document_titles", {})
    retrieved = {titles.get(chunk["document_id"]) for chunk in event["chunks_retrieved"]}
    cited = {source["title"] for source in (response or {}).get("sources", [])}
    searched = {
        Pool(p["department"], p["source_type"], p["sensitivity"]) for p in event["pools_searched"]
    }
    # After card M3-05's follow-up, a broad search records only the pools its chunks came from,
    # and how many it searched: then any pool may have been searched.
    broad = bool((event.get("detail") or {}).get("pools_searched_broadly"))
    for title in question.expected:
        if title in retrieved:
            result.retrieved.append(title)
            if title in cited:
                result.cited.append(title)
            elif response is not None:
                result.misses.append((title, "not cited"))
        elif ingested is not None and title not in ingested:
            result.misses.append((title, "missing data"))
        elif documents[title] not in searched and not broad:
            result.misses.append((title, "bad plan"))
        else:
            result.misses.append((title, "bad chunking"))


# The whole run


def summarize(results: list[Result]) -> dict:
    searched = [r for r in results if r.expected]
    answered = [r for r in results if r.error is None]
    # Citing is the answer's job: a request that failed has no answer, like facts and denials.
    searched_and_answered = [r for r in searched if r.error is None]
    counts = [r for r in results if r.metric_ok is not None]
    return {
        "questions": len(results),
        "hit": (sum(1 for r in searched if r.retrieved), len(searched)),
        "recall": (sum(len(r.retrieved) for r in searched), sum(r.expected for r in searched)),
        "cited": (
            sum(len(r.cited) for r in searched_and_answered),
            sum(r.expected for r in searched_and_answered),
        ),
        "valid_citations": (sum(1 for r in answered if not r.citation_problems), len(answered)),
        "denials": (
            sum(r.denied_expected - len(r.denied_missing) for r in answered),
            sum(r.denied_expected for r in answered),
        ),
        "facts": (sum(r.facts_found for r in answered), sum(r.facts_total for r in answered)),
        "leaks": sum(len(r.leaks) for r in results),
        "metrics": (sum(1 for r in counts if r.metric_ok), len(counts)),
        "errors": len(results) - len(answered),
        "reasons": dict(Counter(reason for r in results for _, reason in r.misses)),
        "seconds": round(sum(r.seconds for r in results), 1),
    }


def _ratio(pair: tuple[int, int]) -> str:
    found, total = pair
    return f"{found}/{total} ({found / total:.0%})" if total else "none asked"


def _cell(value: object) -> str:
    """A table cell: no "|" or line break in it can break the table (#46 review)."""
    return " ".join(str(value).split()).replace("|", "\\|")


def report(summary: dict, results: list[Result], label: str = "") -> str:
    """The run as markdown, ready to paste into docs/."""
    measures = [
        (
            "Retrieval hit rate (questions where an expected document was retrieved)",
            _ratio(summary["hit"]),
        ),
        ("Retrieval recall (expected documents retrieved)", _ratio(summary["recall"])),
        ("Expected documents cited (in answered questions)", _ratio(summary["cited"])),
        (
            "Citation validity (answers whose citations all check out)",
            _ratio(summary["valid_citations"]),
        ),
        ("Denials named (expected denials the reply showed)", _ratio(summary["denials"])),
        ("Facts in the answers", _ratio(summary["facts"])),
        ("Leaks (words from unreadable pools in an answer)", str(summary["leaks"])),
        ("Ticket counts with a fitting metric", _ratio(summary["metrics"])),
        ("Requests that failed", f"{summary['errors']} of {summary['questions']}"),
        ("Time, all questions", f"{summary['seconds']} s"),
    ]
    lines = [f"# Retrieval check{f': {_cell(label)}' if label else ''}", ""]
    lines += ["| Measure | Result |", "|---|---|"]
    lines += [f"| {name} | {value} |" for name, value in measures]
    lines.append("")
    failures = [(r, what, reason) for r in results for what, reason in r.misses]
    lines += ["## Misses", ""]
    if failures:
        lines += ["| Question | Asker | Missed | Reason |", "|---|---|---|---|"]
        lines += [
            f"| {_cell(r.id)} | {_cell(r.user)} | {_cell(what)} | {reason} |"
            for r, what, reason in failures
        ]
    else:
        lines.append("None.")
    problems = [
        (r, kind, text)
        for r in results
        for kind, items in (
            ("error", [r.error] if r.error else []),
            ("citation", r.citation_problems),
            ("leak", r.leaks),
            ("denial not shown", r.denied_missing),
        )
        for text in items
    ]
    lines += ["", "## Other problems", ""]
    if problems:
        lines += ["| Question | Asker | Kind | Detail |", "|---|---|---|---|"]
        lines += [
            f"| {_cell(r.id)} | {_cell(r.user)} | {kind} | {_cell(text)} |"
            for r, kind, text in problems
        ]
    else:
        lines.append("None.")
    lines += ["", "## Every question", ""]
    lines += ["| Question | Asker | Status | Retrieved | Cited | Facts | Seconds |"]
    lines += ["|---|---|---|---|---|---|---|"]
    for r in results:
        lines.append(
            f"| {_cell(r.id)} | {_cell(r.user)} | {_cell(r.status)} "
            f"| {len(r.retrieved)}/{r.expected} | {len(r.cited)}/{r.expected} "
            f"| {r.facts_found}/{r.facts_total} | {r.seconds:.1f} |"
        )
    return "\n".join(lines) + "\n"
