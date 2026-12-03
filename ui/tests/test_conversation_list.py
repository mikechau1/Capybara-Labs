"""Card M3-06: opening a stored conversation from the chat sidebar (fake API)."""

import pytest
from streamlit.testing.v1 import AppTest

from components.answer import STATUS_MESSAGES
from components.conversation_list import CLOSED, DELETED, RESTARTED, to_turns
from core import api_client
from core.api_client import ApiError

ME = {
    "user_id": "u-1",
    "username": "eng.member",
    "display_name": "Eli",
    "department": "engineering",
    "role": "member",
    "is_admin": False,
}
SOURCE = {
    "number": 1,
    "title": "Runbook",
    "department": "engineering",
    "source_type": "docs",
    "link": "https://example.com/r",
    "snippet": "Nightly at 02:00 UTC.",
}
STORED = {
    "id": "c1",
    "title": "When does the export run?",
    "updated_at": "2026-12-01T09:00:00+00:00",
    "messages": [
        {"role": "user", "text": "When does the export run?", "sources": [], "denied": []},
        {"role": "assistant", "text": "Nightly at 02:00 UTC [1].", "sources": [SOURCE],
         "denied": [{"department": "finance", "source_type": "docs"}]},
    ],
}  # fmt: skip


class FakeApi:
    """Lists the open conversations (c1, plus any `listed`), like the API: an answer in a new
    conversation lists that one and no longer the one asked in, which the API closed."""

    def __init__(self, missing=False, error=None, replies=(), listed=()):
        self.missing = missing
        self.error = error
        self.replies = list(replies)
        self.asked: list[dict] = []
        self.listed = ["c1", *listed]

    def __call__(self, method, path, **kwargs):
        if path == "/conversations":
            return [
                {"id": c, "title": f"Conversation {c}", "updated_at": STORED["updated_at"]}
                for c in self.listed
            ]
        if path == "/conversations/c1":
            if self.error is not None:
                raise self.error
            if self.missing:
                raise ApiError(404, "No conversation with that ID.")
            return STORED
        if (method, path) == ("POST", "/chat"):
            self.asked.append(kwargs["json"])
            reply = self.replies.pop(0)
            if reply["conversation_id"] not in self.listed:
                if kwargs["json"].get("conversation_id") in self.listed:
                    self.listed.remove(kwargs["json"]["conversation_id"])
                self.listed.insert(0, reply["conversation_id"])
            return reply
        raise ApiError(501, "Not implemented yet.")


def _answer(conversation_id: str, text: str) -> dict:
    return {
        "conversation_id": conversation_id,
        "answer": text,
        "sources": [],
        "denied": [],
        "status": "answered",
    }


def _shown(at: AppTest) -> str:
    return " ".join(e.value for e in [*at.markdown, *at.text])


def _page(me: dict) -> None:
    import streamlit as st

    from views import chat

    st.session_state["me"] = me
    chat.render()


def test_stored_messages_become_the_chat_pages_turns():
    [turn] = to_turns(STORED)
    assert turn["question"] == "When does the export run?"
    assert turn["response"]["answer"] == "Nightly at 02:00 UTC [1]."
    assert turn["response"]["sources"] == [SOURCE]
    assert turn["response"]["conversation_id"] == "c1"


def _stored_with(status: str | None) -> dict:
    question, answer = STORED["messages"]
    if status is not None:
        answer = {**answer, "status": status}
    return {**STORED, "messages": [question, answer]}


@pytest.mark.parametrize("status", ["answered", "no_access", "nothing_found"])
def test_a_reopened_answer_keeps_its_status(status):
    [turn] = to_turns(_stored_with(status))
    assert turn["response"]["status"] == status


def test_an_answer_stored_before_statuses_were_kept_shows_as_answered():
    """Answers stored before migration 0009 have no status (null): shown as before."""
    [turn] = to_turns(_stored_with(None))
    assert turn["response"]["status"] == "answered"
    stored = _stored_with(None)
    stored["messages"][1] = {**stored["messages"][1], "status": None}
    [turn] = to_turns(stored)
    assert turn["response"]["status"] == "answered"


def test_a_reopened_no_access_answer_says_so_again(monkeypatch):
    fake = FakeApi()

    def api(method, path, **kwargs):
        if path == "/conversations/c1":
            return _stored_with("no_access")
        return fake(method, path, **kwargs)

    monkeypatch.setattr(api_client, "_request", api)
    at = AppTest.from_function(_page, kwargs={"me": ME}).run()
    at.sidebar.button(key="conv-c1").click().run()
    assert not at.exception
    assert [e.value for e in at.info] == [STATUS_MESSAGES["no_access"]]


def test_selecting_a_conversation_shows_its_messages(monkeypatch):
    monkeypatch.setattr(api_client, "_request", FakeApi())
    at = AppTest.from_function(_page, kwargs={"me": ME}).run()
    at.sidebar.button(key="conv-c1").click().run()
    assert not at.exception
    assert at.session_state["conversation_id"] == "c1"
    # Answers are markdown; titles may be plain text (card M3-08 shows them with st.text).
    page = " ".join(e.value for e in [*at.markdown, *at.text])
    assert "Nightly at 02:00 UTC" in page and "Runbook" in page


def test_a_conversation_closed_meanwhile_starts_afresh(monkeypatch):
    monkeypatch.setattr(api_client, "_request", FakeApi(missing=True))
    at = AppTest.from_function(_page, kwargs={"me": ME}).run()
    at.sidebar.button(key="conv-c1").click().run()
    assert not at.exception
    assert at.session_state["chat_turns"] == []  # a new conversation starts
    assert CLOSED in " ".join(c.value for c in at.sidebar.caption)


# After the user's access changed (#35 review)


def test_an_answer_in_a_new_conversation_clears_the_old_answers(monkeypatch):
    # Asked in c1 after a grant was revoked: the API closed c1 and answered in c2. c1's answers
    # may come from the revoked access, so they leave the page.
    api = FakeApi(replies=[_answer("c2", "Asked again\\.")])
    monkeypatch.setattr(api_client, "_request", api)
    at = AppTest.from_function(_page, kwargs={"me": ME}).run()
    at.sidebar.button(key="conv-c1").click().run()
    assert "Nightly at 02:00 UTC" in _shown(at)
    at.chat_input[0].set_value("And on weekends?").run()
    assert not at.exception
    assert api.asked == [{"question": "And on weekends?", "conversation_id": "c1"}]
    assert at.session_state["conversation_id"] == "c2"
    assert "Nightly at 02:00 UTC" not in _shown(at) and "Asked again" in _shown(at)
    assert RESTARTED in " ".join(c.value for c in at.sidebar.caption)


def test_an_answer_in_the_same_conversation_keeps_the_earlier_ones(monkeypatch):
    monkeypatch.setattr(api_client, "_request", FakeApi(replies=[_answer("c1", "Weekends too\\.")]))
    at = AppTest.from_function(_page, kwargs={"me": ME}).run()
    at.sidebar.button(key="conv-c1").click().run()
    at.chat_input[0].set_value("And on weekends?").run()
    assert not at.exception
    assert "Nightly at 02:00 UTC" in _shown(at) and "Weekends too" in _shown(at)
    assert RESTARTED not in " ".join(c.value for c in at.sidebar.caption)


@pytest.mark.parametrize(
    "error", [ApiError(503, "The service is busy."), ApiError(0, "Can't reach the API.")]
)
def test_failing_to_open_another_conversation_keeps_this_one(monkeypatch, error):
    # Only a 404 means "closed". A brief outage must not wipe the chat on screen (#35 review).
    monkeypatch.setattr(api_client, "_request", FakeApi(error=error, listed=["c0"]))
    at = AppTest.from_function(_page, kwargs={"me": ME})
    at.session_state["conversation_id"] = "c0"
    at.session_state["chat_turns"] = [
        {"question": "Earlier?", "response": _answer("c0", "Still here\\.")}
    ]
    at.run()
    at.sidebar.button(key="conv-c1").click().run()
    assert not at.exception
    assert at.session_state["conversation_id"] == "c0"
    assert "Still here" in _shown(at)
    assert error.detail in " ".join(c.value for c in at.sidebar.caption)


def test_a_conversation_that_leaves_the_list_takes_its_answers_off_the_page(monkeypatch):
    # #35 review: a grant was revoked, and the sidebar's list call closed c1. Its answers may
    # come from the revoked access, so they leave the page at once, not at the next question.
    api = FakeApi()
    monkeypatch.setattr(api_client, "_request", api)
    at = AppTest.from_function(_page, kwargs={"me": ME}).run()
    at.sidebar.button(key="conv-c1").click().run()
    assert "Nightly at 02:00 UTC" in _shown(at)

    api.listed.remove("c1")  # closed by the next list call
    at.run()
    assert not at.exception
    assert at.session_state["chat_turns"] == []  # a new conversation starts
    assert "Nightly at 02:00 UTC" not in _shown(at)
    assert CLOSED in " ".join(c.value for c in at.sidebar.caption)


def test_new_conversation_clears_the_page_at_once(monkeypatch):
    # #35 review: chat.py had already read the old turns when the button changed the state,
    # so they stayed on the page until the next click.
    monkeypatch.setattr(api_client, "_request", FakeApi())
    at = AppTest.from_function(_page, kwargs={"me": ME}).run()
    at.sidebar.button(key="conv-c1").click().run()
    assert "Nightly at 02:00 UTC" in _shown(at)

    [new] = [b for b in at.sidebar.button if b.label == "New conversation"]
    new.click().run()
    assert not at.exception
    assert at.session_state["chat_turns"] == []  # a new conversation starts
    assert "Nightly at 02:00 UTC" not in _shown(at)


class DeletingApi(FakeApi):
    """FakeApi that also deletes: a deleted conversation leaves the list, like the API."""

    def __init__(self, **kwargs):
        super().__init__(listed=("c2",), **kwargs)
        self.deleted: list[str] = []

    def __call__(self, method, path, **kwargs):
        if method == "DELETE":
            conversation_id = path.removeprefix("/conversations/")
            if self.error is not None:
                raise self.error
            self.deleted.append(conversation_id)
            self.listed.remove(conversation_id)
            return None
        return super().__call__(method, path, **kwargs)


def test_a_conversation_can_be_deleted_from_the_sidebar(monkeypatch):
    api = DeletingApi()
    monkeypatch.setattr(api_client, "_request", api)
    at = AppTest.from_function(_page, kwargs={"me": ME}).run()
    at.sidebar.button(key="delete-c2").click().run()
    assert not at.exception
    assert api.deleted == ["c2"]
    assert [b.key for b in at.sidebar.button if b.key and b.key.startswith("conv-")] == ["conv-c1"]
    assert DELETED in [c.value for c in at.sidebar.caption]


def test_deleting_the_open_conversation_clears_the_chat(monkeypatch):
    api = DeletingApi()
    monkeypatch.setattr(api_client, "_request", api)
    at = AppTest.from_function(_page, kwargs={"me": ME}).run()
    at.sidebar.button(key="conv-c1").click().run()
    assert "Nightly at 02:00 UTC" in _shown(at)
    at.sidebar.button(key="delete-c1").click().run()
    assert not at.exception
    assert api.deleted == ["c1"]
    assert "Nightly at 02:00 UTC" not in _shown(at)
    assert at.session_state["chat_turns"] == []  # a new conversation starts
    captions = [c.value for c in at.sidebar.caption]
    assert DELETED in captions and CLOSED not in captions  # not "your access changed"


def test_a_failed_delete_keeps_the_conversation_and_says_why(monkeypatch):
    api = DeletingApi(error=ApiError(500, "The API failed."))
    monkeypatch.setattr(api_client, "_request", api)
    at = AppTest.from_function(_page, kwargs={"me": ME}).run()
    at.sidebar.button(key="delete-c2").click().run()
    assert not at.exception
    assert "conv-c2" in [b.key for b in at.sidebar.button]
    assert "The API failed." in [c.value for c in at.sidebar.caption]


def _logged_in_page() -> None:
    from core import auth
    from views import chat

    auth.ensure_logged_in()  # the sidebar's Dev login list
    chat.render()


def test_switching_dev_user_clears_the_chat_without_saying_access_changed(monkeypatch):
    import streamlit as st

    from core import config

    def api(method, path, **kwargs):
        user = st.session_state.get("dev_user", "eng.member")
        if path == "/conversations":  # only Eli has a conversation
            when = STORED["updated_at"]
            return [{"id": "c1", "title": "c1", "updated_at": when}] if user == "eng.member" else []
        if path == "/conversations/c1":
            return STORED
        if path == "/me":
            return {**ME, "username": user}
        raise ApiError(501, "Not implemented yet.")

    monkeypatch.setattr(config, "AUTH_MODE", "dev")
    monkeypatch.setattr(api_client, "_request", api)
    at = AppTest.from_function(_logged_in_page).run()
    at.sidebar.button(key="conv-c1").click().run()
    assert "Nightly at 02:00 UTC" in _shown(at)

    at.sidebar.selectbox[0].select("fin.member").run()

    assert not at.exception
    assert "Nightly at 02:00 UTC" not in _shown(at)  # Eli's answers leave the page
    assert CLOSED not in [c.value for c in at.sidebar.caption]  # and nothing says access changed
    assert at.session_state["chat_turns"] == []  # a new conversation starts


def test_switching_back_to_a_dev_user_brings_back_their_chat(monkeypatch):
    import streamlit as st

    from core import config

    def api(method, path, **kwargs):
        user = st.session_state.get("dev_user", "eng.member")
        if path == "/conversations":  # only Eli has a conversation, and it stays open
            when = STORED["updated_at"]
            return [{"id": "c1", "title": "c1", "updated_at": when}] if user == "eng.member" else []
        if path == "/conversations/c1":
            return STORED
        if path == "/me":
            return {**ME, "username": user}
        raise ApiError(501, "Not implemented yet.")

    monkeypatch.setattr(config, "AUTH_MODE", "dev")
    monkeypatch.setattr(api_client, "_request", api)
    at = AppTest.from_function(_logged_in_page).run()
    at.sidebar.button(key="conv-c1").click().run()
    at.sidebar.selectbox[0].select("fin.owner").run()  # e.g. to approve a request
    assert "Nightly at 02:00 UTC" not in _shown(at)

    at.sidebar.selectbox[0].select("eng.member").run()

    assert not at.exception
    assert "Nightly at 02:00 UTC" in _shown(at)  # Eli's chat is back as he left it
    assert CLOSED not in [c.value for c in at.sidebar.caption]
