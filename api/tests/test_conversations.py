"""Card M3-06: conversations and the access fingerprint, against the test database.

Reuses M3-05's demo company (tests/test_chat_pipeline.py): Engineering and Finance docs at every
sensitivity, each chunk tagged with its pool.
"""

import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.modules.audit.models import AuditEvent
from app.modules.auth.dev_users import DEV_USERS
from app.modules.chat import conversations, models, pipeline
from app.modules.chat.router import get_chat_llm
from app.modules.chat.schemas import ChatRequest, ChatResponse
from app.modules.llm import RetryingLLM
from app.modules.llm.base import LLMUnavailable
from app.modules.llm.stub import StubLLM
from app.modules.policies import models as policy_models
from app.modules.policies.scope import Scope
from app.shared.types import Pool, Sensitivity, SourceType
from tests import factories as make
from tests.conftest import as_user
from tests.test_chat_pipeline import BOTH, build_company

CHAT = "/api/v1/chat"
CONVERSATIONS = "/api/v1/conversations"
FINANCE_DOCS = "What do the finance docs say about the Q4 vendor payments?"


def ask(db: Session, user: str, question: str = BOTH, conversation_id=None, stub=None):
    stub = stub or StubLLM()
    request = ChatRequest(question=question, conversation_id=conversation_id)
    llm = RetryingLLM(stub, pause_seconds=0)
    return pipeline.answer_question(db, llm, DEV_USERS[user], request)


@pytest.fixture
def company(db: Session) -> Session:
    return build_company(db)


@pytest.fixture
def api(db_client: TestClient) -> TestClient:
    db_client.app.dependency_overrides[get_chat_llm] = lambda: RetryingLLM(
        StubLLM(), pause_seconds=0
    )
    return db_client


def give_finance_docs_to_engineering(db: Session) -> policy_models.Grant:
    return make.grant(
        db,
        owning_department="finance",
        grantee_department="engineering",
        source_type=SourceType.DOCS,
        max_sensitivity=Sensitivity.INTERNAL,
        expires_at=datetime.now(UTC) + timedelta(days=7),
    )


def revoke(db: Session, grant: policy_models.Grant) -> None:
    db.execute(
        update(policy_models.Grant)
        .where(policy_models.Grant.id == grant.id)
        .values(revoked_at=datetime.now(UTC))
    )
    db.commit()


# Follow-up questions


def test_each_question_and_answer_is_stored_in_its_conversation(company):
    first = ask(company, "eng.member")
    second = ask(company, "eng.member", "And the runbook?", first.conversation_id)

    assert second.conversation_id == first.conversation_id
    row = company.get(models.Conversation, first.conversation_id)
    assert row.title == BOTH and row.message_count == 4
    messages = company.scalars(
        select(models.Message)
        .where(models.Message.conversation_id == row.id)
        .order_by(models.Message.position)
    ).all()
    assert [(m.role, m.text) for m in messages][::2] == [
        ("user", BOTH),
        ("user", "And the runbook?"),
    ]
    assert messages[1].text == first.answer
    assert [s["title"] for s in messages[1].sources] == [s.title for s in first.sources]


def test_earlier_turns_go_to_the_model_only_in_the_same_conversation(company):
    first = ask(company, "eng.member")
    stub = StubLLM()
    ask(company, "eng.member", "And the runbook?", first.conversation_id, stub=stub)
    [answer_call] = [c for c in stub.calls if c.operation == "answer"]
    history = answer_call.arguments["history"]
    assert [t.role for t in history] == ["user", "assistant"]
    assert history[0].text == BOTH

    fresh = StubLLM()
    ask(company, "eng.member", "And the runbook?", stub=fresh)  # a new conversation
    [fresh_call] = [c for c in fresh.calls if c.operation == "answer"]
    assert fresh_call.arguments["history"] == []


def test_a_follow_up_is_planned_with_the_question_it_follows(company):
    first = ask(company, "eng.member", FINANCE_DOCS)
    stub = StubLLM()
    ask(company, "eng.member", "and engineering?", first.conversation_id, stub=stub)
    [plan_call] = [c for c in stub.calls if c.operation == "plan"]
    assert plan_call.arguments["question"] == f"{FINANCE_DOCS}\nand engineering?"


def test_only_the_last_turns_are_sent(company, monkeypatch):
    monkeypatch.setattr(conversations, "MAX_HISTORY_MESSAGES", 4)
    conv = ask(company, "eng.member", "q1").conversation_id
    for n in (2, 3):
        ask(company, "eng.member", f"q{n}", conv)
    stub = StubLLM()
    ask(company, "eng.member", "q4", conv, stub=stub)
    [answer_call] = [c for c in stub.calls if c.operation == "answer"]
    history = answer_call.arguments["history"]
    assert [t.text for t in history if t.role == "user"] == ["q2", "q3"]


def test_a_long_first_question_is_cut_for_the_title():
    words = "vendor " * 60
    title = conversations._title(words)
    assert len(title) <= conversations.TITLE_CHARS and title.endswith("…")
    assert conversations._title("  Short   question ") == "Short question"


# Done when: revoking a grant mid-conversation closes it, and its messages are no longer returned


def test_revoking_a_grant_mid_conversation_closes_it(company, api):
    grant = give_finance_docs_to_engineering(company)
    company.commit()
    first = api.post(CHAT, json={"question": FINANCE_DOCS}, headers=as_user("eng.member")).json()
    assert "FIN-INT" in {s["title"] for s in first["sources"]}
    conv = first["conversation_id"]
    assert [c["id"] for c in api.get(CONVERSATIONS, headers=as_user("eng.member")).json()] == [conv]

    revoke(company, grant)

    # Hidden from the list, not returned, and not continued.
    assert api.get(CONVERSATIONS, headers=as_user("eng.member")).json() == []
    assert api.get(f"{CONVERSATIONS}/{conv}", headers=as_user("eng.member")).status_code == 404
    body = {"question": "And the Q4 close?", "conversation_id": conv}
    again = api.post(CHAT, json=body, headers=as_user("eng.member")).json()
    assert again["conversation_id"] != conv
    assert "FIN-INT" not in {s["title"] for s in again["sources"]}
    assert company.get(models.Conversation, conv, populate_existing=True).closed_at is not None


def test_opening_a_conversation_directly_after_a_revoke_is_refused(company, api):
    """Without listing first: opening checks the scope itself."""
    grant = give_finance_docs_to_engineering(company)
    company.commit()
    conv = api.post(CHAT, json={"question": FINANCE_DOCS}, headers=as_user("eng.member")).json()[
        "conversation_id"
    ]
    revoke(company, grant)
    assert api.get(f"{CONVERSATIONS}/{conv}", headers=as_user("eng.member")).status_code == 404


def test_an_unchanged_scope_keeps_the_conversation(company, api):
    first = api.post(CHAT, json={"question": BOTH}, headers=as_user("eng.member")).json()
    conv = first["conversation_id"]
    opened = api.get(f"{CONVERSATIONS}/{conv}", headers=as_user("eng.member"))
    assert opened.status_code == 200
    body = opened.json()
    assert [m["role"] for m in body["messages"]] == ["user", "assistant"]
    assert body["messages"][1]["sources"] == first["sources"]
    assert body["messages"][1]["denied"] == first["denied"]


@pytest.mark.parametrize(
    ("question", "status"),
    [(BOTH, "answered"), ("Any finance tickets about vendor payments?", "no_access")],
)
def test_a_reopened_answer_keeps_its_status(company, api, question, status):
    """The page shows "None of the places that could answer this are open to you" by the
    answer's status; reopened, the answer must still say so."""
    first = api.post(CHAT, json={"question": question}, headers=as_user("eng.member")).json()
    assert first["status"] == status
    opened = api.get(f"{CONVERSATIONS}/{first['conversation_id']}", headers=as_user("eng.member"))
    assert [m["status"] for m in opened.json()["messages"]] == [None, status]


def test_a_reopened_nothing_found_answer_keeps_its_status(db, api):
    make.source(db, "engineering", SourceType.DOCS)
    first = api.post(
        CHAT, json={"question": "What about the Q4 vendor payments?"}, headers=as_user("eng.member")
    ).json()
    assert first["status"] == "nothing_found"
    opened = api.get(f"{CONVERSATIONS}/{first['conversation_id']}", headers=as_user("eng.member"))
    assert opened.json()["messages"][1]["status"] == "nothing_found"


def test_the_database_keeps_statuses_to_answers(company):
    """Questions have none; answers only the three the API sends."""
    asked = ask(company, "eng.member")
    question, answer = company.scalars(
        select(models.Message)
        .where(models.Message.conversation_id == asked.conversation_id)
        .order_by(models.Message.position)
    ).all()
    assert (question.status, answer.status) == (None, "answered")
    for role, status in [("user", "answered"), ("assistant", "maybe")]:
        with pytest.raises(IntegrityError), company.begin_nested():
            company.execute(
                text(
                    "INSERT INTO messages (conversation_id, position, role, text, status) "
                    "VALUES (:c, 99, :role, 'x', :status)"
                ),
                {"c": asked.conversation_id, "role": role, "status": status},
            )


def test_a_new_grant_also_closes_the_conversation(company, api):
    """Any change to the scope counts: an answer built without the grant would be incomplete,
    and one built with it is no longer what the user saw."""
    conv = api.post(CHAT, json={"question": BOTH}, headers=as_user("eng.member")).json()[
        "conversation_id"
    ]
    give_finance_docs_to_engineering(company)
    company.commit()
    assert api.get(CONVERSATIONS, headers=as_user("eng.member")).json() == []
    assert api.get(f"{CONVERSATIONS}/{conv}", headers=as_user("eng.member")).status_code == 404


# Done when: a user can never fetch another user's conversation


def test_a_user_can_never_fetch_another_users_conversation(company, api):
    theirs = api.post(CHAT, json={"question": BOTH}, headers=as_user("fin.member")).json()
    conv = theirs["conversation_id"]

    for user in ("eng.member", "fin.manager", "fin.owner", "app.admin"):
        assert api.get(f"{CONVERSATIONS}/{conv}", headers=as_user(user)).status_code == 404
        assert api.get(CONVERSATIONS, headers=as_user(user)).json() == []
        body = {"question": "Continue it", "conversation_id": conv}
        assert api.post(CHAT, json=body, headers=as_user(user)).status_code == 404
    # Untouched by the attempts.
    row = company.get(models.Conversation, conv, populate_existing=True)
    assert row.message_count == 2 and row.closed_at is None


@pytest.mark.parametrize("conversation_id", ["not-a-uuid", "00000000-0000-0000-0000-000000000000"])
def test_an_unknown_conversation_is_not_found(company, api, conversation_id):
    response = api.get(f"{CONVERSATIONS}/{conversation_id}", headers=as_user("eng.member"))
    assert response.status_code == 404


def test_conversations_need_a_login(api):
    assert api.get(CONVERSATIONS).status_code == 401


# Lists


def test_the_list_holds_my_open_conversations_most_recent_first(company, api):
    asked = [
        api.post(CHAT, json={"question": q}, headers=as_user("eng.member")).json()
        for q in ("a", "b", "c")
    ]
    # One test transaction gives all three the same now(), so their times are set here (the
    # set_updated_at trigger keeps an updated_at the UPDATE sets itself). Used last: b, c, a,
    # which is neither the order they were made in nor its reverse.
    now = datetime.now(UTC)
    for reply, days_ago in zip(asked, (3, 1, 2), strict=True):
        company.execute(
            update(models.Conversation)
            .where(models.Conversation.id == reply["conversation_id"])
            .values(updated_at=now - timedelta(days=days_ago))
        )
    company.commit()
    listed = api.get(CONVERSATIONS, headers=as_user("eng.member")).json()
    assert [c["title"] for c in listed] == ["b", "c", "a"]
    assert [c["id"] for c in listed] == [asked[i]["conversation_id"] for i in (1, 2, 0)]


class NoAnswer(StubLLM):
    def answer(self, *args, **kwargs):
        raise LLMUnavailable("down")


def _failed_events(db: Session) -> list[dict]:
    events = db.scalars(select(AuditEvent).where(AuditEvent.type == "chat")).all()
    return [e.detail for e in events if e.detail.get("status") == "failed"]


def test_a_failed_answer_leaves_no_empty_conversation(company):
    with pytest.raises(pipeline.ChatFailed):
        ask(company, "eng.member", stub=NoAnswer())
    assert company.scalars(select(models.Conversation)).all() == []
    # The event can't name a conversation that no longer exists (#35 review).
    [failed] = _failed_events(company)
    assert "conversation_id" not in failed


def test_a_failed_follow_up_still_names_its_conversation(company):
    first = ask(company, "eng.member")
    with pytest.raises(pipeline.ChatFailed):
        ask(company, "eng.member", conversation_id=first.conversation_id, stub=NoAnswer())
    [failed] = _failed_events(company)
    assert failed["conversation_id"] == first.conversation_id
    assert company.get(models.Conversation, first.conversation_id).message_count == 2


# Two requests at once (#35 review). These use real connections that commit for real, like
# tests/test_concurrency.py, so the fixture removes their rows afterwards.

RACER = DEV_USERS["eng.member"].model_copy(update={"user_id": "race-conversations"})
BEFORE = Scope(pools=frozenset())
AFTER = Scope(
    pools=frozenset(
        {Pool(department="finance", source_type=SourceType.DOCS, sensitivity=Sensitivity.PUBLIC)}
    )
)


@pytest.fixture
def racer(db_engine: Engine) -> Iterator[Engine]:
    try:
        yield db_engine
    finally:
        with db_engine.begin() as c:
            mine = "SELECT id FROM conversations WHERE user_id = :u"
            c.execute(
                text(f"DELETE FROM messages WHERE conversation_id IN ({mine})"),
                {"u": "race-conversations"},
            )
            c.execute(
                text("DELETE FROM conversations WHERE user_id = :u"), {"u": "race-conversations"}
            )


def _reply(answer: str) -> ChatResponse:
    return ChatResponse(
        conversation_id="-", answer=answer, sources=[], denied=[], status="answered"
    )


def test_two_questions_at_once_in_one_conversation_both_keep_their_turns(racer):
    with Session(racer) as s:
        started = conversations.open_conversation(s, RACER, BEFORE, None, "q1")
        conversations.add_turn(s, started, "q1", _reply("a1"))
        s.commit()
        key = str(started.id)
    # Two tabs ask in the same conversation: both read it (two messages) before either adds.
    first, second = Session(racer), Session(racer)
    one = conversations.open_conversation(first, RACER, BEFORE, key, "q2")
    two = conversations.open_conversation(second, RACER, BEFORE, key, "q3")
    conversations.add_turn(first, one, "q2", _reply("a2"))  # not committed yet
    failures: list[Exception] = []

    def ask_in_the_other_tab() -> None:
        try:
            conversations.add_turn(second, two, "q3", _reply("a3"))
            second.commit()
        except Exception as exc:  # noqa: BLE001 - reported below
            failures.append(exc)

    other = threading.Thread(target=ask_in_the_other_tab)
    other.start()
    other.join(0.5)  # let it reach the database and wait there
    first.commit()
    other.join(10)
    first.close()
    second.close()

    assert failures == []
    with Session(racer) as s:
        stored = s.execute(
            select(models.Message.position, models.Message.text)
            .where(models.Message.conversation_id == key)
            .order_by(models.Message.position)
        ).all()
        assert [p for p, _ in stored] == [0, 1, 2, 3, 4, 5]
        assert [t for _, t in stored] == ["q1", "a1", "q2", "a2", "q3", "a3"]
        assert s.get(models.Conversation, key).message_count == 6


def test_closing_old_conversations_holds_no_lock_while_the_model_works(racer):
    with Session(racer) as s:
        conversations.open_conversation(s, RACER, BEFORE, None, "before the grant")
        s.commit()
    # A question after the user's scope changed closes the old conversation, then calls the
    # model, with its transaction open until the answer is stored...
    asking = Session(racer)
    conversations.open_conversation(asking, RACER, AFTER, None, "after the grant")
    try:
        # ...meanwhile the sidebar lists conversations, which closes the same rows. It must not
        # wait for the answer (up to ~20 s with a real model).
        with Session(racer) as listing:
            listing.execute(text("SET LOCAL lock_timeout = '500ms'"))
            assert conversations.list_open(listing, RACER, AFTER) == []
            listing.commit()
    finally:
        asking.rollback()
        asking.close()


# A conversation closed while its answer was being made (#35 review)


def test_a_conversation_closed_while_answering_gets_no_new_turn(company):
    first = ask(company, "eng.member")
    closed_id = first.conversation_id

    class ClosingStub(StubLLM):
        """Another tab's list closes the conversation while this question is answered."""

        def answer(self, *args, **kwargs):
            company.execute(
                update(models.Conversation)
                .where(models.Conversation.id == closed_id)
                .values(closed_at=datetime.now(UTC))
            )
            return super().answer(*args, **kwargs)

    second = ask(company, "eng.member", conversation_id=closed_id, stub=ClosingStub())

    assert second.conversation_id != closed_id  # the page clears the old answers on this
    company.expire_all()
    old = company.get(models.Conversation, closed_id)
    assert old.message_count == 2  # nothing was added to the closed one
    new = company.get(models.Conversation, second.conversation_id)
    assert new.message_count == 2 and new.closed_at is None
    # Started under the question's own scope, so the next list closes it too if that changed.
    assert new.scope_fingerprint == old.scope_fingerprint
    stored = company.execute(
        select(models.Message.position, models.Message.role)
        .where(models.Message.conversation_id == new.id)
        .order_by(models.Message.position)
    ).all()
    assert [tuple(r) for r in stored] == [(0, "user"), (1, "assistant")]
    events = company.scalars(select(AuditEvent).where(AuditEvent.type == "chat")).all()
    assert events[-1].detail["conversation_id"] == second.conversation_id
