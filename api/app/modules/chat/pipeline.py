"""The fixed question-answering pipeline. Card M3-05 owns this file.

`POST /chat` calls `answer_question`. The steps always run in this order, and the LLM never
chooses what runs next:

1. Resolve the user's scope              policies.service.scope_for        (M2-02)
2. Plan                                  chat.planner.plan_question        (M3-03)
3. Decide the denied pools from the plan alone, before any search          (here)
4. Retrieve, only inside the scope       retrieval.gateway.search          (M2-07)
   and count, if the plan names a metric  retrieval.metrics.compute         (M4-08)
5. Answer and check the citations        chat.answering.answer_from_chunks (M3-04)
6. Write the audit event and commit it with the request                    (M3-07)

Denied pools (step 3). The planner names (department, source type) pools; `suggested_pools`
lists them. A suggested pool is denied when the user can't read its *internal* level. Everyone
reads public everywhere, so "can't read any level" would never deny anything; "can't read
restricted" would flag every member's own department and tell them restricted data exists.
Internal is what the demo shows: an Engineering member asking about Finance docs is told "you
don't have access to Finance docs" and gets only Finance's public documents. The decision
uses the plan and the scope only, so it is made before any company data is read. Pool names
come from every registered source (the planner sees all names, never content; see
chat/planner.py for that trade-off).

Retrieval (step 4). Each sub-query is searched in the scope's pools that match its department
and source type (or the whole scope when it names neither); the gateway intersects again, so a
pool outside the scope can never be searched. The lists are merged by rank, one from each in
turn, without repeats, up to MAX_CHUNKS. The audit event's `pools_searched` holds a named
sub-query's pools, but for one that named nothing only the pools its chunks came from
(`_searched`), so an untargeted question reaches only the owners whose data it read.

Ticket metrics (step 4, card M4-08). The planner is given the predefined metrics and may name
one with text parameters; `metrics.compute` checks them and counts only the tickets the user's
scope can read. A bad metric or an unreachable ticket system drops the metric (logged) and
keeps the searches. Each department counted becomes a source, ahead of the retrieved chunks,
which the answer cites like any other; an answer that cites one ends with METRIC_NOTE. A
department the metric asks about whose tickets the user can't read at all is never counted
(no zero): it is denied, like a pool the plan names. Metric sources have no chunk or document
ids, so the audit event records the metric in `detail` and its pools in pools_used.

Status. "answered" when there were chunks to answer from; "no_access" when nothing was found
but some suggested pools were denied (the answer says so, and `denied` lists them, so the page
can offer "Request access", M4-05); "nothing_found" otherwise.

Audit (step 6). Every request that reached retrieval writes one "chat" event: the question,
the pools searched, denied and used, the chunks retrieved and cited, and the grants the answer
relied on. It is committed with the request; if writing it fails, the request fails. If the
answer step fails, the event is still written (status "failed", and `error`: the error's type
only; LLMOutOfTime means the model was never called, as no time was left) before the error is
returned, because the chunks may have reached the model. Then a broad sub-query's pools are
recorded only if the model was called. If that record can't be written either, the answer's
error is still the one raised, and the audit failure is logged. Its departments
are the asker's plus those of the pools searched and used, never one that was only denied; a
sub-query that named no department records only where the chunks sent came from (`_searched`).

Conversations (card M3-06, chat/conversations.py): the request's conversation is continued, or
a new one started (also when the user's access changed since it began: then it is closed). Its
earlier turns go to the answer step as `history`. The planner sees only one question, so a
follow-up ("and for engineering?") is planned together with the previous question. The question
and the answer shown are stored with the audit event, in the same commit.
"""

import logging
from collections.abc import Iterable, Sequence
from datetime import datetime
from itertools import zip_longest

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.modules.audit.schemas import AuditEventCreate, ChunkRef
from app.modules.audit.writer import record
from app.modules.chat.answering import answer_from_chunks
from app.modules.chat.conversations import add_turn, earlier_turns, open_conversation
from app.modules.chat.planner import (
    MAX_QUESTION_CHARS,
    describe_pools,
    plan_question,
    suggested_pools,
)
from app.modules.chat.schemas import ChatRequest, ChatResponse, DeniedPool
from app.modules.llm.base import LLM, LLMError, LLMOutOfTime, Plan, SubQuery, Turn
from app.modules.policies.scope import Scope
from app.modules.policies.service import scope_for
from app.modules.retrieval import metrics
from app.modules.retrieval.gateway import RetrievedChunk, search
from app.modules.retrieval.metrics import MetricError, MetricResult
from app.modules.sources.connectors.base import ConnectorError
from app.modules.sources.models import Department, Source
from app.shared.answer_text import Segment, to_markdown
from app.shared.types import Pool, Principal, Sensitivity, SourceType

log = logging.getLogger(__name__)

MAX_CHUNKS = 8  # chunks sent to the answer step, across all sub-queries
# Ticket counts sent with them, one per department: at most half, so searches always have room.
MAX_METRIC_SOURCES = MAX_CHUNKS // 2
NO_ACCESS = (
    "You don't have access to the sources that could answer this question. They are listed below."
)
METRIC_NOTE = "Ticket counts include only the tickets you have access to."


class ChatFailed(Exception):
    """The model failed after retrieval. The failed chat's audit event is committed, unless the
    database failed too (then the failure is logged as "failed chat could not be audited")."""


def answer_question(
    db: Session,
    llm: LLM,
    principal: Principal,
    request: ChatRequest,
    *,
    now: datetime | None = None,
    deadline: float | None = None,
) -> ChatResponse:
    scope = scope_for(db, principal, now)
    conversation = open_conversation(
        db, principal, scope, request.conversation_id, request.question
    )
    history = earlier_turns(db, conversation)
    pools = describe_pools(*_registered_pools(db))
    planned = plan_question(
        llm,
        _planning_question(request.question, history),
        pools,
        metrics=metrics.descriptions(),
        deadline=deadline,
    )
    counted = _count(db, scope, principal.department, planned.plan, now, deadline)

    suggested = suggested_pools(planned.plan, pools)
    if counted is not None:
        asked = counted.params.get("department")
        suggested |= {(d, SourceType.TICKETS) for d in [*counted.unreadable, asked] if d}
    denied = sorted(
        (department, source_type)
        for department, source_type in suggested
        if not scope.allows(department, source_type, Sensitivity.INTERNAL)
    )
    targets = [_targets(scope, q) for q in planned.plan.sub_queries]
    runs = [
        (q, target)
        for q, target in zip(planned.plan.sub_queries, targets, strict=True)
        if target is None or target
    ]
    found = [search(db, scope, q.query, target, k=MAX_CHUNKS) for q, target in runs]
    metric_sources = counted.sources() if counted is not None else []
    chunks = metric_sources + _merge(found)[: max(0, MAX_CHUNKS - len(metric_sources))]
    sent = [c for c in chunks if c not in metric_sources]  # the chunks the model is given
    searched, searched_broadly = _searched(scope, runs, sent)
    # The pools a count read are read whether or not the answer cites it.
    counted_pools: frozenset[Pool] = frozenset()
    if counted is not None:
        counted_pools = frozenset().union(*(c.pools for c in counted.counts))
    searched |= counted_pools

    event = {
        "question": request.question,
        "pools_searched": sorted(searched, key=_pool_order),
        "pools_denied": [
            Pool(department=d, source_type=t, sensitivity=s)
            for d, t in denied
            for s in (Sensitivity.INTERNAL, Sensitivity.RESTRICTED)
            if not scope.allows(d, t, s)
        ],
        "chunks_retrieved": [_ref(c) for c in chunks if c not in metric_sources],
        # The asker's own; `record` adds those of the pools searched and used. Never a
        # department that was only denied: a planner's guess must not show the question to
        # that department's owner (audit/models.py).
        "departments": [principal.department],
    }
    detail = {
        "fell_back": planned.fell_back,
        "sub_queries": len(planned.plan.sub_queries),
        "conversation_id": str(conversation.id),
    }
    if searched_broadly:
        detail["pools_searched_broadly"] = searched_broadly
    if counted is not None:
        detail["metric"] = {
            "name": counted.metric,
            "params": counted.params,
            "departments_counted": [c.department for c in counted.counts],
        }

    if not chunks and denied:
        status, text, sources, cited = (
            "no_access",
            to_markdown([Segment("text", NO_ACCESS)]),
            [],
            [],
        )
    else:
        try:
            checked = answer_from_chunks(llm, request.question, chunks, history, deadline=deadline)
        except Exception as exc:
            # The chunks may have reached the model: keep a record, whatever failed, then fail
            # the request. `error` tells a call that failed from one never made (no time left).
            failed = detail | {"status": "failed", "error": _error(exc)}
            failed_event = event
            if isinstance(exc, LLMOutOfTime):
                # The model was never called, so no chunk reached it: a broad sub-query records
                # nothing, as when it finds nothing (#45 review). Named and counted pools stay.
                named, _ = _searched(scope, runs, [])
                failed_event = event | {
                    "pools_searched": sorted(named | counted_pools, key=_pool_order)
                }
            just_started = conversation.message_count == 0
            if just_started:  # deleted below, so the event can't point at it
                del failed["conversation_id"]
            try:
                _audit(db, principal, scope, failed_event, [], counted, failed)
                if just_started:  # don't leave an empty conversation behind
                    db.delete(conversation)
                db.commit()
            except SQLAlchemyError as audit_exc:
                # The database failed too (the connection dropped during the model call, say):
                # the answer's failure is still what the caller hears about (#45 review). Only
                # database errors: a bug in building the record (a validation error) surfaces as
                # before. Logged by type and SQLSTATE, never the message, which can quote the
                # question.
                log.error(
                    "failed chat could not be audited",
                    extra={"error": _error(audit_exc), "sqlstate": _sqlstate(audit_exc)},
                )
                try:
                    db.rollback()
                except SQLAlchemyError as rollback_exc:  # a dead connection can't roll back
                    log.warning(
                        "rollback after a failed audit failed",
                        extra={"error": type(rollback_exc).__name__},
                    )
            log.warning("chat answer failed", extra={"error": type(exc).__name__})
            if isinstance(exc, LLMError):
                raise ChatFailed from None
            raise exc
        status, text, sources, cited = (
            checked.status,
            checked.text,
            checked.sources,
            checked.cited,
        )
        if any(c in metric_sources for c in cited):
            text = f"{text}\n\n{to_markdown([Segment('text', METRIC_NOTE)])}"

    response = ChatResponse(
        conversation_id=str(conversation.id),
        answer=text,
        sources=sources,
        denied=[DeniedPool(department=d, source_type=t) for d, t in denied],
        status=status,
    )
    # Stored first: if the conversation was closed meanwhile, the turn went into a new one,
    # and both the response and the audit event must name that one.
    stored_in = add_turn(db, conversation, request.question, response)
    if stored_in.id != conversation.id:
        response = response.model_copy(update={"conversation_id": str(stored_in.id)})
        detail["conversation_id"] = str(stored_in.id)
    _audit(db, principal, scope, event, cited, counted, detail | {"status": status})
    db.commit()
    return response


def _planning_question(question: str, history: list[Turn]) -> str:
    """The question for the planner: with the previous question in front, so a follow-up such
    as "and for engineering?" is planned with what it follows. Alone if together they'd be
    longer than the planner takes."""
    previous = next((t.text for t in reversed(history) if t.role == "user"), None)
    if previous is None:
        return question
    combined = f"{previous}\n{question}"
    return combined if len(combined) <= MAX_QUESTION_CHARS else question


def _count(
    db: Session,
    scope: Scope,
    department: str,
    plan: Plan,
    now: datetime | None,
    deadline: float | None,
) -> MetricResult | None:
    """The plan's metric, counted over the user's scope, or None (no metric, or dropped). At
    most MAX_METRIC_SOURCES departments are counted, so the counts can't crowd the searches
    out: the asker's own first, then by name. The rest aren't queried, and each count's text
    names them, so the model knows the list is partial (retrieval.metrics.compute)."""
    if plan.metric is None:
        return None
    try:
        counted = metrics.compute(
            db,
            scope,
            plan.metric,
            plan.metric_params,
            now=now,
            deadline=deadline,
            max_departments=MAX_METRIC_SOURCES,
            prefer=department,
        )
    except MetricError as exc:  # fixed text, never a parameter value
        log.warning("metric dropped", extra={"reason": str(exc)})
        return None
    except ConnectorError as exc:  # safe to show by contract (card M4-07)
        log.warning("metric dropped: the ticket system can't be read", extra={"reason": str(exc)})
        return None
    if counted.omitted:
        log.info(
            "metric limited to the first departments",
            extra={"counted": len(counted.counts), "omitted": len(counted.omitted)},
        )
    return counted


def _searched(
    scope: Scope, runs: list[tuple[SubQuery, list[Pool] | None]], sent: list[RetrievedChunk]
) -> tuple[frozenset[Pool], int]:
    """The pools the audit event records as searched, and how many pools broad sub-queries
    searched. A sub-query that named a department records the pools it searched, whatever it
    found: the question named that department. One that named none (nothing, or only a source
    type) searched every department's pools; recording all of them would show the question to
    every department's owner. So for those only the pools of the chunks sent to the model are
    recorded, and `detail` says how many pools they searched, so the event still tells how wide
    the search was."""
    named: set[Pool] = set()
    broad: set[Pool] = set()
    for query, target in runs:
        if query.department is not None and target is not None:
            named |= set(target)
        else:
            broad |= set(target) if target is not None else set(scope.pools)
    return frozenset(named | {chunk.pool for chunk in sent}), len(broad)


def _sqlstate(exc: SQLAlchemyError) -> str | None:
    """The database's error code (e.g. 08006 for a dropped connection), or None."""
    code = getattr(getattr(exc, "orig", None), "sqlstate", None)
    return code if isinstance(code, str) else None


def _error(exc: Exception) -> str:
    """What ended the request, for the audit event: the error's type only, never its message,
    which an adapter could one day fill with provider text and the table can't forget. The type
    is enough: LLMOutOfTime means the model was never called (no time was left)."""
    return type(exc).__name__


def _registered_pools(db: Session) -> tuple[dict[str, str], list[tuple[str, SourceType]]]:
    """Department names, and every (department, source type) that has a registered source."""
    names = dict(db.execute(select(Department.id, Department.name)).tuples().all())
    available = db.execute(select(Source.department_id, Source.source_type).distinct()).tuples()
    return names, sorted(available.all())


def _targets(scope: Scope, query: SubQuery) -> list[Pool] | None:
    """The scope's pools a sub-query may search: None (the whole scope) when it names no
    department or source type, otherwise the matching pools, which may be none at all."""
    if query.department is None and query.source_type is None:
        return None
    return [
        pool
        for pool in scope.pools
        if query.department in (None, pool.department)
        and query.source_type in (None, pool.source_type)
    ]


def _merge(lists: Sequence[list[RetrievedChunk]]) -> list[RetrievedChunk]:
    """The best of each list in turn, without repeats, up to MAX_CHUNKS."""
    merged: dict[str, RetrievedChunk] = {}
    for rank in zip_longest(*lists):
        for chunk in rank:
            if chunk is not None and chunk.chunk_id not in merged:
                merged[chunk.chunk_id] = chunk
    return list(merged.values())[:MAX_CHUNKS]


def _ref(chunk: RetrievedChunk) -> ChunkRef:
    return ChunkRef(
        chunk_id=chunk.chunk_id,
        document_id=chunk.document_id,
        department=chunk.department,
        source_type=chunk.source_type,
        sensitivity=chunk.sensitivity,
    )


def _pool_order(pool: Pool) -> tuple[str, str, str]:
    return pool.department, pool.source_type.value, pool.sensitivity.value


def _audit(
    db: Session,
    principal: Principal,
    scope: Scope,
    event: dict,
    cited: Iterable[RetrievedChunk],
    counted: MetricResult | None,
    detail: dict,
) -> None:
    cited = list(cited)
    counts = {c.chunk_id for c in counted.sources()} if counted is not None else set()
    used_pools: set[Pool] = set()
    for chunk in cited:
        # A count covers every level it counted; its own pool is only the highest of them.
        used_pools |= counted.pools_for(chunk) if chunk.chunk_id in counts else {chunk.pool}
    used = sorted(used_pools, key=_pool_order)
    record(
        db,
        AuditEventCreate.by(
            principal,
            "chat",
            **event,
            pools_used=used,
            chunks_cited=[_ref(c) for c in cited if c.chunk_id not in counts],
            grant_ids=sorted(scope.grants_for(used)),
            detail=detail,
        ),
    )
