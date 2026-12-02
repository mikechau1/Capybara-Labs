"""My access requests: status of requests the user has sent. Card M4-05 owns this file.

The API (card M4-04) lists them newest first, and marks a request nobody answered in 14 days
expired whenever they are listed. An approved request became a grant for this user: it counts
from their next question.
"""

from datetime import datetime

import streamlit as st

from components.common import dev_label, show_api_error
from core import api_client

STATUS_WORDS = {
    "pending": "Waiting for the owner",
    "approved": "Approved: ask again",
    "denied": "Denied",
    "expired": "Expired: no answer in 14 days",
    "cancelled": "Cancelled",
}


def render() -> None:
    st.title("My access requests")
    dev_label("M4-05")
    try:
        requests = api_client.get("/access-requests/mine")
    except api_client.ApiError as err:
        show_api_error(err)
        return

    if not requests:
        st.caption(
            "You haven't requested access to anything yet. When a question is denied, "
            "use Request access under the answer."
        )
        return
    st.dataframe([request_row(r) for r in requests], hide_index=True)


def request_row(request: dict) -> dict:
    return {
        "Status": STATUS_WORDS.get(request["status"], request["status"]),
        "Access to": f"{request['department'].title()} {request['source_type']}",
        "Asked": _day(request["created_at"]),
        "Decided": _day(request.get("decided_at")),
        "Owner's note": request.get("note") or "",
        "Why you asked": request["justification"],
    }


def _day(value: str | None) -> str:
    if not value:
        return ""
    parsed = datetime.fromisoformat(value)
    return f"{parsed.day} {parsed:%B %Y}"
