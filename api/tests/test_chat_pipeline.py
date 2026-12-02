"""Card M3-05: the chat pipeline and `POST /chat`, against the test database.

The company: Engineering and Finance docs at public, internal and restricted, plus one internal
Finance ticket. Every chunk carries a tag (ENG-PUB, FIN-INT, ...), so what a user gets back
shows which pools were read. The model is the stub (M3-01): its plan picks the departments and
source types a question names, and its answer repeats and cites every chunk it is given, so a
chunk that should not have been retrieved would show up in the answer.
"""

import json
import logging
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.modules.audit.models import AuditEvent
from app.modules.auth.dev_users import DEV_USERS
from app.modules.chat import pipeline, planner
from app.modules.chat.router import get_chat_llm
from app.modules.chat.schemas import MAX_QUESTION_CHARS, ChatRequest
from app.modules.llm import RetryingLLM
from app.modules.llm.base import DraftAnswer, LLMOutOfTime, LLMUnavailable, Plan, SubQuery
from app.modules.llm.stub import StubLLM
from app.modules.retrieval.gateway import RetrievedChunk
from app.shared.answer_text import plain_text
from app.shared.embeddings import FakeEmbedder
from app.shared.types import Sensitivity, SourceType
from tests import factories as make
from tests.conftest import as_user

CHAT = "/api/v1/chat"
BOTH = "What do the finance docs and engineering docs say about the Q4 vendor payments?"
LEVELS = {Sensitivity.PUBLIC: "PUB", Sensitivity.INTERNAL: "INT", Sensitivity.RESTRICTED: "RST"}
ALL_TAGS = {f"{d}-{s}" for d in ("ENG", "FIN") for s in ("PUB", "INT", "RST")} | {"FIN-TICKET-INT"}


def _chunk(db: Session, src, sensitivity: Sensitivity, tag: str) -> None:
    text = f"Q4 vendor payments note {tag}."
    doc = make.document(db, src, sensitivity=sensitivity, title=tag, text=text)
    make.chunk(db, doc, text, embedding=FakeEmbedder().embed([text])[0])


@pytest.fixture
def company(db: Session) -> Session:
    return build_company(db)


def build_company(db: Session) -> Session:
    """The demo company described at the top (also used by tests/test_conversations.py)."""
    for department, short in (("engineering", "ENG"), ("finance", "FIN")):
        docs = make.source(db, department, SourceType.DOCS)
        for sensitivity, level in LEVELS.items():
            _chunk(db, docs, sensitivity, f"{short}-{level}")
    tickets = make.source(db, "finance", SourceType.TICKETS)
    _chunk(db, tickets, Sensitivity.INTERNAL, "FIN-TICKET-INT")
    return db


def ask(db: Session, user: str, question: str = BOTH, llm=None, **fields):
    llm = llm or RetryingLLM(StubLLM(), pause_seconds=0)
    return pipeline.answer_question(
        db, llm, DEV_USERS[user], ChatRequest(question=question, **fields)
    )


def tags(response) -> set[str]:
    return {source.title for source in response.sources}


def denied(response) -> list[tuple[str, str]]:
    return [(d.department, d.source_type.value) for d in response.denied]


def chat_events(db: Session) -> list[AuditEvent]:
    return list(
        db.scalars(
            select(AuditEvent)
            .where(AuditEvent.type == "chat")
            .execution_options(populate_existing=True)
        )
    )


# Done when: the same question as four demo users gives different sources and denials


@pytest.mark.parametrize(
    ("user", "expected_tags", "expected_denied"),
    [
        ("eng.member", {"ENG-PUB", "ENG-INT", "FIN-PUB"}, [("finance", "docs")]),
        ("eng.manager", {"ENG-PUB", "ENG-INT", "ENG-RST", "FIN-PUB"}, [("finance", "docs")]),
        ("fin.member", {"FIN-PUB", "FIN-INT", "ENG-PUB"}, [("engineering", "docs")]),
        ("fin.owner", {"FIN-PUB", "FIN-INT", "FIN-RST", "ENG-PUB"}, [("engineering", "docs")]),
    ],
)
def test_four_demo_users_get_their_own_sources_and_denials(
    company, user, expected_tags, expected_denied
):
    response = ask(company, user)

    assert response.status == "answered"
    assert tags(response) == expected_tags
    assert denied(response) == expected_denied
    # Nothing from a pool the user can't read, anywhere in the reply or the audit event.
    forbidden = ALL_TAGS - expected_tags
    reply = response.model_dump_json()
    [event] = chat_events(company)
    logged = json.dumps(
        {c.key: getattr(event, c.key) for c in AuditEvent.__table__.columns}, default=str
    )
    for tag in forbidden:
        assert tag not in reply and tag not in logged


DEMO_FOUR = ("eng.member", "eng.manager", "fin.member", "fin.owner")


def test_the_four_users_see_four_different_answers(company):
    results = [frozenset(tags(ask(company, u))) for u in DEMO_FOUR]
    assert len(set(results)) == 4


def test_only_the_named_source_type_is_searched(company):
    # fin.member may read the internal Finance ticket, but the question names docs only.
    assert "FIN-TICKET-INT" not in tags(ask(company, "fin.member"))


def test_a_question_naming_nothing_searches_the_whole_scope_and_denies_nothing(company):
    response = ask(company, "eng.member", "What about the Q4 vendor payments?")
    assert denied(response) == []
    assert tags(response) == {"ENG-PUB", "ENG-INT", "FIN-PUB"}


UNTARGETED = "What happened this week?"  # names no department and no source type


def test_an_untargeted_question_records_only_where_its_chunks_came_from(company, monkeypatch):
    # It searched the whole scope, which holds every department's public pools. Recording all
    # of that would show every untargeted question to every department's owner (#32 review).
    real_search = pipeline.search

    def engineering_only(db, scope, query, target_pools=None, k=10, **kw):
        found = real_search(db, scope, query, target_pools, k, **kw)
        return [chunk for chunk in found if chunk.department == "engineering"]

    monkeypatch.setattr(pipeline, "search", engineering_only)
    ask(company, "eng.member", UNTARGETED)
    [event] = chat_events(company)
    assert {p["department"] for p in event.pools_searched} == {"engineering"}
    assert event.departments == ["engineering"]  # Finance's owner doesn't see it


def test_an_untargeted_question_that_read_another_departments_data_shows_it_there(company):
    ask(company, "eng.member", UNTARGETED)
    [event] = chat_events(company)
    searched = {(p["department"], p["source_type"], p["sensitivity"]) for p in event.pools_searched}
    came_from = {
        (c["department"], c["source_type"], c["sensitivity"]) for c in event.chunks_retrieved
    }
    assert searched == came_from
    assert "finance" in event.departments  # FIN-PUB came back, so Finance's owner sees it


def test_search_is_never_given_a_pool_outside_the_scope(company, monkeypatch):
    calls = []
    real_search = pipeline.search

    def spy(db, scope, query, target_pools=None, k=10, **kw):
        calls.append((scope, None if target_pools is None else list(target_pools)))
        return real_search(db, scope, query, target_pools, k, **kw)

    monkeypatch.setattr(pipeline, "search", spy)
    ask(company, "eng.member")

    assert calls
    for scope, target in calls:
        assert target is not None and set(target) <= scope.pools


# Status: answered, no access, nothing found


def test_no_access_when_the_only_pools_that_could_answer_are_denied(company):
    # Finance tickets exist only at internal, which eng.member can't read.
    response = ask(company, "eng.member", "Any finance tickets about vendor payments?")
    assert response.status == "no_access"
    assert response.sources == []
    assert denied(response) == [("finance", "tickets")]
    assert plain_text(response.answer) == pipeline.NO_ACCESS


def test_nothing_found_when_there_is_nothing_to_read(db):
    make.source(db, "engineering", SourceType.DOCS)
    response = ask(db, "eng.member", "What about the Q4 vendor payments?")
    assert (response.status, response.sources, response.denied) == ("nothing_found", [], [])


def test_a_planner_failure_falls_back_to_a_plain_search(company):
    class NoPlan(StubLLM):
        def plan(self, *args, **kwargs):
            raise LLMUnavailable("down")

    response = ask(company, "eng.member", llm=RetryingLLM(NoPlan(), pause_seconds=0))
    assert response.status == "answered"
    assert denied(response) == []  # a fallback names no pools
    assert chat_events(company)[0].detail["fell_back"] is True


# Audit


def test_the_audit_event_describes_the_request(company):
    response = ask(company, "eng.member")
    [event] = chat_events(company)

    assert event.question == BOTH
    assert event.user_id == DEV_USERS["eng.member"].user_id
    pools = {(p["department"], p["source_type"], p["sensitivity"]) for p in event.pools_searched}
    assert pools == {
        ("engineering", "docs", "public"),
        ("engineering", "docs", "internal"),
        ("finance", "docs", "public"),
    }
    assert {(p["department"], p["sensitivity"]) for p in event.pools_denied} == {
        ("finance", "internal"),
        ("finance", "restricted"),
    }
    assert len(event.chunks_retrieved) == 3
    assert len(event.chunks_cited) == len(response.sources) == 3
    assert {p["department"] for p in event.pools_used} == {"engineering", "finance"}
    assert set(event.departments) >= {"engineering", "finance"}
    assert event.grant_ids == []
    assert event.detail == {
        "fell_back": False,
        "sub_queries": 2,
        "status": "answered",
        "conversation_id": response.conversation_id,
    }


def test_a_grant_lifts_the_denial_and_is_named_in_the_audit(company):
    grant = make.grant(
        company,
        owning_department="finance",
        grantee_department="engineering",
        source_type=SourceType.DOCS,
        max_sensitivity=Sensitivity.INTERNAL,
        expires_at=datetime.now(UTC) + timedelta(days=7),
    )
    response = ask(company, "eng.member")

    assert denied(response) == []
    assert "FIN-INT" in tags(response) and "FIN-RST" not in tags(response)
    assert chat_events(company)[0].grant_ids == [str(grant.id)]


def test_the_answer_and_its_audit_event_are_committed_together(company, monkeypatch):
    committed = []
    real_commit = company.commit

    def commit():
        committed.append(len(chat_events(company)))
        real_commit()

    monkeypatch.setattr(company, "commit", commit)
    ask(company, "eng.member")
    assert committed == [1]  # one commit, with the event already in it


def test_if_the_audit_write_fails_the_request_fails(company, monkeypatch):
    def broken(db, event):
        raise RuntimeError("audit table unavailable")

    monkeypatch.setattr(pipeline, "record", broken)
    with pytest.raises(RuntimeError):
        ask(company, "eng.member")
    assert chat_events(company) == []


def test_a_failed_answer_is_audited_then_reported(company):
    class NoAnswer(StubLLM):
        def answer(self, *args, **kwargs):
            raise LLMUnavailable("down")

    with pytest.raises(pipeline.ChatFailed):
        ask(company, "eng.member", llm=RetryingLLM(NoAnswer(), pause_seconds=0))
    [event] = chat_events(company)
    assert event.detail["status"] == "failed"
    assert event.detail["error"] == "LLMUnavailable"  # the type only, never provider text
    assert event.chunks_retrieved and event.chunks_cited == []


def test_any_failure_after_the_chunks_reached_the_model_is_audited(company):
    # Not only an LLMError: an SDK error an adapter didn't wrap must not roll the event back
    # (#32 review). The request still fails, with the error as it is.
    class Broken(StubLLM):
        def answer(self, *args, **kwargs):
            raise RuntimeError("SECRET from a provider SDK")

    with pytest.raises(RuntimeError):
        ask(company, "eng.member", llm=RetryingLLM(Broken(), pause_seconds=0))
    [event] = chat_events(company)
    assert event.detail["status"] == "failed"
    assert event.detail["error"] == "RuntimeError"  # its type only: the message could hold data
    assert event.chunks_retrieved and event.chunks_cited == []


def test_the_event_tells_a_model_never_called_from_one_that_failed(company):
    # With the deadline already passed, RetryingLLM refuses without calling the provider. The
    # event records why, so it doesn't read as if the chunks were sent (#32 review).
    stub = StubLLM()
    with pytest.raises(pipeline.ChatFailed):
        pipeline.answer_question(
            company,
            RetryingLLM(stub, pause_seconds=0),
            DEV_USERS["eng.member"],
            ChatRequest(question=BOTH),
            deadline=time.monotonic() - 1,
        )
    [event] = chat_events(company)
    assert event.detail["error"] == "LLMOutOfTime"  # never called, told apart by its type
    assert [c.operation for c in stub.calls] == []  # neither the plan nor the answer was asked


def test_a_department_that_was_only_denied_is_not_in_the_events_departments(company, monkeypatch):
    # Today a denied department's public pool is searched too, which puts it in `departments`
    # anyway. Without that, the denial alone must not show the question to that department's
    # owner (audit/models.py; #32 review).
    original = pipeline._targets
    monkeypatch.setattr(
        pipeline,
        "_targets",
        lambda scope, q: [] if q.department == "finance" else original(scope, q),
    )
    response = ask(company, "eng.member")
    assert denied(response) == [("finance", "docs")]
    [event] = chat_events(company)
    assert event.departments == ["engineering"]
    assert {(p["department"]) for p in event.pools_denied} == {"finance"}


# The endpoint


@pytest.fixture
def api(db_client: TestClient) -> TestClient:
    db_client.app.dependency_overrides[get_chat_llm] = lambda: RetryingLLM(
        StubLLM(), pause_seconds=0
    )
    return db_client


def test_the_endpoint_answers_a_logged_in_user(company, api):
    response = api.post(CHAT, json={"question": BOTH}, headers=as_user("fin.member"))

    assert response.status_code == 200, response.json()
    body = response.json()
    assert body["status"] == "answered"
    assert {s["title"] for s in body["sources"]} == {"FIN-PUB", "FIN-INT", "ENG-PUB"}
    assert body["denied"] == [{"department": "engineering", "source_type": "docs"}]
    assert body["conversation_id"]


def test_the_endpoint_continues_the_conversation_it_was_given(company, api):
    first = api.post(CHAT, json={"question": BOTH}, headers=as_user("fin.member")).json()
    body = {"question": "And the restricted ones?", "conversation_id": first["conversation_id"]}
    again = api.post(CHAT, json=body, headers=as_user("fin.member"))
    assert again.json()["conversation_id"] == first["conversation_id"]
    unknown = {"question": BOTH, "conversation_id": "conv-1"}
    assert api.post(CHAT, json=unknown, headers=as_user("fin.member")).status_code == 404


def test_the_endpoint_reports_a_failed_answer_as_unavailable(company, api):
    class NoAnswer(StubLLM):
        def answer(self, *args, **kwargs):
            raise LLMUnavailable("SECRET from the provider")

    api.app.dependency_overrides[get_chat_llm] = lambda: RetryingLLM(NoAnswer(), pause_seconds=0)
    response = api.post(CHAT, json={"question": BOTH}, headers=as_user("eng.member"))
    assert response.status_code == 503
    assert response.json()["code"] == "unavailable"
    assert "SECRET" not in response.text


def test_the_endpoint_fails_when_the_audit_write_fails(company, api, monkeypatch):
    monkeypatch.setattr(pipeline, "record", lambda db, event: 1 / 0)
    client = TestClient(api.app, raise_server_exceptions=False)
    response = client.post(CHAT, json={"question": BOTH}, headers=as_user("eng.member"))
    assert response.status_code == 500
    assert chat_events(company) == []


@pytest.mark.parametrize("question", ["", "   ", "​​", "x" * (MAX_QUESTION_CHARS + 1)])
def test_an_empty_or_too_long_question_is_refused(api, question):
    response = api.post(CHAT, json={"question": question}, headers=as_user("eng.member"))
    assert response.status_code == 422


def test_the_endpoint_needs_a_login(api):
    assert api.post(CHAT, json={"question": BOTH}).status_code == 401


def test_the_question_limit_is_the_planners():
    assert MAX_QUESTION_CHARS == planner.MAX_QUESTION_CHARS


# Merging the sub-queries' results


def _rc(n: int) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=f"c{n}",
        document_id=f"d{n}",
        text="t",
        document_title=f"T{n}",
        department="finance",
        source_type=SourceType.DOCS,
        sensitivity=Sensitivity.PUBLIC,
        link="https://example.com",
    )


def test_results_are_merged_by_rank_without_repeats_and_capped():
    merged = pipeline._merge([[_rc(1), _rc(2), _rc(3)], [_rc(2), _rc(4)], []])
    # One from each list in turn: c1, c2 | (c2 again), c4 | c3
    assert [c.chunk_id for c in merged] == ["c1", "c2", "c4", "c3"]
    many = pipeline._merge([[_rc(n) for n in range(20)], [_rc(n) for n in range(20, 40)]])
    assert len(many) == pipeline.MAX_CHUNKS
    assert [c.chunk_id for c in many[:4]] == ["c0", "c20", "c1", "c21"]


def test_an_answer_with_no_valid_citation_is_still_answered(company):
    stub = StubLLM(answers=[DraftAnswer(text="The sources don't cover this.", cited=[])])
    response = ask(company, "eng.member", llm=RetryingLLM(stub, pause_seconds=0))
    assert response.status == "answered" and response.sources == []


# Review of #45: who sees a question that named no department


def _kept(event) -> set[str]:
    return {c["department"] for c in event.chunks_retrieved}


def test_a_question_naming_only_a_source_type_reaches_only_where_its_chunks_came_from(company):
    # "Tickets" names every department's tickets: not a department. eng.member can read no
    # tickets with data (Finance's are internal), so nothing comes back and Finance's owner
    # must not see the question (#45 review).
    ask(company, "eng.member", "What do the tickets say?")
    [event] = chat_events(company)
    assert event.chunks_retrieved == []
    assert event.pools_searched == []
    assert event.departments == ["engineering"]
    assert event.detail["pools_searched_broadly"] > 0  # but the event says it searched widely


def test_a_broad_question_that_finds_nothing_still_says_it_searched(company, monkeypatch):
    monkeypatch.setattr(pipeline, "search", lambda *a, **kw: [])
    ask(company, "eng.member", UNTARGETED)
    [event] = chat_events(company)
    assert event.pools_searched == []
    scope = planner_scope(company, "eng.member")
    assert event.detail["pools_searched_broadly"] == len(scope.pools)


def planner_scope(db, user):
    from app.modules.policies.service import scope_for

    return scope_for(db, DEV_USERS[user])


def _found(n: int, department: str) -> RetrievedChunk:
    return RetrievedChunk(
        chunk_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"chunk/{department}/{n}")),
        document_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"document/{department}/{n}")),
        text="t",
        document_title=f"{department} {n}",
        department=department,
        source_type=SourceType.DOCS,
        sensitivity=Sensitivity.PUBLIC,
        link="https://example.com",
    )


def test_departments_come_only_from_the_chunks_the_model_was_given(company, monkeypatch):
    # Two broad sub-queries; the merge keeps 8 of their 16 results. Finance's chunks are all
    # past the cut, so Finance's owner must not see the question (#45 review).
    class TwoBroad(StubLLM):
        def plan(self, question, pool_descriptions, metrics, *, deadline=None):
            return Plan(sub_queries=[SubQuery(query="a"), SubQuery(query="b")])

    lists = iter(
        [
            [_found(n, "engineering") for n in range(8)],
            [_found(n + 10, "engineering") for n in range(4)]
            + [_found(n, "finance") for n in range(4)],
        ]
    )
    monkeypatch.setattr(pipeline, "search", lambda *a, **kw: next(lists))
    ask(company, "eng.member", UNTARGETED, llm=RetryingLLM(TwoBroad(), pause_seconds=0))
    [event] = chat_events(company)
    assert _kept(event) == {"engineering"}
    assert {p["department"] for p in event.pools_searched} == {"engineering"}
    assert event.departments == ["engineering"]


# Review of #45, after it merged: the failed answer's record


class _FailingAnswer(StubLLM):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    def answer(self, *args, **kwargs):
        raise self.error


def test_a_broad_question_that_ran_out_of_time_reaches_only_its_asker(company):
    # No time was left for the answer step, so the model never saw Finance's chunks: Finance's
    # owner must not see the question, as when a broad search finds nothing (#45 review).
    with pytest.raises(pipeline.ChatFailed):
        ask(company, "eng.member", UNTARGETED, llm=_FailingAnswer(LLMOutOfTime("no time left")))
    [event] = chat_events(company)
    assert "finance" in _kept(event)  # Finance's public chunks were retrieved...
    assert event.departments == ["engineering"]  # ...but never reached the model
    assert event.pools_searched == []
    assert event.detail["error"] == "LLMOutOfTime"
    assert event.detail["pools_searched_broadly"] > 0


def test_a_broad_question_whose_model_call_failed_still_shows_where_its_chunks_came_from(company):
    # The call was made, so the chunks may have reached the model.
    with pytest.raises(pipeline.ChatFailed):
        ask(company, "eng.member", UNTARGETED, llm=_FailingAnswer(LLMUnavailable("down")))
    [event] = chat_events(company)
    assert "finance" in event.departments


class _AuditDown(OperationalError):
    """What the database raises when the connection dropped during the model call."""

    def __init__(self, message: str = "connection closed") -> None:
        super().__init__("INSERT INTO audit_events ...", {}, Exception(message))


@pytest.mark.parametrize(
    ("failure", "raised"),
    [(LLMUnavailable("down"), pipeline.ChatFailed), (RuntimeError("SDK error"), RuntimeError)],
)
def test_when_the_failure_cannot_be_recorded_the_answers_error_is_still_raised(
    company, monkeypatch, caplog, failure, raised
):
    # The connection dropped during the model call, say: writing the failed event fails too.
    # That used to replace the answer's error, which survived only as __context__ (#45 review).
    def down(db, event):
        raise _AuditDown("audit table unavailable")

    monkeypatch.setattr(pipeline, "record", down)
    with caplog.at_level(logging.WARNING), pytest.raises(raised) as error:
        ask(company, "eng.member", llm=_FailingAnswer(failure))
    assert not isinstance(error.value, _AuditDown)
    assert error.value is failure or isinstance(error.value, pipeline.ChatFailed)
    [logged] = [r for r in caplog.records if r.getMessage() == "failed chat could not be audited"]
    assert logged.error == "_AuditDown"  # its type only, never the message
    assert "chat answer failed" in caplog.text


def test_a_count_that_ran_out_of_time_still_records_the_pools_it_read(company, monkeypatch):
    # A count reads its pools whether or not the answer cites it, so they stay in the event
    # even when the model was never called; only a broad search's pools depend on the model.
    from app.modules.retrieval.metrics import DepartmentCount, MetricResult

    finance = DepartmentCount(
        department="finance",
        department_name="Finance",
        counted=(Sensitivity.PUBLIC,),
        groups=(("open", 1),),
        total=1,
    )
    counted = MetricResult(
        metric="ticket_count_by_status",
        params={"department": "finance"},
        counts=(finance,),
        unreadable=(),
        counted_at=datetime.now(UTC),
    )
    monkeypatch.setattr(pipeline, "_count", lambda *args, **kwargs: counted)
    with pytest.raises(pipeline.ChatFailed):
        ask(company, "eng.member", UNTARGETED, llm=_FailingAnswer(LLMOutOfTime("no time left")))
    [event] = chat_events(company)
    assert event.pools_searched == [
        {"department": "finance", "source_type": "tickets", "sensitivity": "public"}
    ]
    assert "finance" in event.departments


def test_a_record_that_failed_in_the_database_leaves_the_session_usable(company, monkeypatch):
    # A real database error aborts the transaction; without a rollback, the request's next
    # statement on this session (its cleanup, or the error handler's) fails too.
    def aborts(db, event):
        db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(pipeline, "record", aborts)
    with pytest.raises(pipeline.ChatFailed):
        ask(company, "eng.member", llm=_FailingAnswer(LLMUnavailable("down")))
    assert company.execute(text("SELECT 1")).scalar() == 1


# Found in review of #52


def test_a_rollback_that_fails_too_still_raises_the_answers_error(company, monkeypatch, caplog):
    # A dead connection can't roll back either; that mustn't replace the answer's error.
    def down(db, event):
        raise _AuditDown()

    def no_rollback():
        raise _AuditDown("connection is closed")

    monkeypatch.setattr(pipeline, "record", down)
    monkeypatch.setattr(company, "rollback", no_rollback)
    with caplog.at_level(logging.WARNING), pytest.raises(pipeline.ChatFailed):
        ask(company, "eng.member", llm=_FailingAnswer(LLMUnavailable("down")))
    assert "rollback after a failed audit failed" in caplog.text


def test_a_bug_in_building_the_record_is_not_hidden_as_an_outage(company, monkeypatch):
    # Only database errors are caught: a bug surfaces as itself, not as "try again".
    def buggy(db, event):
        raise ValueError("detail does not validate")

    monkeypatch.setattr(pipeline, "record", buggy)
    with pytest.raises(ValueError, match="does not validate"):
        ask(company, "eng.member", llm=_FailingAnswer(LLMUnavailable("down")))


def test_a_failed_record_is_logged_with_its_sqlstate_not_its_message(company, monkeypatch, caplog):
    def aborts(db, event):
        db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(pipeline, "record", aborts)
    with caplog.at_level(logging.WARNING), pytest.raises(pipeline.ChatFailed):
        ask(company, "eng.member", llm=_FailingAnswer(LLMUnavailable("down")))
    [logged] = [r for r in caplog.records if r.getMessage() == "failed chat could not be audited"]
    assert (logged.error, logged.sqlstate) == ("DataError", "22012")  # division_by_zero
    assert "division" not in f"{logged.__dict__}"
