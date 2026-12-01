"""Policies: a department owner's grants. Card M4-02 owns this file.

Regions: the grants table (active, expired and revoked), the create form, and revoke with a
confirmation. Everything goes through the grants API (card M4-01), which decides who may do
what: department owners list, create and revoke their own department's grants; app admins list
and revoke any grant but create none. The page only mirrors that (no create form for admins);
navigation hides it from everyone else (core/navigation.py).

The create form says in plain words what will become readable before anything is sent, e.g.
"Managers and above in any department can read Finance tickets labelled internal or below,
until 16 December 2026." `describe_grant` writes that sentence, for the form and the table alike.

Department names are shown title-cased from their ids ("finance" -> "Finance"): the API has no
department list yet, so the form takes a department id (or "any") as text, and the API refuses
an unknown one with a clear message.
"""

from datetime import UTC, date, datetime, time, timedelta

import streamlit as st

from components.common import dev_label, show_api_error
from core import api_client
from core.auth import current_user

ROLE_WORDS = {"member": "Members", "manager": "Managers", "owner": "Owners"}
LEVELS = {"internal": "internal", "restricted": "restricted"}
SOURCE_WORDS = {"docs": "docs", "tickets": "tickets", "discord": "Discord messages"}
DEFAULT_DAYS = 30


def describe_grant(grant: dict, owning_department: str) -> str:
    """One sentence saying who can read what, as the table and the create form show it."""
    owner = owning_department.title()
    if grant.get("grantee_user_id"):
        who = f"The user {grant['grantee_user_id']}"
    else:
        department = grant.get("grantee_department")
        place = "any department" if department in (None, "any") else department.title()
        role = grant.get("grantee_min_role") or "member"
        who = f"{ROLE_WORDS[role]} and above in {place}"
    source_type = grant.get("source_type")
    what = (
        f"every {owner} source"
        if source_type in (None, "any")
        else f"{owner} {SOURCE_WORDS.get(source_type, source_type)}"
    )
    level = grant.get("max_sensitivity", "internal")
    expires = grant.get("expires_at")
    until = f", until {_day(expires)}" if expires else ", with no end date"
    return f"{who} can read {what} labelled {level} or below{until}."


def grant_status(grant: dict, now: datetime | None = None) -> str:
    if grant.get("revoked_at"):
        return "revoked"
    expires = _parse(grant.get("expires_at"))
    if expires is not None and expires <= (now or datetime.now(UTC)):
        return "expired"
    return "active"


def render() -> None:
    st.title("Policies")
    dev_label("M4-02")
    me = current_user()
    is_owner = me["role"] == "owner"
    # A message from the action just taken; set before st.rerun(), shown once.
    if flash := st.session_state.pop("policies_flash", None):
        st.success(flash)

    # ---- REGION: grants table (active, expired, revoked) ----
    try:
        grants = api_client.get("/grants")
    except api_client.ApiError as err:
        show_api_error(err)
        return
    if not grants:
        st.caption("No grants yet. Your department's non-public data is readable only inside it.")
    else:
        st.dataframe(
            [
                {
                    "Status": grant_status(g),
                    "Who can read what": describe_grant(g, g["owning_department"]),
                    "Created": _day(g["created_at"]),
                    "Created by": g["created_by"],
                }
                for g in grants
            ],
            hide_index=True,
        )

    # ---- REGION: create grant form ----
    if is_owner:
        _create_form(me["department"])
    else:
        st.caption("App admins can revoke grants but not create them: a department's owners do.")

    # ---- REGION: revoke ----
    active = [g for g in grants if grant_status(g) == "active"]
    if active:
        st.subheader("Revoke a grant")
        st.caption("Revoking takes effect on the next question anyone asks.")
        for grant in active:
            _revoke_row(grant)


def _create_form(department: str) -> None:
    with st.expander("Create a grant", icon=":material/add:", expanded=False):
        kind = st.radio(
            "Who", ["Everyone in a department", "One person"], horizontal=True, key="grant_kind"
        )
        body: dict = {}
        if kind == "One person":
            body["grantee_user_id"] = st.text_input("User ID", key="grant_user").strip()
        else:
            body["grantee_department"] = (
                st.text_input("Department ID, or any", value="any", key="grant_department")
                .strip()
                .lower()
            )
            body["grantee_min_role"] = st.selectbox(
                "From which role up",
                list(ROLE_WORDS),
                format_func=lambda r: f"{ROLE_WORDS[r]} and above",
                key="grant_role",
            )
        body["source_type"] = st.selectbox(
            "Which data",
            ["any", *SOURCE_WORDS],
            format_func=lambda t: "Every source type" if t == "any" else SOURCE_WORDS[t].title(),
            key="grant_source",
        )
        body["max_sensitivity"] = st.selectbox(
            "Up to which label",
            list(LEVELS),
            format_func=lambda s: f"{s.title()} or below",
            key="grant_level",
        )
        restricted = body["max_sensitivity"] == "restricted"
        forever = not restricted and st.checkbox("No end date", key="grant_forever")
        if restricted:
            st.caption("A restricted grant must end.")
        if not forever:
            day = st.date_input(
                "Until (end of that day, UTC)",
                value=date.today() + timedelta(days=DEFAULT_DAYS),
                min_value=date.today(),
                key="grant_until",
            )
            body["expires_at"] = datetime.combine(day, time(23, 59, 59), tzinfo=UTC).isoformat()
        st.info(describe_grant(body, department), icon=":material/visibility:")
        if st.button("Create grant", type="primary", key="grant_create"):
            if kind == "One person" and not body["grantee_user_id"]:
                st.error("Enter the user ID of the person to grant access to.")
                return
            try:
                api_client.post("/grants", json=body)
            except api_client.ApiError as err:
                show_api_error(err)
            else:
                st.session_state["policies_flash"] = (
                    "Grant created. It applies from the next question."
                )
                st.rerun()


def _revoke_row(grant: dict) -> None:
    grant_id = grant["id"]
    pending = st.session_state.get("revoke_pending") == grant_id
    text, action = st.columns([4, 1])
    text.write(describe_grant(grant, grant["owning_department"]))
    if not pending:
        if action.button("Revoke", key=f"revoke_{grant_id}"):
            st.session_state["revoke_pending"] = grant_id
            st.rerun()
        return
    st.warning("Revoke this grant? People relying on it lose access on their next question.")
    yes, no = st.columns(2)
    if yes.button("Yes, revoke", type="primary", key=f"revoke_yes_{grant_id}"):
        st.session_state.pop("revoke_pending", None)
        try:
            api_client.post(f"/grants/{grant_id}/revoke")
        except api_client.ApiError as err:
            show_api_error(err)
        else:
            st.session_state["policies_flash"] = (
                "Grant revoked. It stops applying from the next question."
            )
            st.rerun()
    if no.button("Cancel", key=f"revoke_no_{grant_id}"):
        st.session_state.pop("revoke_pending", None)
        st.rerun()


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _day(value: str | None) -> str:
    parsed = _parse(value)
    return f"{parsed.day} {parsed:%B %Y}" if parsed else ""
