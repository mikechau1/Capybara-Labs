"""Audit log for app admins and department owners. Card M4-03 owns this file.

The API decides what each reader sees (api/app/modules/audit/reader.py): app admins see every
event whole; a department owner sees only the events that touched their department, trimmed to
its part. The page shows document titles, never chunk text (the API never sends any).

Regions: filters (user ID, department for admins, event type, a date range) and the events
table, newest first. Dates are whole days in UTC: From 1 December to 3 December covers
1 December 00:00 up to 4 December 00:00. LIMIT events are shown at a time; "Older events" shows
the next ones, so every event in the range can be reached, however busy the day.
"""

import json
from datetime import UTC, date, datetime, time, timedelta

import streamlit as st

from components.common import dev_label, people_names, show_api_error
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
    "document_viewed": "Document opened",
}
EVENT_TYPES = list(EVENT_WORDS)
LIMIT = 200
MAX_LIMIT = 500  # the API's (api/app/modules/audit/reader.py)
_PAGE = "audit_page"  # the older page being shown: {"filters", "until", "skip"}
_SHOWN = "audit_shown"  # ids of the events on screen, newest first


def render() -> None:
    st.title("Audit log")
    dev_label("M4-03")
    me = current_user()

    # ---- REGION: filters ----
    names = people_names()  # once per page: the filter and the table
    params = _filters(me, names)
    if params is None:
        return

    # ---- REGION: events table ----
    page = _current_page(params)
    query = {**params, "limit": LIMIT + 1}  # one more than shown: says whether older ones exist
    if page is not None:
        query["until"] = _earlier(params.get("until"), page["until"])
        # Room for the events at the boundary that are shown already and dropped below.
        query["limit"] = min(LIMIT + 1 + len(page["skip"]), MAX_LIMIT)
    try:
        events = api_client.get("/audit", params=query)
    except api_client.ApiError as err:
        show_api_error(err)
        return
    if page is not None:
        events = [e for e in events if e["id"] not in page["skip"]]
    older = len(events) > LIMIT
    events = events[:LIMIT]
    st.session_state[_SHOWN] = [e["id"] for e in events]
    if not events:
        st.caption("No events match these filters.")
    else:
        if older:
            st.caption(
                f"Older events match these filters too: Older events shows the next {LIMIT}."
            )
        st.dataframe([event_row(e, names) for e in events], hide_index=True)

    newest, earlier = st.columns(2)
    if page is not None and newest.button("Newest events", key="audit_newest"):
        st.session_state.pop(_PAGE, None)
        st.rerun()
    if older and earlier.button("Older events", key="audit_older"):
        st.session_state[_PAGE] = _next_page(params, events)
        st.rerun()


def _filters(me: dict, names: dict[str, str]) -> dict | None:
    """The query parameters, or None (after saying why) when the filters can't be sent."""
    params: dict = {"limit": LIMIT}
    user_col, type_col = st.columns(2)
    if names:
        user_id = user_col.selectbox(
            "User",
            sorted(names, key=names.get),
            index=None,
            placeholder="Anyone",
            format_func=names.get,
            key="audit_user_pick",
        )
    else:  # no directory: type the ID, as before
        user_id = user_col.text_input("User ID", key="audit_user").strip()
    if user_id:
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


def event_row(event: dict, names: dict[str, str] | None = None) -> dict:
    """One table row. People by name (`names`: user ID to display name), else by ID;
    documents by title; ids only for grants and the details."""
    titles = event.get("document_titles") or {}
    who = f"{event['user_department'].title()} {event['user_role']}"
    if event.get("user_is_admin"):
        who += ", app admin"
    return {
        "When (UTC)": _when(event["at"]),
        "Event": EVENT_WORDS.get(event["type"], event["type"]),
        "User": f"{(names or {}).get(event['user_id'], event['user_id'])} ({who})",
        "Question": event.get("question") or "",
        "Searched": _searched(event),
        "Used": _pools(event.get("pools_used", [])),
        "Denied": _pools(event.get("pools_denied", [])),
        "Cited": _documents(event.get("chunks_cited", []), titles),
        "Retrieved": _documents(event.get("chunks_retrieved", []), titles),
        "Grants": ", ".join(event.get("grant_ids", [])),
        "Details": ", ".join(f"{k}: {_value(v)}" for k, v in (event.get("detail") or {}).items()),
    }


def _current_page(params: dict) -> dict | None:
    """The older page being shown, if it was for these filters; changing them starts again from
    the newest events."""
    page = st.session_state.get(_PAGE)
    if page is not None and page["filters"] == _signature(params):
        return page
    st.session_state.pop(_PAGE, None)
    return None


def _next_page(params: dict, events: list[dict]) -> dict:
    """The page before the oldest event shown. It starts at that event's moment again, because
    events can share a time and `at` alone isn't safe to page on (reader.py: allow for overlap),
    and skips the ones already shown there."""
    moment = _parse(events[-1]["at"])
    return {
        "filters": _signature(params),
        "until": (moment + timedelta(microseconds=1)).isoformat(),
        "skip": [e["id"] for e in events if _parse(e["at"]) == moment],
    }


def _signature(params: dict) -> str:
    return json.dumps(params, sort_keys=True)


def _earlier(first: str | None, second: str) -> str:
    if first is None:
        return second
    return first if _parse(first) <= _parse(second) else second


def _parse(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _value(value: object) -> str:
    """A detail's value as text: strings as they are, anything else (numbers, flags, nested
    objects such as M4-08's metric) as JSON rather than Python's repr."""
    return value if isinstance(value, str) else json.dumps(value)


def _searched(event: dict) -> str:
    """The pools searched. A question that named no department searched widely but records only
    where the chunks sent to the model came from (card M3-05), so say how wide, or an empty cell
    would read as "nothing was searched"."""
    named = _pools(event.get("pools_searched", []))
    broadly = (event.get("detail") or {}).get("pools_searched_broadly")
    if not isinstance(broadly, int) or broadly <= 0:
        return named
    wide = f"a broad search over {broadly} {'pool' if broadly == 1 else 'pools'}"
    return f"{named}; {wide}" if named else wide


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
