"""Quick questions on the Ask page (components/quick_questions.py), against a fake API."""

from streamlit.testing.v1 import AppTest

from components.quick_questions import SAVED, _key, _label
from core import api_client
from core.api_client import ApiError

ME = {
    "user_id": "u-1",
    "username": "fin.member",
    "display_name": "Fiona",
    "department": "finance",
    "role": "member",
    "is_admin": False,
}
SUGGESTION = "What's the status of the Q4 vendor payments hold?"
MINE = "Month-end checklist?"


def _answer(question: str) -> dict:
    return {
        "conversation_id": "c1",
        "answer": f"Answer to: {question}",
        "sources": [],
        "denied": [],
        "status": "answered",
    }


class FakeApi:
    def __init__(self, list_error=None):
        self.saved = [{"id": "q1", "text": MINE, "suggested": False}]
        self.asked: list[str] = []
        self.posted: list[str] = []
        self.deleted: list[str] = []
        self.list_error = list_error

    def __call__(self, method, path, **kwargs):
        if path == "/quick-questions" and method == "GET":
            if self.list_error:
                raise self.list_error
            return [*self.saved, {"id": None, "text": SUGGESTION, "suggested": True}]
        if path == "/quick-questions" and method == "POST":
            text = kwargs["json"]["text"]
            self.posted.append(text)
            self.saved.insert(
                0, {"id": f"q{len(self.posted) + 1}", "text": text, "suggested": False}
            )
            return self.saved[0]
        if path.startswith("/quick-questions/") and method == "DELETE":
            qid = path.rsplit("/", 1)[1]
            self.deleted.append(qid)
            self.saved = [q for q in self.saved if q["id"] != qid]
            return None
        if path == "/conversations":  # once asked, the answer's conversation is listed
            when = "2026-12-03T00:00:00+00:00"
            return [{"id": "c1", "title": "q", "updated_at": when}] if self.asked else []
        if (method, path) == ("POST", "/chat"):
            self.asked.append(kwargs["json"]["question"])
            return _answer(kwargs["json"]["question"])
        raise ApiError(501, "Not implemented yet.")


def _page(me: dict) -> None:
    import streamlit as st

    from views import chat

    st.session_state["me"] = me
    chat.render()


def page(monkeypatch, api: FakeApi) -> AppTest:
    monkeypatch.setattr(api_client, "_request", api)
    return AppTest.from_function(_page, kwargs={"me": ME}).run()


def shown(at: AppTest) -> str:
    return " ".join(e.value for e in [*at.markdown, *at.text])


def test_saved_and_suggested_questions_are_buttons(monkeypatch):
    at = page(monkeypatch, FakeApi())
    assert not at.exception
    labels = {b.key: b.label for b in at.button}
    assert labels[_key("quick", MINE)] == _label(MINE)
    assert labels[_key("quick", SUGGESTION)] == _label(SUGGESTION)


def test_clicking_one_asks_it(monkeypatch):
    api = FakeApi()
    at = page(monkeypatch, api)
    at.button(key=_key("quick", SUGGESTION)).click().run()
    assert not at.exception
    assert api.asked == [SUGGESTION]
    assert f"Answer to: {SUGGESTION}" in shown(at)
    at.run()  # a later run doesn't ask it again
    assert api.asked == [SUGGESTION]


def test_a_question_asked_can_be_saved(monkeypatch):
    api = FakeApi()
    at = page(monkeypatch, api)
    at.chat_input[0].set_value("Who approves hotel exceptions?").run()
    at.button(key="save-question-0").click().run()
    assert not at.exception
    assert api.posted == ["Who approves hotel exceptions?"]
    assert SAVED in [c.value for c in at.caption]
    assert _key("quick", "Who approves hotel exceptions?") in [b.key for b in at.button]


def test_a_saved_question_can_be_deleted(monkeypatch):
    api = FakeApi()
    at = page(monkeypatch, api)
    at.button(key="quick-delete-q1").click().run()
    assert not at.exception
    assert api.deleted == ["q1"]
    assert _key("quick", MINE) not in [b.key for b in at.button]


def test_the_page_works_without_them(monkeypatch):
    at = page(monkeypatch, FakeApi(list_error=ApiError(500, "The API failed.")))
    assert not at.exception
    assert not [b for b in at.button if (b.key or "").startswith("quick-")]
    assert at.chat_input


def test_a_question_is_shown_as_typed_not_as_markdown():
    assert _label("**Q4** [link](x)") == "\\*\\*Q4\\*\\* \\[link\\]\\(x\\)"


class FailingChat(FakeApi):
    def __call__(self, method, path, **kwargs):
        if (method, path) == ("POST", "/chat"):
            self.asked.append(kwargs["json"]["question"])
            raise ApiError(503, "The model is busy. Try again in a moment.")
        return super().__call__(method, path, **kwargs)


def test_a_failed_question_is_shown_with_its_error_and_not_asked_again(monkeypatch):
    api = FailingChat()
    at = page(monkeypatch, api)
    at.button(key=_key("quick", SUGGESTION)).click().run()
    assert not at.exception
    assert SUGGESTION in [t.value for t in at.text]  # in the chat, as typed
    assert f"Not answered: {SUGGESTION}" in [t.value for t in at.text]
    assert "The model is busy. Try again in a moment." in [e.value for e in at.error]
    at.run()  # the next interaction doesn't ask it again behind the user's back
    assert api.asked == [SUGGESTION]
