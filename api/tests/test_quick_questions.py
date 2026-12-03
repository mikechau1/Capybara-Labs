"""Quick questions: saved per user, plus suggestions per kind of user (chat/quick_questions.py)."""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.modules.auth.dev_users import DEV_USERS
from app.modules.chat import models
from app.modules.chat.quick_questions import (
    MAX_SAVED,
    SUGGESTED,
    SUGGESTED_FOR_ADMIN,
    suggested_for,
)
from app.modules.chat.schemas import ChatRequest
from tests.conftest import as_user

QUICK = "/api/v1/quick-questions"


def texts(api: TestClient, user: str) -> list[tuple[str, bool]]:
    return [(q["text"], q["suggested"]) for q in api.get(QUICK, headers=as_user(user)).json()]


def save(api: TestClient, user: str, text: str):
    return api.post(QUICK, json={"text": text}, headers=as_user(user))


@pytest.mark.parametrize("user", sorted(DEV_USERS))
def test_every_demo_user_gets_suggestions_for_their_kind_of_user(user):
    principal = DEV_USERS[user]
    suggestions = suggested_for(principal)
    assert 7 <= len(suggestions) <= 8
    expected = (
        SUGGESTED_FOR_ADMIN
        if principal.is_admin
        else SUGGESTED[(principal.department, principal.role)]
    )
    assert suggestions == expected


def test_each_kind_of_user_has_questions_of_its_own():
    """Besides the shared demo questions, each kind of user gets at least three no other kind
    gets, about what they in particular can read."""
    kinds = {**{f"{d}/{r}": qs for (d, r), qs in SUGGESTED.items()}, "admin": SUGGESTED_FOR_ADMIN}
    for kind, questions in kinds.items():
        assert len(set(questions)) == len(questions), kind  # no repeats in one list
        others = {q for k, qs in kinds.items() if k != kind for q in qs}
        own = [q for q in questions if q not in others]
        assert len(own) >= 3, (kind, own)


def test_every_suggestion_is_a_valid_question():
    every = [q for qs in SUGGESTED.values() for q in qs] + SUGGESTED_FOR_ADMIN
    for text in every:
        ChatRequest(question=text)  # asked through POST /chat like any question
        assert len(text) <= 120 and text == " ".join(text.split())


def test_the_list_holds_the_users_suggestions(db_client):
    suggestions = suggested_for(DEV_USERS["fin.member"])
    assert texts(db_client, "fin.member") == [(t, True) for t in suggestions]


def test_a_saved_question_comes_first_and_only_for_its_owner(db, db_client):
    commits = []
    commit = db.commit
    db.commit = lambda: (commits.append(True), commit())  # this test's commits are savepoints
    saved = save(db_client, "eng.member", "  What changed in   the deploy freeze?  ")
    assert saved.status_code == 201
    assert commits  # saved for real, not rolled back with the request
    body = saved.json()
    assert body["text"] == "What changed in the deploy freeze?" and body["suggested"] is False
    mine = texts(db_client, "eng.member")
    assert mine[0] == ("What changed in the deploy freeze?", False)
    assert ("What changed in the deploy freeze?", False) not in texts(db_client, "eng.manager")


def test_saving_twice_keeps_one(db, db_client):
    first = save(db_client, "eng.member", "Weekly status?").json()
    again = save(db_client, "eng.member", "Weekly status?").json()
    assert first["id"] == again["id"]
    count = select(func.count()).select_from(models.QuickQuestion)
    assert db.scalar(count) == 1


def test_a_saved_suggestion_is_listed_once(db_client):
    suggestion = suggested_for(DEV_USERS["eng.member"])[0]
    save(db_client, "eng.member", suggestion)
    listed = texts(db_client, "eng.member")
    assert listed.count((suggestion, False)) == 1 and (suggestion, True) not in listed


def test_the_owner_deletes_a_saved_question_and_nobody_else_can(db, db_client):
    qid = save(db_client, "fin.owner", "Month-end checklist?").json()["id"]
    commits = []
    commit = db.commit
    db.commit = lambda: (commits.append(True), commit())
    for someone_else in ("fin.member", "app.admin"):
        refused = db_client.delete(f"{QUICK}/{qid}", headers=as_user(someone_else))
        assert refused.status_code == 404
    assert db_client.delete(f"{QUICK}/{qid}", headers=as_user("fin.owner")).status_code == 204
    assert commits
    assert ("Month-end checklist?", False) not in texts(db_client, "fin.owner")
    assert db.get(models.QuickQuestion, uuid.UUID(qid)) is None


@pytest.mark.parametrize("bad_id", ["nope", str(uuid.uuid4())])
def test_deleting_an_unknown_saved_question_is_not_found(db_client, bad_id):
    assert db_client.delete(f"{QUICK}/{bad_id}", headers=as_user("eng.member")).status_code == 404


@pytest.mark.parametrize("text", ["", "   ", "​", "x" * 501])
def test_empty_or_too_long_questions_are_refused(db_client, text):
    assert save(db_client, "eng.member", text).status_code == 422


def test_there_is_a_limit_per_user(db_client):
    for n in range(MAX_SAVED):
        assert save(db_client, "eng.member", f"Question {n}?").status_code == 201
    over = save(db_client, "eng.member", "One too many?")
    assert over.status_code == 409
    assert save(db_client, "eng.member", "Question 0?").status_code == 201  # already saved: fine
    assert save(db_client, "eng.owner", "One too many?").status_code == 201  # per user


def test_quick_questions_need_a_login(client):
    assert client.get(QUICK).status_code == 401
