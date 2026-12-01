"""Audit log for app admins and department owners. Card M4-03 owns this file.

The API decides what each reader sees (api/app/modules/audit/reader.py): app admins see every
event whole; a department owner sees only the events that touched their department, trimmed to
its part. The page shows document titles, never chunk text (the API never sends any).

Regions: filters (user ID, department for admins, event type, a date range) and the events
table, newest first. Dates are whole days in UTC: From 1 December to 3 December covers
1 December 00:00 up to 4 December 00:00. At most LIMIT events are shown; narrow the filters to
reach older ones.
"""

from datetime import UTC, date, datetime, time, timedelta

import streamlit as st

from components.common import dev_label, show_api_error
from core import api_client
from core.auth import current_user

EVENT_WORDS = {
    "chat": "Question asked",
    "grant_created": "Grant created",
    "grant_revoked": "Grant revoked",
    "access_request_created": "Access requested",
    "access_request_approved": "Request approved",
    "access_request_denied": "Request denied",
    "access_request_expired": "Request expired",
}
EVENT_TYPES = list(EVENT_WORDS)
LIMIT = 200


def render() -> None:
    st.title("Audit log")
    dev_label("M4-03")
    me = current_user()

    # ---- REGION: filters ----
    params = _filters(me)
    if params is None:
        return

    # ---- REGION: events table ----
    try:
        events = api_client.get("/audit", params=params)
    except api_client.ApiError as err:
        show_api_error(err)
        return
    if not events:
        st.caption("No events match these filters.")
        return
    if len(events) >= LIMIT:
        st.caption(f"Showing the newest {LIMIT} events. Narrow the filters to see older ones.")
    st.dataframe([event_row(e) for e in events], hide_index=True)


def _filters(me: dict) -> dict | None:
    """The query parameters, or None (after saying why) when the filters can't be sent."""
    params: dict = {"limit": LIMIT}
    user_col, type_col = st.columns(2)
    if user_id := user_col.text_input("User ID", key="audit_user").strip():
        params["user_id"] = user_id
    event_type = type_col.selectbox(
        "Event type", EVENT_TYPES, index=None, format_func=EVENT_WORDS.get, key="audit_type"
    )
    if event_type:
        params["event_type"] = event_type
    if me["is_admin"]:
        department = st.text_input("Department ID", key="audit_department").strip().lower()
        if department:
            params["department"] = department
    else:
        name = me["department"].title()
        st.caption(f"Events that touched {name}, showing only {name}'s part of each.")

    from_col, to_col = st.columns(2)
    start: date | None = from_col.date_input("From (UTC)", value=None, key="audit_from")
    end: date | None = to_col.date_input("To (UTC)", value=None, key="audit_to")
    if start and end and start > end:
        st.error("The start date is after the end date.")
        return None
    if start:
        params["since"] = datetime.combine(start, time.min, tzinfo=UTC).isoformat()
    if end:
        params["until"] = datetime.combine(
            end + timedelta(days=1), time.min, tzinfo=UTC
        ).isoformat()
    return params


def event_row(event: dict) -> dict:
    """One table row. Documents by title; ids only for grants and the details."""
    titles = event.get("document_titles") or {}
    who = f"{event['user_department'].title()} {event['user_role']}"
    if event.get("user_is_admin"):
        who += ", app admin"
    return {
        "When (UTC)": _when(event["at"]),
        "Event": EVENT_WORDS.get(event["type"], event["type"]),
        "User": f"{event['user_id']} ({who})",
        "Question": event.get("question") or "",
        "Searched": _pools(event.get("pools_searched", [])),
        "Used": _pools(event.get("pools_used", [])),
        "Denied": _pools(event.get("pools_denied", [])),
        "Cited": _documents(event.get("chunks_cited", []), titles),
        "Retrieved": _documents(event.get("chunks_retrieved", []), titles),
        "Grants": ", ".join(event.get("grant_ids", [])),
        "Details": ", ".join(f"{k}: {v}" for k, v in (event.get("detail") or {}).items()),
    }


def _pools(pools: list[dict]) -> str:
    words = [f"{p['department'].title()} {p['source_type']} ({p['sensitivity']})" for p in pools]
    return "; ".join(dict.fromkeys(words))


def _documents(chunks: list[dict], titles: dict) -> str:
    """Each document once, in order. A title the API didn't send shows as "untitled"."""
    ids = dict.fromkeys(c["document_id"] for c in chunks)
    return "; ".join(titles.get(i, "(untitled document)") for i in ids)


def _when(value: str) -> str:
    parsed = datetime.fromisoformat(value)
    parsed = parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return f"{parsed:%Y-%m-%d %H:%M:%S}"
