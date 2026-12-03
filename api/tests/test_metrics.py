"""Card M4-08: counting questions get a number, counted only over tickets the user can read.

The tickets are the mock ticketing system's seed tickets (card M4-07), loaded into the test
database by the `ticket_system` fixture and registered by the seed. The expected counts are
worked out here from the tickets themselves and the access rule in seed/INVENTORY.md, written
out by hand, not by asking `resolve_scope`:

    Without grants, a member reads public everywhere plus their own department's internal pool;
    a manager or owner also reads their own department's restricted pool.
"""

import logging
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.modules.audit.models import AuditEvent
from app.modules.auth.dev_users import DEV_USERS
from app.modules.chat import pipeline
from app.modules.chat.schemas import ChatRequest
from app.modules.llm.base import DraftAnswer
from app.modules.llm.stub import StubLLM
from app.modules.policies.scope import Scope
from app.modules.policies.service import scope_for
from app.modules.retrieval import metrics
from app.modules.retrieval.metrics import (
    METRIC_ID_PREFIX,
    MetricError,
    compute,
    descriptions,
    parse,
)
from app.modules.sources import pipeline as ingestion
from app.modules.sources.connectors.base import ConnectorError
from app.modules.sources.models import Source
from app.modules.sources.seed import seed
from app.shared.answer_text import plain_text
from app.shared.types import Pool, Principal, Role, Sensitivity, SourceType
from tests import factories as make
from tests.test_tickets_connector import on

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
USERS = sorted(DEV_USERS)


@pytest.fixture
def company(db: Session, ticket_system: str) -> Session:
    seed(db)
    return db


def may_read(user: Principal, department: str, level: str) -> bool:
    """The inventory's rule, as written there."""
    if level == "public":
        return True
    if department != user.department:
        return False
    return level == "internal" or user.role in (Role.MANAGER, Role.OWNER)


def tickets(db: Session) -> list[dict]:
    return [dict(r) for r in db.execute(text("SELECT * FROM ticketing.tickets")).mappings()]


def expected(db: Session, user: Principal, keep=lambda t: True, by: str | None = None) -> dict:
    """{department: {group: count}} over the tickets `user` may read and `keep` keeps."""
    found: dict[str, dict[str, int]] = {}
    for t in tickets(db):
        if not keep(t) or not may_read(user, t["department"], t["sensitivity"] or "restricted"):
            continue
        group = t[by] if by else "total"
        counts = found.setdefault(t["department"], {})
        counts[group] = counts.get(group, 0) + 1
    return found


def counted(result, by: str | None = None) -> dict:
    """The same shape from a MetricResult, dropping zero groups."""
    shaped = {}
    for count in result.counts:
        groups = dict(count.groups) if by else {"total": count.total}
        shaped[count.department] = {g: n for g, n in groups.items() if n}
    return {d: g for d, g in shaped.items() if g}


def count_for(db: Session, username: str, name: str, **params: str):
    return compute(db, scope_for(db, DEV_USERS[username]), name, params, now=NOW)


# Done when: the same counting question gives different numbers for different access


def test_the_same_question_gives_different_numbers_for_different_access(company):
    totals = {
        user: count_for(company, user, "ticket_count_by_status", department="finance")
        .counts[0]
        .total
        for user in ("fin.owner", "fin.member", "eng.member")
    }
    # 12 Finance tickets: 4 public, 5 internal, 3 restricted (seed/tickets/tickets.sql).
    assert totals == {"fin.owner": 12, "fin.member": 9, "eng.member": 4}


@pytest.mark.parametrize("username", USERS)
@pytest.mark.parametrize(
    ("name", "params", "by", "keep"),
    [
        ("ticket_count_by_status", {}, "status", lambda t: True),
        (
            "ticket_count_by_status",
            {"priority": "urgent"},
            "status",
            lambda t: t["priority"] == "urgent",
        ),
        ("ticket_count_by_priority", {}, "priority", lambda t: True),
        (
            "ticket_count_by_priority",
            {"status": "unresolved"},
            "priority",
            lambda t: t["status"] in ("open", "in_progress"),
        ),
        ("ticket_count_by_department", {}, None, lambda t: True),
        (
            "ticket_count_by_department",
            {"status": "done"},
            None,
            lambda t: t["closed_at"] is not None,
        ),
        (
            "tickets_opened_or_closed",
            {"event": "opened", "days": "30"},
            None,
            lambda t: NOW - timedelta(days=30) <= t["created_at"] < NOW,
        ),
        (
            "tickets_opened_or_closed",
            {"event": "closed", "days": "14"},
            None,
            lambda t: (
                t["closed_at"] is not None and NOW - timedelta(days=14) <= t["closed_at"] < NOW
            ),
        ),
    ],
)
def test_every_metric_counts_exactly_the_tickets_the_user_may_read(
    company, username, name, params, by, keep
):
    result = count_for(company, username, name, **params)
    assert counted(result, by) == expected(company, DEV_USERS[username], keep, by)


def test_the_count_says_which_levels_it_covers(company):
    [source] = count_for(
        company, "eng.member", "ticket_count_by_status", department="finance"
    ).sources()
    assert source.document_title == "Ticket count: Finance (ticket_count_by_status)"
    assert "Counted: public tickets only, the ones you can read." in source.text
    assert "Not counted: internal and restricted tickets." in source.text
    assert "Open: 1.\nIn progress: 0.\nResolved: 1.\nClosed: 2.\nTotal: 4." in source.text
    assert source.chunk_id.startswith(METRIC_ID_PREFIX)
    assert (source.department, source.source_type) == ("finance", SourceType.TICKETS)


def test_a_count_spans_departments_one_source_each(company):
    result = count_for(company, "fin.member", "ticket_count_by_department")
    assert [s.department for s in result.sources()] == ["engineering", "finance"]
    assert result.pools_for(result.sources()[1]) == {
        Pool(department="finance", source_type=SourceType.TICKETS, sensitivity=level)
        for level in (Sensitivity.PUBLIC, Sensitivity.INTERNAL)
    }


@pytest.mark.parametrize(
    ("default", "fin_member_sees_it"), [(None, False), (Sensitivity.INTERNAL, True)]
)
def test_an_unlabelled_ticket_is_counted_at_the_level_ingestion_gives_it(
    company, default, fin_member_sees_it
):
    company.execute(
        text(
            "INSERT INTO ticketing.tickets (id, department, sensitivity, status, priority, title, "
            "created_at, updated_at) VALUES ('FIN-9001', 'finance', NULL, 'open', 'low', "
            "'Unlabelled', now(), now())"
        )
    )
    source = company.scalar(select(Source).where(Source.name == "finance-tickets"))
    source.default_sensitivity = default
    company.flush()
    # Counted inside the test's transaction, where the new ticket exists.
    result = compute(
        company,
        scope_for(company, DEV_USERS["fin.member"]),
        "ticket_count_by_status",
        {"department": "finance"},
        connect=on(company),
    )
    assert result.counts[0].total == 9 + fin_member_sees_it


# Done when: no access to a department's tickets gives the denial notice, not a zero


def test_a_department_the_user_cant_read_at_all_is_not_counted(company):
    engineering_only = Scope(
        pools=frozenset(
            Pool(department="engineering", source_type=t, sensitivity=s)
            for t in SourceType
            for s in Sensitivity
        )
    )
    result = compute(company, engineering_only, "ticket_count_by_status", {}, now=NOW)
    assert [c.department for c in result.counts] == ["engineering"]
    assert result.unreadable == ("finance",)
    assert "finance" not in {s.department for s in result.sources()}


# Done when: unknown metric names or bad parameters are rejected


@pytest.mark.parametrize(
    ("name", "params"),
    [
        ("drop_table_tickets", {}),
        ("TICKET_COUNT_BY_STATUS", {}),  # the planner matches case; this module doesn't
        ("ticket_count_by_status", {"colour": "red"}),
        ("ticket_count_by_status", {"priority": "critical"}),
        ("ticket_count_by_status", {"department": "finance; DROP TABLE tickets"}),
        ("ticket_count_by_priority", {"status": "reopened"}),
        ("tickets_opened_or_closed", {}),  # event is required
        ("tickets_opened_or_closed", {"event": "opened", "days": "0"}),
        ("tickets_opened_or_closed", {"event": "opened", "days": "366"}),
        ("tickets_opened_or_closed", {"event": "opened", "days": "30.5"}),
        ("tickets_opened_or_closed", {"event": "opened", "days": "1e3"}),
        ("tickets_opened_or_closed", {"event": "deleted"}),
        ("ticket_count_by_department", {"department": "finance"}),
    ],
)
def test_unknown_metrics_and_bad_parameters_are_rejected(company, name, params):
    with pytest.raises(MetricError) as raised:
        compute(company, scope_for(company, DEV_USERS["fin.member"]), name, params)
    message = str(raised.value).replace(name, "")  # the metric's own name may be in it
    for value in params.values():
        assert value not in message  # never echoes what the model sent


def test_a_department_without_tickets_is_rejected(company):
    with pytest.raises(MetricError):
        count_for(company, "fin.member", "ticket_count_by_status", department="marketing")


@pytest.mark.parametrize(
    ("name", "params", "checked"),
    [
        ("ticket_count_by_status", {"department": " Finance "}, {"department": "finance"}),
        ("ticket_count_by_priority", {"status": "In progress"}, {"status": "in_progress"}),
        ("tickets_opened_or_closed", {"event": "Resolved", "days": "7"}, {"event": "closed"}),
    ],
)
def test_parameters_are_read_the_way_a_model_writes_them(name, params, checked):
    _, parsed = parse(name, params)
    assert parsed.model_dump(include=set(checked)) == checked


def test_only_a_scope_from_scope_for_is_accepted(company):
    with pytest.raises(TypeError):
        compute(company, frozenset(), "ticket_count_by_status", {})


def test_the_planner_is_told_every_metric_with_fixed_descriptions():
    assert set(descriptions()) == set(metrics.METRICS)
    assert 3 <= len(descriptions()) <= 5


def test_an_unreachable_ticket_system_raises_a_connector_error(company, monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("TICKETS_DATABASE_URL", "postgresql+psycopg://r:pw@127.0.0.1:1/ticketing")
    get_settings.cache_clear()
    with pytest.raises(ConnectorError):
        count_for(company, "fin.member", "ticket_count_by_status")


# Through the chat pipeline


class Counting(StubLLM):
    """The stub's plan, plus the metric a real model would pick for a counting question."""

    def __init__(self, metric: str, params: dict[str, str]) -> None:
        super().__init__()
        self.metric, self.params = metric, params

    def plan(self, question, pool_descriptions, metrics, *, deadline=None):
        plan = super().plan(question, pool_descriptions, metrics, deadline=deadline)
        return plan.model_copy(update={"metric": self.metric, "metric_params": self.params})


@pytest.fixture
def ingested(company: Session) -> Session:
    for src in company.scalars(select(Source).where(Source.source_type == SourceType.TICKETS)):
        ingestion.ingest_source(company, src, ingestion.connector_for(src))
    return company


def ask(db, username, llm, question="How many open Finance tickets are there?"):
    return pipeline.answer_question(db, llm, DEV_USERS[username], ChatRequest(question=question))


def the_chat_event(db: Session) -> AuditEvent:
    """The one chat event the test's question wrote (everything is rolled back after a test)."""
    return db.scalars(
        select(AuditEvent)
        .where(AuditEvent.type == "chat")
        .execution_options(populate_existing=True)
    ).one()


def test_a_counting_question_is_answered_with_a_cited_count(ingested):
    llm = Counting("ticket_count_by_status", {"department": "finance"})
    response = ask(ingested, "fin.member", llm)
    assert response.status == "answered"
    assert response.sources[0].title == "Ticket count: Finance (ticket_count_by_status)"
    assert "Total: 9." in plain_text(response.answer)  # the stub repeats what it cites
    assert plain_text(response.answer).endswith(pipeline.METRIC_NOTE)
    # The planner was offered the metrics, by name and fixed description.
    assert llm.calls[0].arguments["metrics"] == descriptions()

    event = the_chat_event(ingested)
    assert event.detail["metric"] == {
        "name": "ticket_count_by_status",
        "params": {"department": "finance"},
        "departments_counted": ["finance"],
    }
    used = {(p["department"], p["source_type"], p["sensitivity"]) for p in event.pools_used}
    assert {("finance", "tickets", "public"), ("finance", "tickets", "internal")} <= used
    assert all(not str(c["chunk_id"]).startswith(METRIC_ID_PREFIX) for c in event.chunks_cited)


def test_two_users_asking_the_same_question_get_different_counts(ingested):
    llm = lambda: Counting("ticket_count_by_status", {"department": "finance"})  # noqa: E731
    owner = ask(ingested, "fin.owner", llm())
    engineer = ask(ingested, "eng.member", llm())
    assert "Total: 12." in plain_text(owner.answer)
    assert "Total: 4." in plain_text(engineer.answer)
    # The engineer also gets the denial notice for Finance tickets above public.
    assert [(d.department, d.source_type) for d in engineer.denied] == [
        ("finance", SourceType.TICKETS)
    ]


def test_no_access_at_all_gives_the_denial_notice_not_a_zero(ingested, monkeypatch):
    engineering_only = Scope(
        pools=frozenset(
            Pool(department="engineering", source_type=t, sensitivity=s)
            for t in SourceType
            for s in Sensitivity
        )
    )
    monkeypatch.setattr(pipeline, "scope_for", lambda db, user, now=None: engineering_only)
    response = ask(
        ingested, "eng.member", Counting("ticket_count_by_status", {"department": "finance"})
    )
    assert response.status == "no_access"
    assert plain_text(response.answer) == pipeline.NO_ACCESS
    assert [(d.department, d.source_type) for d in response.denied] == [
        ("finance", SourceType.TICKETS)
    ]
    assert response.sources == []


@pytest.mark.parametrize(
    ("metric", "params"),
    [
        ("drop_table_tickets", {}),
        ("tickets_opened_or_closed", {"event": "opened", "days": "forever"}),
    ],
)
def test_a_bad_metric_is_dropped_and_the_searches_still_answer(ingested, caplog, metric, params):
    with caplog.at_level(logging.WARNING):
        response = ask(ingested, "fin.member", Counting(metric, params))
    assert response.status == "answered"
    assert not any(s.title.startswith("Ticket count") for s in response.sources)
    assert pipeline.METRIC_NOTE not in plain_text(response.answer)
    assert "metric" not in the_chat_event(ingested).detail
    assert "forever" not in caplog.text


def test_an_unreachable_ticket_system_drops_only_the_metric(ingested, monkeypatch):
    def unreachable(*args, **kwargs):
        raise ConnectorError("can't connect to the ticket system (OperationalError)")

    monkeypatch.setattr(metrics, "compute", unreachable)
    response = ask(ingested, "fin.member", Counting("ticket_count_by_status", {}))
    assert response.status == "answered"
    assert not any(s.title.startswith("Ticket count") for s in response.sources)


def test_a_metric_naming_a_department_brings_its_denial_even_if_the_searches_dont(ingested):
    # The searches name no department (stub: "tickets" anywhere); only the metric names Finance.
    llm = Counting("ticket_count_by_status", {"department": "finance"})
    response = ask(ingested, "eng.member", llm, question="How many tickets are open over there?")
    assert [(d.department, d.source_type) for d in response.denied] == [
        ("finance", SourceType.TICKETS)
    ]
    assert "Total: 4." in plain_text(response.answer)  # public Finance tickets, said so


# Found in review of #41


def test_parameter_names_are_read_the_way_a_model_writes_them():
    _, parsed = parse("ticket_count_by_status", {" Department ": "finance", "PRIORITY": "high"})
    assert (parsed.department, parsed.priority) == ("finance", "high")
    with pytest.raises(MetricError):  # two spellings of one name: refused, not one winning
        parse("ticket_count_by_status", {"status": "open", "Status": "closed"})


@pytest.mark.parametrize("config", [{}, {"department": 7}, {"department": "fiance"}])
def test_a_misconfigured_tickets_source_is_an_error_not_a_zero(company, config):
    source = company.scalar(select(Source).where(Source.name == "finance-tickets"))
    source.config = config
    company.flush()
    with pytest.raises(ConnectorError):
        count_for(company, "fin.member", "ticket_count_by_status", department="finance")


def test_a_team_read_by_two_sources_of_a_department_is_counted_once(company):
    twin = make.source(company, "finance", SourceType.TICKETS, name="finance-tickets-archive")
    twin.config = {"department": "finance"}
    company.flush()
    result = count_for(company, "fin.owner", "ticket_count_by_status", department="finance")
    assert result.counts[0].total == 12


def test_the_counting_queries_stop_at_the_deadline(company):
    import time

    with pytest.raises(ConnectorError, match="no time was left"):
        compute(
            company,
            scope_for(company, DEV_USERS["fin.member"]),
            "ticket_count_by_status",
            {},
            deadline=time.monotonic() - 1,
        )


def test_a_slow_ticket_system_is_cut_off_by_the_statement_timeout(company):
    import time
    from contextlib import contextmanager

    from sqlalchemy import event

    from app.modules.sources.connectors.tickets import connect_to

    def slow(conn, cursor, statement, parameters, context, executemany):
        # Every counting query takes two seconds.
        slowed = statement.replace(
            "FROM ticketing.tickets WHERE",
            "FROM ticketing.tickets WHERE pg_sleep(2) IS NOT NULL AND",
        )
        return slowed, parameters

    base = connect_to(company.get_bind().engine.url.render_as_string(hide_password=False))

    @contextmanager
    def connect():
        with base() as conn:
            event.listen(conn, "before_cursor_execute", slow, retval=True)
            yield conn

    started = time.monotonic()
    with pytest.raises(ConnectorError, match="ticket system failed"):
        compute(
            company,
            scope_for(company, DEV_USERS["fin.member"]),
            "ticket_count_by_status",
            {},
            connect=connect,
            deadline=time.monotonic() + 0.5,
        )
    assert time.monotonic() - started < 1.9


def add_departments(db: Session, count: int) -> list[str]:
    """`count` more departments, each with a tickets source reading the finance team, so every
    user can read their public tickets."""
    ids = [f"dept-{i:02d}" for i in range(count)]
    for department in ids:
        source = make.source(db, department, SourceType.TICKETS, name=f"{department}-tickets")
        source.config = {"department": "finance"}
    db.flush()
    return ids


def test_counts_crowd_out_neither_the_cap_nor_the_searches(ingested):
    add_departments(ingested, 9)  # 11 departments with tickets in all
    llm = Counting("ticket_count_by_department", {})
    ask(ingested, "fin.member", llm, question="How many finance tickets are open?")
    [answer_call] = [c for c in llm.calls if c.operation == "answer"]
    chunks = answer_call.arguments["chunks"]
    counts = [c for c in chunks if c.chunk_id.startswith(METRIC_ID_PREFIX)]
    assert len(chunks) <= pipeline.MAX_CHUNKS
    assert len(counts) == pipeline.MAX_METRIC_SOURCES
    assert len(chunks) > len(counts)  # searches still have room


# Found reviewing #41 again: with more departments than fit, the cut was by id, silent, and
# made after every department was queried.


def test_a_limited_count_puts_the_askers_department_first_then_names(company):
    extra = add_departments(company, 5)  # Dept-00 ... Dept-04 sort before Engineering, Finance
    result = compute(
        company,
        scope_for(company, DEV_USERS["fin.member"]),
        "ticket_count_by_department",
        {},
        max_departments=3,
        prefer="finance",
    )
    assert [c.department for c in result.counts] == ["finance", extra[0], extra[1]]
    assert result.omitted == ("Dept-02", "Dept-03", "Dept-04", "Engineering")


def test_a_limited_count_tells_the_model_it_is_partial(company):
    add_departments(company, 5)
    result = compute(
        company,
        scope_for(company, DEV_USERS["fin.member"]),
        "ticket_count_by_department",
        {},
        max_departments=2,
        prefer="finance",
    )
    for source in result.sources():
        assert "Not counted, to keep the answer short: 5 more departments" in source.text
        assert "This is not every department's count." in source.text
    unlimited = count_for(company, "fin.member", "ticket_count_by_department")
    assert unlimited.omitted == () and "Not counted, to keep" not in unlimited.sources()[0].text


def test_departments_left_out_are_neither_queried_nor_audited(ingested, monkeypatch):
    extra = add_departments(ingested, 9)
    queried: list[str] = []
    real = metrics._tickets

    def spy(tickets, metric, params, source, levels, window, ends):
        queried.append(source.department_id)
        return real(tickets, metric, params, source, levels, window, ends)

    monkeypatch.setattr(metrics, "_tickets", spy)
    llm = Counting("ticket_count_by_department", {})
    ask(ingested, "fin.member", llm, question="What was said on discord about it?")
    counted = {"finance", *extra[:3]}  # fin.member's own first, then by name
    assert set(queried) == counted
    event = the_chat_event(ingested)
    ticket_departments = {
        p["department"] for p in event.pools_searched if p["source_type"] == "tickets"
    }
    assert ticket_departments == counted
    assert set(event.detail["metric"]["departments_counted"]) == counted


def test_every_counting_statement_shares_one_time_budget(company):
    # Each statement takes 0.4 s and a count needs two per department: four for two
    # departments, 1.6 s. With 1 s left, the budget runs out part way, instead of each
    # statement getting the whole second.
    import time
    from contextlib import contextmanager

    from sqlalchemy import event as sa_event

    from app.modules.sources.connectors.tickets import connect_to

    def slow(conn, cursor, statement, parameters, context, executemany):
        if "ticketing.tickets" in statement:
            statement = statement.replace(
                "FROM ticketing.tickets WHERE",
                "FROM ticketing.tickets WHERE pg_sleep(0.4) IS NOT NULL AND",
            )
        return statement, parameters

    base = connect_to(company.get_bind().engine.url.render_as_string(hide_password=False))

    @contextmanager
    def connect():
        with base() as conn:
            sa_event.listen(conn, "before_cursor_execute", slow, retval=True)
            yield conn

    started = time.monotonic()
    with pytest.raises(ConnectorError):
        compute(
            company,
            scope_for(company, DEV_USERS["fin.member"]),
            "ticket_count_by_department",
            {},
            connect=connect,
            deadline=time.monotonic() + 1.0,
        )
    assert time.monotonic() - started < 1.4


def test_connecting_gets_only_the_time_left(company, monkeypatch):
    import time

    seen = {}

    def fake_connect_to(url, connect_timeout=None):
        seen["timeout"] = connect_timeout
        raise ConnectorError("stop here")

    monkeypatch.setattr(metrics, "connect_to", fake_connect_to)
    with pytest.raises(ConnectorError, match="stop here"):
        compute(
            company,
            scope_for(company, DEV_USERS["fin.member"]),
            "ticket_count_by_status",
            {},
            deadline=time.monotonic() + 2.0,
        )
    assert 0 < seen["timeout"] <= 2.0


def test_a_count_the_model_saw_is_audited_even_when_the_answer_fails(ingested):
    from app.modules.chat.pipeline import ChatFailed
    from app.modules.llm.base import LLMUnavailable

    class FailingAnswer(Counting):
        def answer(self, *args, **kwargs):
            raise LLMUnavailable("down")

    llm = FailingAnswer("ticket_count_by_status", {"department": "finance"})
    with pytest.raises(ChatFailed):  # the searches cover only Discord; only the count reads tickets
        ask(ingested, "fin.owner", llm, question="What was said on discord about it?")
    searched = {
        (p["department"], p["source_type"], p["sensitivity"])
        for p in the_chat_event(ingested).pools_searched
    }
    assert ("finance", "tickets", "restricted") in searched


# Found in review of #41 by Arda


def test_an_uncited_count_still_names_its_department_in_the_audit(ingested):
    # The question names no Finance pool, so only the count reads Finance's tickets, through a
    # grant; the answer cites nothing. The Finance owner must still see the event.
    make.grant(
        ingested,
        owning_department="finance",
        grantee_department="engineering",
        source_type=SourceType.TICKETS,
    )
    ingested.flush()
    llm = Counting("ticket_count_by_status", {"department": "finance"})
    llm._answers = [DraftAnswer(text="I can't tell from these.", cited=[])]
    ask(ingested, "eng.member", llm, "How many engineering docs?")
    event = the_chat_event(ingested)
    assert "finance" in event.departments
    searched = {(p["department"], p["source_type"], p["sensitivity"]) for p in event.pools_searched}
    assert {("finance", "tickets", "public"), ("finance", "tickets", "internal")} <= searched


def test_a_cited_count_records_every_level_it_counted_as_used(ingested):
    # Only the count is cited, so nothing else can put these pools in pools_used.
    llm = Counting("ticket_count_by_status", {"department": "finance"})
    llm._answers = [DraftAnswer(text="Seven [1].", cited=[1])]
    ask(ingested, "fin.member", llm, "How many engineering docs?")
    used = {
        (p["department"], p["source_type"], p["sensitivity"])
        for p in the_chat_event(ingested).pools_used
    }
    assert used == {("finance", "tickets", "public"), ("finance", "tickets", "internal")}


def test_a_ticket_dated_after_now_is_outside_the_window(company):
    company.execute(
        text(
            "INSERT INTO ticketing.tickets (id, department, sensitivity, status, priority, title, "
            "created_at, updated_at) VALUES ('FIN-9002', 'finance', 'public', 'open', 'low', "
            "'From the future', :t, :t)"
        ),
        {"t": NOW + timedelta(days=1)},
    )
    result = compute(
        company,
        scope_for(company, DEV_USERS["fin.member"]),
        "tickets_opened_or_closed",
        {"event": "opened", "days": "30", "department": "finance"},
        now=NOW,
        connect=on(company),
    )
    keep = lambda t: (  # noqa: E731
        t["department"] == "finance" and NOW - timedelta(days=30) <= t["created_at"] < NOW
    )
    assert counted(result) == expected(company, DEV_USERS["fin.member"], keep)
