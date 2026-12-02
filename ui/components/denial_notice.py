"""The notice for a pool the asker can't read past its public items. Card M3-08 (notice) and
M4-05 (Request access button).

Public items of every department reach everyone, so the answer above may cite some from this
very pool: the notice says only those were searched, and the sources panel labels each one
public. "You don't have access to Finance docs" over a cited Finance doc read as a leak.
"""

import streamlit as st

from components.request_access import open_request_dialog


def render_denial_notice(denied: list[dict], question: str, key_prefix: str) -> None:
    for i, pool in enumerate(denied):
        label = f"{pool['department'].title()} {pool['source_type']}"
        with st.container(border=True):
            st.markdown(
                f":material/lock: Only the **public** items in **{label}** were searched. "
                "You don't have access to the rest."
            )
            # ---- REGION: Request access button (card M4-05) ----
            if st.button("Request access", key=f"{key_prefix}-request-{i}"):
                open_request_dialog(pool["department"], pool["source_type"], question)
