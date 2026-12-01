"""Conversation list in the chat sidebar. Cards M3-06 (API, and loading a conversation) and
M3-08 (this component's look).

Selecting a conversation loads its messages (GET /conversations/{id}) into the chat, so asking
next continues it. A conversation can vanish between listing and opening: the API closes it when
the user's access changed (card M3-06), and then answers 404; the chat says so and starts afresh.
"""

import streamlit as st

from core import api_client

CLOSED = "That conversation was closed because your access changed. Ask again to start a new one."


def render_conversation_list() -> str | None:
    """Show the user's conversations; return the selected ID, or None for a new one."""
    with st.sidebar:
        st.subheader("Conversations")
        if st.button("New conversation", icon=":material/add:"):
            st.session_state["conversation_id"] = None
            st.session_state["chat_turns"] = []
        if notice := st.session_state.pop("conversation_notice", None):
            st.caption(notice)
        try:
            conversations = api_client.get("/conversations")
        except api_client.ApiError as err:
            st.caption("Not built yet." if err.not_built_yet else err.detail)
            conversations = []
        for conv in conversations:
            if st.button(conv["title"], key=f"conv-{conv['id']}"):
                _load(conv["id"])
    return st.session_state.get("conversation_id")


def _load(conversation_id: str) -> None:
    try:
        conversation = api_client.get(f"/conversations/{conversation_id}")
    except api_client.ApiError as err:
        st.session_state["conversation_id"] = None
        st.session_state["chat_turns"] = []
        st.session_state["conversation_notice"] = CLOSED if err.status_code == 404 else err.detail
        st.rerun()
        return
    st.session_state["conversation_id"] = conversation["id"]
    st.session_state["chat_turns"] = to_turns(conversation)
    st.rerun()


def to_turns(conversation: dict) -> list[dict]:
    """The stored messages as the chat page's turns: each question with the answer shown for it.
    The answer's own text already says when nothing was found or access was missing, so the
    stored turns are shown as answered."""
    messages = conversation["messages"]
    turns = []
    for question, answer in zip(messages[::2], messages[1::2], strict=False):
        turns.append(
            {
                "question": question["text"],
                "response": {
                    "conversation_id": conversation["id"],
                    "answer": answer["text"],
                    "sources": answer.get("sources", []),
                    "denied": answer.get("denied", []),
                    "status": "answered",
                },
            }
        )
    return turns
