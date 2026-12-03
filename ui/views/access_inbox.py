"""Access requests inbox for department owners. Card M4-05 owns this file.

The API (card M4-04) lists the pending requests for the owner's department, oldest first, and
decides who may approve or deny; the page shows its refusals in its words (already decided,
your own request, another department's).

Approving creates a grant for that one user. The approve form chooses the highest label they
may read (internal by default) and the last day (30 days from today by default; an approval
always ends) and says in plain words what becomes readable, with the Policies page's sentence
(views/policies.py, card M4-02). It counts from the requester's next question. Denying takes an
optional reason; the requester can't ask for the same thing again for 7 days.
"""

from datetime import UTC, datetime, time, timedelta

import streamlit as st

from components.common import dev_label, show_api_error
from core import api_client
from views.policies import LEVELS, TOO_SOON, describe_grant, earliest_day, latest_day

DEFAULT_DAYS = 30
MAX_NOTE = 1000
UNREADABLE = "The access requests couldn't be read. Try again in a moment."


def render() -> None:
    st.title("Access requests inbox")
    dev_label("M4-05")
    if flash := st.session_state.pop("inbox_flash", None):
        st.success(flash)
    if refused := st.session_state.pop("inbox_refused", None):
        st.error(refused)
    try:
        requests = api_client.get("/access-requests/inbox")
    except api_client.ApiError as err:
        show_api_error(err)
        return
    except ValueError:  # a reply that isn't JSON (a proxy's page), as navigation.pending_count
        st.error(UNREADABLE)
        return
    if not isinstance(requests, list) or not all(isinstance(r, dict) for r in requests):
        st.error(UNREADABLE)
        return

    pending = [r for r in requests if r.get("status") == "pending"]
    if not pending:
        st.caption("Nothing waiting for a decision.")
        return
    st.caption(f"{len(pending)} waiting for a decision")
    names = _names()
    for req in pending:
        _render_request(req, names.get(req["requester_id"], req["requester_id"]))


def _names() -> dict[str, str]:
    """Each user ID's display name, from the people list the Policies page uses
    (GET /directory). Empty if it can't be read: the page then shows IDs, as before."""
    try:
        directory = api_client.get("/directory")
        return {p["user_id"]: p["display_name"] for p in directory["people"]}
    except (api_client.ApiError, ValueError, KeyError, TypeError):
        return {}


def _render_request(req: dict, who: str) -> None:
    rid = req["id"]
    with st.container(border=True):
        st.markdown(
            f"**{who}** ({req['requester_department'].title()}, "
            f"{req['requester_role']}) asks for **{req['department'].title()} "
            f"{req['source_type']}**"
        )
        st.text(req["justification"])  # the requester's own words: never markdown
        st.caption(f"Asked {_day(req['created_at'])}")

        # ---- REGION: approve form ----
        level = st.selectbox(
            "Up to which label",
            list(LEVELS),
            format_func=lambda s: f"{s.title()} or below",
            key=f"approve-level-{rid}",
        )
        # UTC days, since the chosen day ends at 23:59:59 UTC, and only days the API accepts
        # (views/policies.py: at least 5 minutes away, at most 3650 days).
        now = _now()
        # The minimum is fixed when the form first shows. If it moved past the chosen day (that
        # UTC day ending while the inbox is open), Streamlit would quietly swap the chosen day
        # for the default, a month later, and Approve would send that. The real check is at
        # Approve, against the earliest day then (the same fix as views/policies.py).
        first = st.session_state.setdefault(f"approve-until-min-{rid}", earliest_day(now))
        last = latest_day(now)
        last_day = st.date_input(
            "Until (end of that day, UTC)",
            value=min(first + timedelta(days=DEFAULT_DAYS), last),
            min_value=first,
            max_value=last,
            key=f"approve-until-{rid}",
        )
        grant = {
            "grantee_user_id": req["requester_id"],
            "source_type": req["source_type"],
            "max_sensitivity": level,
            "expires_at": datetime.combine(last_day, time(23, 59, 59), tzinfo=UTC).isoformat(),
        }
        st.info(describe_grant(grant, req["department"]), icon=":material/visibility:")
        note = st.text_input(
            "Note to the requester (optional)", max_chars=MAX_NOTE, key=f"approve-note-{rid}"
        )
        if st.button("Approve", type="primary", key=f"approve-{rid}"):
            if last_day < earliest_day(now):
                st.error(TOO_SOON)  # and the Deny form below still shows
            else:
                body = {k: grant[k] for k in ("max_sensitivity", "expires_at")}
                _decide(req, who, "approve", body | {"note": note.strip() or None})

        # ---- REGION: deny form ----
        with st.expander("Deny"):
            reason = st.text_area("Reason (optional)", max_chars=MAX_NOTE, key=f"deny-note-{rid}")
            if st.button("Deny request", key=f"deny-{rid}"):
                _decide(req, who, "deny", {"note": reason.strip() or None})


def _decide(req: dict, who: str, action: str, body: dict) -> None:
    try:
        api_client.post(f"/access-requests/{req['id']}/{action}", json=body)
    except api_client.ApiError as err:
        if err.not_built_yet or err.status_code == 0:
            show_api_error(err)
        elif err.status_code in (404, 409):
            # Decided or gone meanwhile (another owner, an expiry): say so, then show the inbox
            # as it is now, so no live buttons are left for it and the menu count is fresh.
            st.session_state["inbox_refused"] = err.detail
            _forget_count()
            st.rerun()
        else:
            st.error(err.detail)  # the API's own words, e.g. not yours to decide
        return
    _forget_count()
    st.session_state["inbox_flash"] = (
        f"Approved. {who} can read it from their next question."
        if action == "approve"
        else f"Denied. {who} can't ask for this again for 7 days."
    )
    st.rerun()


def _now() -> datetime:
    return datetime.now(UTC)


def _forget_count() -> None:
    from core import navigation  # imported here: navigation imports this page

    navigation.forget_pending_count()


def _day(value: str) -> str:
    parsed = datetime.fromisoformat(value)
    return f"{parsed.day} {parsed:%B %Y}"
