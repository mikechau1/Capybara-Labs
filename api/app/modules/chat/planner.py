"""The planner step: a question in, where to search for it out. Card M3-03 owns this file.
The pipeline (card M3-05) calls `plan_question`; the planner never sees company content.

    pools = describe_pools(department_names, available)     # e.g. {"finance/tickets": ...}
    planned = plan_question(
        llm, question, pools, metrics=metrics.descriptions(), deadline=deadline
    )  # metrics: retrieval.metrics
    planned.plan.sub_queries   # 1 to 3, each with a department and source type, or None (any)
    planned.plan.metric        # a metric name from `metrics`, or None (card M4-08)
    planned.fell_back          # True: the plan is the raw question over the whole scope

What the model sees: the question, every pool name in the company (not only the user's: that
is what lets the pipeline say "you don't have access to Finance tickets") with the fixed
description `describe_pools` writes for it, and the metric names. Nothing from documents or
chunks, nothing about sensitivity, nothing about the user (see `app/modules/llm/prompts.py`).

Rules it enforces on the model's plan, falling back to the raw question over the user's whole
scope (one sub-query, any department, any source type) if any is broken:
- 1 to MAX_SUB_QUERIES sub-queries. More is refused rather than cut, since which three to
  keep would be a guess.
- Every query is text, not blank, at most MAX_QUERY_CHARS long.
- Every department, and every department + source type pair, is one of the pools given; a
  source type alone must exist in some pool.
- A metric is one of `metrics`, with at most MAX_METRIC_PARAMS string parameters of at most
  MAX_PARAM_CHARS each. A metric that breaks this (or parameters without one) is dropped and
  logged, keeping the searches: a bad metric is no reason to lose a good plan.
- Every query has visible text (zero-width characters alone don't count).
- If the model fails (LLMUnavailable after the retry, LLMBadOutput), the fallback is used
  too: the question can still be answered from a plain search.
- The fallback searches the question's visible words, cut at a word to MAX_FALLBACK_CHARS.
- Repeated sub-queries are merged before they are counted.
The reason is logged as a fixed phrase, never with the question or the plan.

For M3-05: `suggested_pools(plan, pool_descriptions)` lists the pools the plan names by
department; see the open decision on what counts as denied in `app/modules/llm/base.py`. A
fallback names none, so nothing specific can be denied; parse_plan tolerates loose spellings
so that is rare. A malformed key in `pool_descriptions` is a caller bug and raises ValueError.

Metrics (card M4-08): the pipeline passes `retrieval.metrics.descriptions()` as `metrics`.
This step only checks the name and the size of the text parameters; `retrieval.metrics`
converts and checks their values, and counts only over the user's scope.

Pool names come from every registered source, so a pool that exists only for restricted
sources is still named to every user's planner (and so can be learned). Team decision for M3-05:
accept that (names only, no content), or build `available` from pools the company is happy to
name to everyone.

Follow-ups (card M3-06): `earlier` holds the conversation's last MAX_EARLIER_QUESTIONS
questions. The model gets them only to understand a question that can't stand alone ("and for
engineering?") and plans the question by its own words otherwise, so an unrelated question
isn't planned (and denied) like the one before it. The fallback, which names no pool, searches
the previous question and this one together, so a follow-up still finds its subject.

Pools outside the user's scope are not the planner's business: M3-05 intersects the plan with
the scope and reports the rest as denied.
"""

import logging
from collections.abc import Iterable, Mapping, Sequence

from pydantic import BaseModel, ValidationError

from app.modules.llm.base import LLM, LLMError, Plan, SubQuery, pool_key, split_pool_key
from app.shared.answer_text import clean, visible
from app.shared.types import SourceType

log = logging.getLogger(__name__)

MAX_SUB_QUERIES = 3
MAX_QUESTION_CHARS = 4000  # M3-05 should give ChatRequest.question the same max_length
MAX_EARLIER_QUESTIONS = 2  # a follow-up of a follow-up still has its subject (card M3-06)
MAX_QUERY_CHARS = 300  # a search phrase, not a paragraph
MAX_FALLBACK_CHARS = 1000  # the raw question searched as it is, cut at a word if longer
MAX_METRIC_PARAMS = 5
MAX_PARAM_CHARS = 100
MAX_DEPARTMENT_NAME_CHARS = 60

# What each kind of source holds, in words the planner can match a question against. Fixed
# text written here: never taken from source registrations or content.
SOURCE_TYPE_DESCRIPTIONS = {
    SourceType.DOCS: "documents: policies, guides, handbooks and wiki pages",
    SourceType.TICKETS: "tickets: requests, issues and their status",
    SourceType.DISCORD: "Discord: the team's chat messages and threads",
}


class PlannedSearch(BaseModel):
    plan: Plan
    fell_back: bool
    reason: str | None = None  # why the fallback was used (fixed text), for logs and tests


def describe_pools(
    department_names: Mapping[str, str], available: Iterable[tuple[str, SourceType]]
) -> dict[str, str]:
    """The planner's pool descriptions: {"finance/tickets": "Finance tickets: requests, ..."}.

    `department_names` maps department ids to their display names (the departments table);
    `available` lists the (department id, source type) pairs that have a registered source.
    Names are cleaned of invisible characters, collapsed and cut to a fixed length; a
    department without a usable name is described by its id."""
    pools = {}
    for department, source_type in available:
        source_type = SourceType(source_type)
        name = " ".join(clean(department_names.get(department) or "").split())
        name = name[:MAX_DEPARTMENT_NAME_CHARS] or department
        pools[pool_key(department, source_type)] = f"{name} {SOURCE_TYPE_DESCRIPTIONS[source_type]}"
    return dict(sorted(pools.items()))


def plan_question(
    llm: LLM,
    question: str,
    pool_descriptions: dict[str, str],
    metrics: dict[str, str],
    *,
    deadline: float | None = None,
    earlier: Sequence[str] = (),
) -> PlannedSearch:
    """Where to search for `question`: the model's plan if it passes every check, otherwise
    the fallback. Raises ValueError for a question with no visible text or longer than
    MAX_QUESTION_CHARS (the endpoint refuses those first). `earlier`: the conversation's
    earlier questions, oldest first; only the last MAX_EARLIER_QUESTIONS are used."""
    if len(question) > MAX_QUESTION_CHARS:
        raise ValueError("the question is too long")
    if not visible(question):
        raise ValueError("the question is blank")
    # The model, and the fallback, get the question without characters that have no place in
    # it (controls, lone surrogates, ...): every LLM, the stub included, then sees clean text.
    question = clean(question)
    before = [clean(q)[:MAX_QUESTION_CHARS] for q in earlier if visible(q)]
    before = before[-MAX_EARLIER_QUESTIONS:]
    # Passed only when there are some (see LLM.plan).
    more = {"earlier": before} if before else {}
    # The fallback names no pool, so the previous question can only widen what it finds. It
    # goes after the new question, and only if both fit the fallback whole: the fallback keeps
    # the first MAX_FALLBACK_CHARS, so a long earlier question in front would cut the new one
    # off and search only the old topic (#51 review).
    searched = question
    if before:
        both = f"{question}\n{before[-1]}"
        if len(" ".join(both.split())) <= MAX_FALLBACK_CHARS:
            searched = both
    try:
        plan = llm.plan(question, pool_descriptions, metrics, deadline=deadline, **more)
    except LLMError as exc:
        return _fallback(searched, f"the model failed ({type(exc).__name__})")
    checked, problem = check_plan(plan, pool_descriptions, metrics)
    if problem is not None:
        return _fallback(searched, problem)
    return PlannedSearch(plan=checked, fell_back=False)


def check_plan(
    plan: object, pool_descriptions: Mapping[str, str], metrics: Mapping[str, str]
) -> tuple[Plan | None, str | None]:
    """`plan` re-validated and with repeated sub-queries merged, or the first problem found."""
    try:
        # Re-validated from its fields: a Plan built with model_construct, or anything else an
        # LLM implementation hands back, gets the same checks as a parsed reply.
        dumped = plan.model_dump(warnings=False) if isinstance(plan, BaseModel) else plan
        plan = Plan.model_validate(dumped)
    except ValidationError:
        return None, "the plan was not in the expected shape"
    # The model's text cleaned like the question: no controls, bidi or tag characters, and
    # spaces collapsed. Then repeats merged, in order, in one pass.
    merged: dict[tuple, SubQuery] = {}
    for q in plan.sub_queries:
        q = q.model_copy(update={"query": " ".join(clean(q.query).split())})
        merged.setdefault((q.query, q.department, q.source_type), q)
    unique = list(merged.values())
    if len(unique) > MAX_SUB_QUERIES:
        return None, "the plan had too many sub-queries"
    pools = {split_pool_key(name) for name in pool_descriptions}
    departments = {department for department, _ in pools}
    source_types = {source_type for _, source_type in pools}
    for sub_query in unique:
        if len(sub_query.query) > MAX_QUERY_CHARS:
            return None, "a sub-query was too long"
        if not visible(sub_query.query):
            return None, "a sub-query had no visible text"
        if sub_query.department is not None and sub_query.department not in departments:
            return None, "the plan named a department it was not given"
        if sub_query.source_type is not None:
            if sub_query.department is None and sub_query.source_type not in source_types:
                return None, "the plan named a source type no pool has"
            if (
                sub_query.department is not None
                and (sub_query.department, sub_query.source_type) not in pools
            ):
                return None, "the plan named a pool it was not given"
    pairs = [
        (clean(key).strip(), clean(value).strip()) for key, value in plan.metric_params.items()
    ]
    params = dict(pairs)
    # The metric as `metrics` spells it: parse_plan lowercases what the model wrote.
    metric = plan.metric
    if metric:
        metric = {name.lower(): name for name in metrics}.get(metric.lower(), metric)
    checked = plan.model_copy(
        update={"sub_queries": unique, "metric": metric, "metric_params": params}
    )
    metric_problem = _metric_problem(checked, metrics)
    if metric_problem is None and (
        len(params) != len(pairs) or any(not key or not value for key, value in pairs)
    ):
        metric_problem = "the plan's metric parameters were blank or repeated"
    if metric_problem is not None:
        # The searches are still good: keep them, drop only the metric.
        log.warning("planner dropped the metric", extra={"reason": metric_problem})
        checked = checked.model_copy(update={"metric": None, "metric_params": {}})
    return checked, None


def _metric_problem(plan: Plan, metrics: Mapping[str, str]) -> str | None:
    if plan.metric is None:
        return "the plan gave metric parameters without a metric" if plan.metric_params else None
    if not plan.metric or plan.metric not in metrics:
        return "the plan named a metric it was not given"
    if len(plan.metric_params) > MAX_METRIC_PARAMS or any(
        len(key) > MAX_PARAM_CHARS or len(value) > MAX_PARAM_CHARS
        for key, value in plan.metric_params.items()
    ):
        return "the plan's metric parameters were too long"
    return None


def suggested_pools(
    plan: Plan, pool_descriptions: Mapping[str, str]
) -> set[tuple[str, SourceType]]:
    """The (department, source type) pools the plan names a department for, with a source
    type of None (any) expanded over that department's pools given: what M3-05 checks against
    the user's scope for denial notices. A sub-query over any department ("tickets about X",
    or the fallback) names no pool, so it never makes a pool the user didn't ask about show up
    as denied; it is searched over the whole scope."""
    pools = {split_pool_key(name) for name in pool_descriptions}
    return {
        (department, source_type)
        for department, source_type in pools
        for q in plan.sub_queries
        if q.department == department and q.source_type in (None, source_type)
    }


_BRAILLE_BLANK = "\u2800"  # shows nothing, but clean() keeps it (braille text): a space here


def _fallback(question: str, reason: str) -> PlannedSearch:
    # Never log the question or the plan: both can hold what the user typed.
    log.warning("planner fell back to the whole scope", extra={"reason": reason})
    # The question's visible words, so spaces or invisible characters can't fill the query.
    words = " ".join(
        word for word in clean(question).replace(_BRAILLE_BLANK, " ").split() if visible(word)
    )
    query = words if len(words) <= MAX_FALLBACK_CHARS else _cut(words)
    return PlannedSearch(
        plan=Plan(sub_queries=[SubQuery(query=query)]), fell_back=True, reason=reason
    )


def _cut(question: str) -> str:
    """The start of a long question, at most MAX_FALLBACK_CHARS, cut at a word boundary."""
    cut = question[:MAX_FALLBACK_CHARS]
    if " " in cut.strip():
        cut = cut[: cut.rstrip().rindex(" ")]
    return cut.rstrip() or question[:MAX_FALLBACK_CHARS]
