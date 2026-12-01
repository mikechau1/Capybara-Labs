"""Card M3-06: opening a stored conversation from the chat sidebar (fake API)."""

from streamlit.testing.v1 import AppTest

from components.conversation_list import CLOSED, to_turns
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
    def __init__(self, missing=False):
        self.missing = missing

    def __call__(self, method, path, **kwargs):
        if path == "/conversations":
            return [{k: STORED[k] for k in ("id", "title", "updated_at")}]
        if path == "/conversations/c1":
            if self.missing:
                raise ApiError(404, "No conversation with that ID.")
            return STORED
        raise ApiError(501, "Not implemented yet.")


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
    assert at.session_state["conversation_id"] is None
    assert CLOSED in " ".join(c.value for c in at.sidebar.caption)
