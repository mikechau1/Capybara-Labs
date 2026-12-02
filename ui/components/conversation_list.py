"""Conversation list in the chat sidebar. Cards M3-06 (API, and loading a conversation) and
M3-08 (this component's look).

Selecting a conversation loads its messages (GET /conversations/{id}) into the chat, so asking
next continues it. A conversation can vanish between listing and opening: the API closes it when
the user's access changed (card M3-06), and then answers 404; the chat says so and starts afresh.
Any other error leaves the chat on screen as it was.

Asking in a closed conversation gets an answer in a new one (the API starts it). Then the old
answers leave the page (`answered_in`): they may come from access the user no longer has. The
same happens without a question: when the conversation on screen is no longer in the list (the
list call is what closes it), its answers leave the page (`_clear_if_closed`).

Each conversation has a delete button next to it (DELETE /conversations/{id}). Deleting the one
on screen clears the chat first, so it doesn't read as closed by an access change.
"""

import streamlit as st

from core import api_client

CLOSED = "That conversation was closed because your access changed. Ask again to start a new one."
DELETED = "Conversation deleted."
RESTARTED = (
    "Your access changed, so that question started a new conversation. The answers from before "
    "were cleared."
)


def render_conversation_list() -> str | None:
    """Show the user's conversations; return the selected ID, or None for a new one."""
    with st.sidebar:
        st.subheader("Conversations")
        if st.button("New conversation", icon=":material/add:"):
            st.session_state["conversation_id"] = None
            st.session_state["chat_turns"] = []
            # The page has already read the old turns this run (#35 review): draw it again.
            st.rerun()
        if notice := st.session_state.pop("conversation_notice", None):
            st.caption(notice)
        try:
            conversations = api_client.get("/conversations")
        except api_client.ApiError as err:
            st.caption("Not built yet." if err.not_built_yet else err.detail)
            conversations = []
        else:
            _clear_if_closed(conversations)
        for conv in conversations:
            title, bin_ = st.columns([5, 1], vertical_alignment="center")
            if title.button(conv["title"], key=f"conv-{conv['id']}"):
                _load(conv["id"])
            if bin_.button(
                "",
                icon=":material/delete:",
                key=f"delete-{conv['id']}",
                help="Delete this conversation",
            ):
                _delete(conv["id"])
    return st.session_state.get("conversation_id")


def _clear_if_closed(conversations: list[dict]) -> None:
    """The conversation on screen left the list: the API closed it because the user's access
    changed (listing is what closes it). Its answers may come from that access, so they leave
    the page now, not only when the next question is asked."""
    current = st.session_state.get("conversation_id")
    if current is None or current in {c.get("id") for c in conversations}:
        return
    st.session_state["conversation_id"] = None
    st.session_state["chat_turns"] = []
    st.session_state["conversation_notice"] = CLOSED
    st.rerun()


def _delete(conversation_id: str) -> None:
    try:
        api_client.delete(f"/conversations/{conversation_id}")
    except api_client.ApiError as err:
        if err.status_code != 404:  # 404: already gone (closed, or deleted in another tab)
            st.session_state["conversation_notice"] = err.detail
            st.rerun()
            return
    if st.session_state.get("conversation_id") == conversation_id:
        st.session_state["conversation_id"] = None
        st.session_state["chat_turns"] = []
    st.session_state["conversation_notice"] = DELETED
    st.rerun()


def _load(conversation_id: str) -> None:
    try:
        conversation = api_client.get(f"/conversations/{conversation_id}")
    except api_client.ApiError as err:
        if err.status_code == 404:  # closed (or never the user's): start afresh
            st.session_state["conversation_id"] = None
            st.session_state["chat_turns"] = []
            st.session_state["conversation_notice"] = CLOSED
        else:  # the API or the network failed: keep the conversation on screen
            st.session_state["conversation_notice"] = err.detail
        st.rerun()
        return
    st.session_state["conversation_id"] = conversation["id"]
    st.session_state["chat_turns"] = to_turns(conversation)
    st.rerun()


def answered_in(sent_id: str | None, response: dict) -> list[dict]:
    """The chat's turns, to add `response` to. An answer in another conversation than the one
    asked in means the API closed that one and started anew: its answers are cleared, and the
    sidebar says why."""
    if sent_id is not None and response["conversation_id"] != sent_id:
        st.session_state["chat_turns"] = []
        st.session_state["conversation_notice"] = RESTARTED
    st.session_state["conversation_id"] = response["conversation_id"]
    return st.session_state.setdefault("chat_turns", [])


def to_turns(conversation: dict) -> list[dict]:
    """The stored messages as the chat page's turns: each question with the answer shown for it.
    Each answer keeps its status, so "no access" and "nothing found" show the same notice as
    when they were asked. An answer stored before the API kept statuses (migration 0009) has
    none and shows as answered: its own text says when nothing was found or access was missing."""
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
                    "status": answer.get("status") or "answered",
                },
            }
        )
    return turns
