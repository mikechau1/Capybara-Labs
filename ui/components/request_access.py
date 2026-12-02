"""Request access dialog. Card M4-05 owns this file.

Opened from a denial notice in the chat (components/denial_notice.py). The justification starts
as the question that was denied and can be edited. It is checked here the way the API checks it
(card M4-04: not blank, at most MAX_JUSTIFICATION characters, sent without surrounding spaces),
so a mistake shows before anything is sent. The API's own refusals are shown in its words, e.g.
"You already have an open request for this." or a denial less than 7 days ago.
"""

import hashlib

import streamlit as st

from components.common import show_api_error
from core import api_client

MAX_JUSTIFICATION = 1000
SENT = "Request sent. Check its status under My access requests."


@st.dialog("Request access")
def open_request_dialog(department: str, source_type: str, question: str) -> None:
    request_form(department, source_type, question)


def request_form(department: str, source_type: str, question: str) -> None:
    name = department.title()
    st.write(f"Ask the {name} owner for access to {name} {source_type}.")
    # One box per question: Streamlit keeps a widget's value by its key, so a key shared by
    # every question about this pool would open with an earlier question's text.
    asked = hashlib.sha256(question.encode()).hexdigest()[:16]
    sent_key = f"sent-{department}-{source_type}-{asked}"
    sent = st.session_state.get(sent_key, False)
    justification = st.text_area(
        "Why do you need it?",
        value=question[:MAX_JUSTIFICATION],
        max_chars=MAX_JUSTIFICATION,
        key=f"justification-{department}-{source_type}-{asked}",
        disabled=sent,
    )
    clicked = st.button(
        "Send request", type="primary", key=f"send-{department}-{source_type}", disabled=sent
    )
    if sent:  # sent already: say so, and never send twice (a late click gets no 409)
        st.success(SENT)
        return
    if clicked:
        if problem := justification_problem(justification):
            st.error(problem)
            return
        body = {
            "department": department,
            "source_type": source_type,
            "justification": justification.strip(),
        }
        try:
            api_client.post("/access-requests", json=body)
        except api_client.ApiError as err:
            show_api_error(err)
        else:
            st.session_state[sent_key] = True
            st.success(SENT)


def justification_problem(text: str) -> str | None:
    """Why the API would refuse this justification, or None."""
    if not text.strip():
        return "Say why you need access, so the owner can decide."
    if len(text.strip()) > MAX_JUSTIFICATION:
        return f"Keep it to {MAX_JUSTIFICATION} characters."
    return None
