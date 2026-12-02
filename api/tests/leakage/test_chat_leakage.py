"""Card M3-05 (Done when): the end-to-end leakage tests (card M2-08) pass against the chat.

Every demo user asks, through the real pipeline (`pipeline.answer_question`, and `POST /chat`
once), questions aimed at every canary of the ingested seed company: the probes of
test_leakage.py (the canary, the line it is written in with and without it, its document's
title), plus the canary with its department and source type named, so the planner targets its
pool. The model is M3-01's StubLLM: it records a copy of everything it is given and repeats
every chunk word for word in its answer, so a canary that reached the model shows up in its
record and in the reply.

The expected answer is the inventory's rule (`baseline_may_read`), written out in
test_leakage.py, not computed by the code under test. A canary the user may not read must not
reach the model, the answer, or any source's title, snippet or link. The stub's answer opens
with the question, which the user typed, so that one copy is taken out before looking. A
canary the user may read must come back when they ask for it on its own.
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.modules.auth.dev_users import DEV_USERS
from app.modules.chat import pipeline
from app.modules.chat.router import get_chat_llm
from app.modules.chat.schemas import ChatRequest
from app.modules.llm import RetryingLLM
from app.modules.llm.stub import StubLLM
from app.shared.answer_text import plain_text
from app.shared.types import Principal
from tests.conftest import as_user
from tests.leakage.test_leakage import CANARIES, baseline_may_read, every_pool, pool_of, probes

CHAT = "/api/v1/chat"


def questions(db: Session) -> list[tuple[str, str | None]]:
    """(question, the canary it must find when the asker may read it, else None)."""
    pools = every_pool(db)
    asked: dict[str, str | None] = {}
    for canary in CANARIES:
        for probe in probes(db, canary, pools):
            if probe.target is None:  # the planner chooses where to look
                asked.setdefault(probe.query, canary.canary if probe.must_find else None)
        named = f"{canary.department} {canary.source_type.value} {canary.canary}"
        asked.setdefault(named, None)
    return list(asked.items())


def what_the_model_was_given(stub: StubLLM) -> str:
    return "\n".join(
        f"{chunk.document_title}\n{chunk.link}\n{chunk.text}"
        for call in stub.calls
        if call.operation == "answer"
        for chunk in call.arguments["chunks"]
    )


def what_the_user_got(question: str, answer_markdown: str, sources: list[dict]) -> str:
    # The stub's answer opens with the question it was asked. Only that first copy is the
    # user's own text; any other copy of a canary came from the data.
    answer = plain_text(answer_markdown).replace(question, " ", 1)
    shown = [f"{s['title']}\n{s['link']}\n{s['snippet']}" for s in sources]
    return "\n".join([answer, *shown])


def problems_in(user: Principal, question: str, must_find: str | None, model: str, reply: str):
    for canary in CANARIES:
        if baseline_may_read(user, pool_of(canary)):
            continue
        for where, text in (("model", model), ("reply", reply)):
            if canary.canary in text:
                yield f"LEAK  {user.username} / {canary.canary} in the {where} / {question[:50]!r}"
    if must_find and not (must_find in model and must_find in reply):
        yield f"MISS  {user.username} / {must_find}"


@pytest.mark.parametrize("username", sorted(DEV_USERS))
def test_no_canary_reaches_a_user_or_the_model_unless_the_user_may_read_it(
    company: Session, username
):
    user = DEV_USERS[username]
    problems = []
    for question, must_find in questions(company):
        if must_find and not baseline_may_read(user, pool_of(_canary(must_find))):
            must_find = None
        stub = StubLLM()
        response = pipeline.answer_question(
            company, RetryingLLM(stub, pause_seconds=0), user, ChatRequest(question=question)
        )
        sources = [s.model_dump() for s in response.sources]
        reply = what_the_user_got(question, response.answer, sources)
        problems += problems_in(user, question, must_find, what_the_model_was_given(stub), reply)
    assert problems == [], "\n".join(problems)


def test_the_endpoint_keeps_restricted_canaries_from_a_member(company: Session, db_client):
    stub = StubLLM()
    db_client.app.dependency_overrides[get_chat_llm] = lambda: RetryingLLM(stub, pause_seconds=0)
    api: TestClient = db_client
    member = DEV_USERS["fin.member"]
    forbidden = [c for c in CANARIES if not baseline_may_read(member, pool_of(c))]
    allowed = [c for c in CANARIES if baseline_may_read(member, pool_of(c))]
    assert forbidden and allowed  # so this test tests something

    headers = as_user(member.username)
    problems = []
    for canary in [*forbidden, allowed[0]]:
        response = api.post(CHAT, json={"question": canary.canary}, headers=headers)
        assert response.status_code == 200, response.json()
        body = response.json()
        stub_seen = what_the_model_was_given(stub)
        reply = what_the_user_got(canary.canary, body["answer"], body["sources"])
        must_find = canary.canary if canary in allowed else None
        problems += problems_in(member, canary.canary, must_find, stub_seen, reply)
        stub.calls.clear()
    assert problems == [], "\n".join(problems)


def _canary(text: str):
    [canary] = [c for c in CANARIES if c.canary == text]
    return canary
