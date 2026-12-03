"""Small helpers every page uses."""

import streamlit as st

from core import api_client, config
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


# How widely an item may be read. Public items of any department reach everyone, so a source
# from a department the reader has no access to is always one of these: the label says so.
SENSITIVITY_LABELS = {
    "public": ":material/public: Public: anyone in the company can read it",
    "internal": ":material/lock: Internal",
    "restricted": ":material/lock: Restricted",
}


def item_caption(item: dict) -> str:
    """ "Finance · Docs · <how widely it may be read>" for a source or a document. Items stored
    before their sensitivity was kept have no label."""
    words = [item["department"].title(), item["source_type"].title()]
    if label := SENSITIVITY_LABELS.get(item.get("sensitivity") or ""):
        words.append(label)
    return " · ".join(words)


def people_names() -> dict[str, str]:
    """Each user ID's display name, from GET /directory (the Policies page's people list).
    Empty if it can't be read: pages then show IDs, as before."""
    try:
        directory = api_client.get("/directory")
        return {p["user_id"]: p["display_name"] for p in directory["people"]}
    except (api_client.ApiError, ValueError, KeyError, TypeError):
        return {}


def dev_label(card: str) -> None:
    """Mark which board card owns a page or region. Shown only in AUTH_MODE=dev."""
    if config.AUTH_MODE == "dev":
        st.caption(f":material/view_kanban: Card {card}")
