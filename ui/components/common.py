"""Small helpers every page uses."""

import streamlit as st

from core import config
from core.api_client import ApiError


def show_api_error(err: ApiError) -> None:
    if err.not_built_yet:
        st.info(err.detail, icon=":material/construction:")
        return
    if err.status_code == 403:
        st.warning("You don't have permission to view this.")
    elif err.status_code == 429:  # asked too often: a pause, not a failure (card M5-03)
        st.warning(err.detail, icon=":material/hourglass_top:")
    else:
        st.error(err.detail)
    if err.request_id:
        # What to quote when reporting it: the API's logs carry the same ID (card M5-03).
        st.caption(f"Reference: {err.request_id}")


def dev_label(card: str) -> None:
    """Mark which board card owns a page or region. Shown only in AUTH_MODE=dev."""
    if config.AUTH_MODE == "dev":
        st.caption(f":material/view_kanban: Card {card}")
