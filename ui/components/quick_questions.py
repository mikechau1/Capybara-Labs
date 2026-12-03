"""Quick questions on the Ask page: one click asks a saved or suggested question. Card M3-06.

The API (GET /quick-questions) lists the user's saved questions first, then suggestions for
their kind of user (api/app/modules/chat/quick_questions.py). Clicking one asks it like a
typed question. Each question asked gets a bookmark button that saves it
(`render_save_button`); saved ones can be deleted under "Manage saved".

Question texts are shown as button labels and with `st.text`: never as markdown.
"""

import hashlib
from collections.abc import Callable

import streamlit as st

from components.common import show_api_error
from core import api_client

MAX_CHARS = 500  # the API's limit for a saved question
SAVED = "Saved to your quick questions."


def _key(prefix: str, text: str) -> str:
    return f"{prefix}-{hashlib.sha1(text.encode()).hexdigest()[:12]}"


def _label(text: str) -> str:
    # Button labels read markdown; a question is shown as typed.
    return "".join("\\" + c if c in "\\`*_[]()#+-.!<>:|~$" else c for c in text)


def render_quick_questions(on_click: Callable[[str], None]) -> None:
    """The quick-question buttons. Clicking one calls `on_click(text)` before the next run, so
    that run can show the question at once."""
    try:
        items = api_client.get("/quick-questions")
    except api_client.ApiError:
        return  # optional: the page works without them
    if notice := st.session_state.pop("quick_notice", None):
        st.caption(notice)
    if not items:
        return
    st.caption("Quick questions")
    with st.container(horizontal=True, gap="small"):
        for item in items:
            icon = ":material/lightbulb:" if item["suggested"] else ":material/bookmark:"
            st.button(
                _label(item["text"]),
                key=_key("quick", item["text"]),
                icon=icon,
                on_click=on_click,
                args=(item["text"],),
            )
        saved = [item for item in items if not item["suggested"]]
        if saved:
            with st.popover("Manage saved", icon=":material/edit:"):
                for item in saved:
                    text, bin_ = st.columns([6, 1], vertical_alignment="center")
                    text.text(item["text"])
                    if bin_.button(
                        "",
                        icon=":material/delete:",
                        key=f"quick-delete-{item['id']}",
                        help="Delete this saved question",
                    ):
                        _delete(item["id"])


def render_save_button(question: str, key: str) -> None:
    """A bookmark button that saves `question` as a quick question."""
    if len(question) > MAX_CHARS or not question.strip():
        return
    if st.button("", icon=":material/bookmark_add:", key=key, help="Save as a quick question"):
        try:
            api_client.post("/quick-questions", json={"text": question})
        except api_client.ApiError as err:
            show_api_error(err)
            return
        st.session_state["quick_notice"] = SAVED
        st.rerun()


def _delete(quick_question_id: str) -> None:
    try:
        api_client.delete(f"/quick-questions/{quick_question_id}")
    except api_client.ApiError as err:
        if err.status_code != 404:  # 404: already gone
            show_api_error(err)
            return
    st.rerun()
