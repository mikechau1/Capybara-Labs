"""Chat page: the main screen. Card M3-08 owns the layout.

Layout and region owners:
    sidebar     conversation list            components/conversation_list.py   M3-06, M3-08
    left        messages and question box    this file + components/answer.py   M3-08
    left        denial notice per answer     components/denial_notice.py        M3-08, M4-05
    right       sources for latest answer    components/sources_panel.py        M3-08
    left        quick questions, save button components/quick_questions.py      M3-06

The latest answer's citations link to the sources panel. Earlier answers list their own
sources under them, so a number never points at another answer's sources. Questions are shown
with `st.text`, as typed: no markdown.

When an answer fails (the API's 503 when the model is unreachable, card M3-05), the error is
shown with the question, to ask again; st.chat_input always clears its box.
"""

import streamlit as st

from components.answer import render_answer
from components.common import dev_label, show_api_error
from components.conversation_list import answered_in, render_conversation_list
from components.denial_notice import render_denial_notice
from components.quick_questions import render_quick_questions, render_save_button
from components.sources_panel import render_source, render_sources_panel
from core import api_client


def render() -> None:
    st.title("Ask a question")
    dev_label("M3-08")
    turns: list[dict] = st.session_state.setdefault("chat_turns", [])

    # ---- REGION: conversation list (sidebar) ----
    conversation_id = render_conversation_list()

    messages_col, sources_col = st.columns([3, 2], gap="large")

    # ---- REGION: messages and question box ----
    with messages_col:
        for i, turn in enumerate(turns):
            latest = i == len(turns) - 1
            reply = turn["response"]
            with st.chat_message("user"):
                st.text(turn["question"])
                render_save_button(turn["question"], key=f"save-question-{i}")
            with st.chat_message("assistant"):
                render_answer(reply, link=latest)
                if not latest and reply["sources"]:
                    with st.expander(f"Sources ({len(reply['sources'])})"):
                        for source in sorted(reply["sources"], key=lambda s: s["number"]):
                            render_source(source, key=f"turn{i}")
                render_denial_notice(reply["denied"], turn["question"], f"turn{i}")

        quick = render_quick_questions()
        question = st.chat_input("Ask about any department") or quick
        if question:
            body = {"question": question, "conversation_id": conversation_id}
            try:
                response = api_client.post("/chat", json=body)
            except api_client.ApiError as err:
                show_api_error(err)
                st.text(f"Not answered: {question}")
            else:
                # A new conversation id clears the old answers (access changed, card M3-06).
                turns = answered_in(conversation_id, response)
                turns.append({"question": question, "response": response})
                st.rerun()

    # ---- REGION: sources panel ----
    with sources_col:
        latest = turns[-1]["response"]["sources"] if turns else []
        render_sources_panel(latest)
