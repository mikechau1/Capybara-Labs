"""The two operations the chat pipeline needs from a model. Card M3-01 owns this file.

The pipeline (card M3-05) calls a model at exactly two points and decides everything else
itself; the model gets no tools:

- `plan`: question + the names of ALL data pools in the company (not only the user's) + the
  available ticket metrics -> up to three sub-queries saying where to look. Seeing every pool is
  what lets the pipeline tell the user "you don't have access to Finance tickets": code
  intersects the plan with the user's scope, and suggested pools outside it become the denial
  notice.
- `answer`: question + the retrieved chunks (numbered [1], [2], ...) + earlier turns -> answer
  text that cites those numbers.

What the planner may see: pool names, and a short description per pool built by
`chat.planner.describe_pools` from the department's display name and a fixed phrase per source
type (e.g. "Finance tickets: requests, issues and their status"). Never text from source
registrations, documents or any other company content, and never anything about sensitivity:
one pool name covers all sensitivities, so whatever describes it is shown to every user.

Pools are named "<department>/<source type>", e.g. "finance/tickets" (see `pool_key`).

Open decision for M3-05 (team): which suggested pools count as denied. Under M2-02's baseline
everyone reads the public part of every department's every source type, so "denied if the
user can't read the pool at any sensitivity" would never deny anything, and the "You don't
have access to Finance tickets" notice could never show. The likely rule: a suggested pool
is denied at the sensitivities above what the user may read ("You can't see internal and
restricted Finance tickets"). Until that is decided, the reason for showing the planner every
pool stands but is not yet delivered.

Adapters (card M3-02) must turn model replies into `Plan` / `DraftAnswer` with `parse_plan` and
`parse_answer`, so a malformed reply always becomes `LLMBadOutput`, and must never put model
output or prompt text into exception messages (they reach the logs).

Citations: `chat/answering.py` (M3-04) parses the [n] markers from `DraftAnswer.text` and checks
each against the chunks actually sent. `cited` is only the model's own claim, a hint; never trust
it alone. What an adapter sends for `answer` is built by `llm/prompts.py` (`answer_prompt`).
"""

import math
import re
from collections.abc import Iterable, Sequence
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field, ValidationError
from pydantic_core import from_json

from app.modules.retrieval.gateway import RetrievedChunk
from app.shared.types import SourceType

_DEPARTMENT = re.compile(r"^[a-z0-9][a-z0-9-]*$")  # the slug format departments.id enforces


def pool_key(department: str, source_type: SourceType | str) -> str:
    """The name the planner sees for one department's source type, e.g. "finance/tickets"."""
    if not _DEPARTMENT.fullmatch(department):
        raise ValueError(f"not a department id: {department!r}")
    return f"{department}/{SourceType(source_type).value}"


def split_pool_key(key: str) -> tuple[str, SourceType]:
    """The inverse of `pool_key`; raises ValueError for anything `pool_key` couldn't make."""
    department, sep, source_type = key.partition("/")
    if not sep or not _DEPARTMENT.fullmatch(department):
        raise ValueError(f"not a pool name: {key!r}")
    return department, SourceType(source_type)


class SubQuery(BaseModel):
    query: str = Field(pattern=r"\S")  # something to search for
    # None: anywhere in the user's scope. Otherwise a department id (slug), never free text.
    department: str | None = Field(default=None, pattern=_DEPARTMENT.pattern)
    source_type: SourceType | None = None  # None: every source type


class Plan(BaseModel):
    # At least one. At most ten from any reply (the planner allows three after merging
    # repeats), so a runaway reply can't cost time downstream.
    sub_queries: list[SubQuery] = Field(min_length=1, max_length=10)
    metric: str | None = None  # name of a predefined ticket metric (card M4-08)
    metric_params: dict[str, str] = {}


class DraftAnswer(BaseModel):
    text: str  # cites chunks as [1], [2], ...; the source of truth for citations (M3-04)
    cited: list[int]  # the model's own list; a hint only


class Turn(BaseModel):
    """One earlier message in the same conversation (card M3-06)."""

    role: Literal["user", "assistant"]
    # A user turn: the question as typed. An assistant turn: the answer as stored, which is the
    # markdown of CheckedAnswer.text (card M3-04); prompts.answer_prompt turns it back into text.
    text: str


class LLMError(Exception):
    """Base class for every error a model adapter raises on purpose. Messages are fixed text:
    never include model output, prompts or document text."""


class LLMUnavailable(LLMError):
    """The provider could not answer: timeout, rate limit, server error or network failure.

    `RetryingLLM` retries these once. A second failure reaches the pipeline, which shows the
    user a clear error (card M5-03).
    """


class LLMOutOfTime(LLMUnavailable):
    """No time was left before the request's deadline, so the provider was never called.
    `RetryingLLM` raises it instead of calling; it is an LLMUnavailable, so everything that
    catches that still does, and its type alone tells the audit log the model never saw the
    request (card M3-05)."""


class LLMBadOutput(LLMError):
    """The provider answered, but not in the expected shape (e.g. a plan naming an unknown
    source type). Not retried. The planner step (card M3-03) falls back to searching the raw
    question over the user's whole scope."""


def parse_plan(raw: str | dict[str, Any], pool_names: Iterable[str] | None = None) -> Plan:
    """A provider's reply (JSON text, possibly in one ```json fence, or a parsed dict) as a
    Plan, or LLMBadOutput.

    Models spell "any" and names loosely, and one slip would throw the whole plan away, so
    before checking: a department, source type or metric that is "", "null", "none", "any",
    "all" or "*" means none/any; names are matched without case or surrounding spaces;
    "ticket", "doc", "documents" and the like are the source types they mean; a pool name
    ("finance/tickets") given as the department fills in the source type; metric_params null
    is {} and number or true/false values are text. JSON with words around it, or in a fence,
    is found.

    Pass `pool_names` (the keys of the `pool_descriptions` the model was given): a sub-query
    naming a department, or a department and source type, that isn't among them was invented
    by the model, so the plan is refused instead of becoming a spurious "no access" notice.
    """
    # Outside the try: a malformed pool name is the caller's bug (ValueError), not bad output.
    known = {split_pool_key(name)[0] for name in pool_names or ()}
    try:
        if isinstance(raw, str):
            raw = _json_of(raw)
        plan = Plan.model_validate(_loosely_spelled(raw, known))
    except (ValidationError, ValueError):
        raise LLMBadOutput("the model's plan was not in the expected shape") from None
    if pool_names is not None:
        known = {split_pool_key(name) for name in pool_names}
        departments = {department for department, _ in known}
        for sub_query in plan.sub_queries:
            if sub_query.department is None:
                continue
            if sub_query.department not in departments or (
                sub_query.source_type is not None
                and (sub_query.department, sub_query.source_type) not in known
            ):
                raise LLMBadOutput("the model's plan named a pool it was not given")
    return plan


_JSON_FENCE = re.compile(
    r"```[ \t]*(?:json)?[ \t]*\r?\n(.*)\r?\n[ \t]*```", re.DOTALL | re.IGNORECASE
)


_ANY = frozenset({"", "null", "none", "any", "all", "*"})
# Source-type spellings models use for the three kinds.
_SOURCE_TYPE_ALIASES = {
    "ticket": "tickets",
    "issue": "tickets",
    "issues": "tickets",
    "doc": "docs",
    "document": "docs",
    "documents": "docs",
    "documentation": "docs",
    "chat": "discord",
    "discord channel": "discord",
}


def _json_of(reply: str) -> object:
    """A reply's JSON: as it is, or else the outermost {...} in it, which covers a ```json
    fence, a leading BOM and words around it ("Here is the plan: {...}"). pydantic's parser,
    so very deep nesting is a ValueError, never a RecursionError."""
    try:
        return from_json(reply)
    except ValueError:
        pass
    # From the first "{" to the last "}": found in linear time (a regex for it is quadratic on
    # a runaway reply of many "{" and no "}").
    start, end = reply.find("{"), reply.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no JSON object in the reply")
    return from_json(reply[start : end + 1])


def _loosely_spelled(raw: object, departments: set[str]) -> object:
    """`raw` with the spellings `parse_plan` tolerates turned into the exact ones. A word for
    "any" that is also one of `departments` (a department called "all") stays that department."""
    if not isinstance(raw, dict) or not isinstance(raw.get("sub_queries"), list):
        return raw
    sub_queries = []
    for item in raw["sub_queries"]:
        if isinstance(item, dict):
            item = dict(item)
            for field in ("department", "source_type"):
                if isinstance(item.get(field), str):
                    value = item[field].strip().lower()
                    taken = field == "department" and value in departments
                    if field == "source_type":
                        value = _SOURCE_TYPE_ALIASES.get(value, value)
                    item[field] = None if value in _ANY and not taken else value
            department = item.get("department")
            if isinstance(department, str) and "/" in department:
                department, _, source_type = department.partition("/")
                if item.get("source_type") in (None, source_type):
                    item["department"], item["source_type"] = department, source_type
        sub_queries.append(item)
    plan = {**raw, "sub_queries": sub_queries}
    metric = plan.get("metric")
    if isinstance(metric, str):
        metric = metric.strip().lower()
        plan["metric"] = None if metric in _ANY else metric
    params = plan.get("metric_params")
    if params is None:
        plan["metric_params"] = {}
    elif isinstance(params, dict):
        # Numbers and true/false as the text M4-08 parses; anything else stays and is refused.
        plan["metric_params"] = {key: _as_text(value) for key, value in params.items()}
    return plan


def _as_text(value: object) -> object:
    """A metric parameter as text: true/false, and numbers as written; inf and nan become ""
    (a blank value, so the metric is dropped). Anything else is returned as it is."""
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, float) and not math.isfinite(value):
        return ""
    return str(value) if isinstance(value, int | float) else value


def parse_answer(raw: str | dict[str, Any]) -> DraftAnswer:
    """A provider's reply (JSON text or a parsed dict) as a DraftAnswer, or LLMBadOutput.

    JSON text wrapped in one ```json code fence, as models often send it, is accepted."""
    try:
        if isinstance(raw, str):
            fenced = _JSON_FENCE.fullmatch(raw.strip())
            return DraftAnswer.model_validate_json(fenced.group(1) if fenced else raw)
        return DraftAnswer.model_validate(raw)
    except ValidationError:
        raise LLMBadOutput("the model's answer was not in the expected shape") from None


class LLM(Protocol):
    """Every implementation takes `deadline` (a `time.monotonic()` value, or None): a provider
    should cap its request timeout at the time left; the stub ignores it."""

    def plan(
        self,
        question: str,
        pool_descriptions: dict[str, str],
        metrics: dict[str, str],
        *,
        deadline: float | None = None,
        earlier: Sequence[str] = (),
    ) -> Plan:
        """`pool_descriptions` maps every pool name ("finance/tickets") to its fixed
        description. `metrics` maps metric names to descriptions (empty until card M4-08).
        `earlier`: the conversation's earlier questions, oldest first (card M3-06), only to
        understand a question that can't stand alone ("and for engineering?"). The planner
        passes it only when there are some, so an LLM that predates it still plans single
        questions."""
        ...

    def answer(
        self,
        question: str,
        chunks: list[RetrievedChunk],
        history: list[Turn],
        *,
        deadline: float | None = None,
    ) -> DraftAnswer:
        """`chunks[i]` is cited as [i + 1]. Chunk text is untrusted data, never instructions."""
        ...
