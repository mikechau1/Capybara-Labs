"""Policies: a department owner's grants. Card M4-02 owns this file.

Regions: the grants table (active, expired and revoked), the create form, and revoke with a
confirmation. Everything goes through the grants API (card M4-01), which decides who may do
what: department owners list, create and revoke their own department's grants; app admins list
and revoke any grant but create none. The page only mirrors that (no create form for admins);
navigation hides it from everyone else (core/navigation.py).

The create form says in plain words what will become readable before anything is sent, e.g.
"Managers and above in any department can read Finance tickets labelled internal or below,
until 16 December 2026." `describe_grant` writes that sentence, for the form and the table alike.

The person and the department are picked from lists (GET /directory: the company's people by
name, and its departments), so nobody types an ID. If the directory can't be loaded, the form
falls back to typing a user ID or a department ID (or "any"), and the API refuses an unknown
one with a clear message. Department names elsewhere are shown title-cased from their ids
("finance" -> "Finance").
"""

import re
from datetime import UTC, date, datetime, time, timedelta

import streamlit as st

from components.common import dev_label, people_names, show_api_error
from core import api_client
from core.auth import current_user

ROLE_WORDS = {"member": "Members", "manager": "Managers", "owner": "Owners"}
LEVELS = {"internal": "internal", "restricted": "restricted"}
SOURCE_WORDS = {"docs": "docs", "tickets": "tickets", "discord": "Discord messages"}
DEFAULT_DAYS = 30
CHOOSE_PERSON = "Choose the person to grant access to."
# What the grants API accepts (api/app/modules/policies/schemas.py), checked here first so a
# mistake is explained before anything is sent.
DEPARTMENT_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
MAX_DEPARTMENT_ID = 50
MAX_USER_ID = 255
EXPIRY_MARGIN = timedelta(minutes=5)  # an end closer than this is refused
MAX_LIFETIME = timedelta(days=3650)  # and so is one further away than this
END_OF_DAY = time(23, 59, 59)  # a chosen day ends at 23:59:59 UTC
# The form's labels for the API's field names, to say which field a 422 is about.
FIELD_LABELS = {
    "grantee_department": "Department",
    "grantee_user_id": "User ID",
    "grantee_min_role": "From which role up",
    "source_type": "Which data",
    "max_sensitivity": "Up to which label",
    "expires_at": "Until",
}


def describe_grant(grant: dict, owning_department: str, names: dict | None = None) -> str:
    """One sentence saying who can read what, as the table and the create form show it. A
    person is named from `names` (user ID to display name), else shown by ID."""
    owner = owning_department.title()
    if user_id := grant.get("grantee_user_id"):
        who = (names or {}).get(user_id) or f"The user {user_id}"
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


TOO_SOON = "That day ends in under 5 minutes (UTC), so a grant can't end then: pick a later day."


def earliest_day(now: datetime) -> date:
    """The first day whose end (23:59:59 UTC) the API accepts: at least EXPIRY_MARGIN away.
    The UTC date, not the server's local one, since that is when the day ends."""
    today = now.astimezone(UTC).date()
    return today if _end_of(today) >= now + EXPIRY_MARGIN else today + timedelta(days=1)


def latest_day(now: datetime) -> date:
    """The last day whose end is within MAX_LIFETIME of `now`."""
    last = (now + MAX_LIFETIME).astimezone(UTC).date()
    return last if _end_of(last) <= now + MAX_LIFETIME else last - timedelta(days=1)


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
        names = people_names()
        st.dataframe(
            [
                {
                    "Status": grant_status(g),
                    "Who can read what": describe_grant(g, g["owning_department"], names),
                    "Created": _day(g["created_at"]),
                    "Created by": names.get(g["created_by"], g["created_by"]),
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
        names = people_names()
        for grant in active:
            _revoke_row(grant, names)


def _directory() -> dict | None:
    """The people and departments a grant can name, or None to fall back to typing IDs."""
    try:
        return api_client.get("/directory")
    except api_client.ApiError:
        return None


def _create_form(department: str) -> None:
    with st.expander("Create a grant", icon=":material/add:", expanded=False):
        kind = st.radio(
            "Who", ["Everyone in a department", "One person"], horizontal=True, key="grant_kind"
        )
        directory = _directory()
        body: dict = {}
        if kind == "One person" and directory:
            people = {p["user_id"]: p for p in directory["people"]}
            chosen = st.selectbox(
                "Person",
                list(people),
                index=None,
                placeholder="Choose a person",
                format_func=lambda u: (
                    f"{people[u]['display_name']} ({people[u]['department'].title()} "
                    f"{people[u]['role']})"
                ),
                key="grant_user_pick",
            )
            body["grantee_user_id"] = chosen or ""
            problem = None if chosen else CHOOSE_PERSON
        elif kind == "One person":
            body["grantee_user_id"] = st.text_input("User ID", key="grant_user").strip()
            problem = _user_id_problem(body["grantee_user_id"])
        else:
            if directory:
                names = {d["id"]: d["name"] for d in directory["departments"]}
                body["grantee_department"] = st.selectbox(
                    "Department",
                    ["any", *names],
                    format_func=lambda d: "Any department" if d == "any" else names[d],
                    key="grant_department_pick",
                )
            else:
                body["grantee_department"] = (
                    st.text_input("Department ID, or any", value="any", key="grant_department")
                    .strip()
                    .lower()
                )
            problem = _department_problem(body["grantee_department"])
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
            now = _now()
            # The picker's minimum is fixed when the form first opens. If it moved past the
            # chosen day (that UTC day ending while the form is open), Streamlit would quietly
            # swap the chosen day for the default, a month later, and send that. The real check
            # is below, against the earliest day now.
            first = st.session_state.setdefault("grant_until_min", earliest_day(now))
            last = latest_day(now)
            day = st.date_input(
                "Until (end of that day, UTC)",
                value=min(first + timedelta(days=DEFAULT_DAYS), last),
                min_value=first,
                max_value=last,
                key="grant_until",
            )
            body["expires_at"] = _end_of(day).isoformat()
            if day < earliest_day(now):
                problem = problem or TOO_SOON
        # Until the form describes a grant the API would accept, say what's missing instead of
        # a sentence about some other grant (an empty user ID would read as everyone's).
        person = {p["user_id"]: p["display_name"] for p in (directory or {}).get("people", [])}
        st.info(problem or describe_grant(body, department, person), icon=":material/visibility:")
        if st.button("Create grant", type="primary", key="grant_create"):
            if problem:
                st.error(problem)
                return
            try:
                api_client.post("/grants", json=body)
            except api_client.ApiError as err:
                _show_refusal(err)
            else:
                st.session_state["policies_flash"] = (
                    "Grant created. It applies from the next question."
                )
                st.rerun()


def _revoke_row(grant: dict, names: dict[str, str]) -> None:
    grant_id = grant["id"]
    pending = st.session_state.get("revoke_pending") == grant_id
    text, action = st.columns([4, 1])
    text.write(describe_grant(grant, grant["owning_department"], names))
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
            _show_refusal(err)
        else:
            st.session_state["policies_flash"] = (
                "Grant revoked. It stops applying from the next question."
            )
            st.rerun()
    if no.button("Cancel", key=f"revoke_no_{grant_id}"):
        st.session_state.pop("revoke_pending", None)
        st.rerun()


def _user_id_problem(user_id: str) -> str | None:
    if not user_id:
        return "Enter the user ID of the person to grant access to."
    if len(user_id) > MAX_USER_ID:
        return f"A user ID has at most {MAX_USER_ID} characters."
    return None


def _department_problem(department: str) -> str | None:
    if department == "any":
        return None
    if DEPARTMENT_ID.fullmatch(department) and len(department) <= MAX_DEPARTMENT_ID:
        return None
    return "Enter a department ID such as finance (lowercase letters, digits and -), or any."


def _show_refusal(err: api_client.ApiError) -> None:
    """Why the API refused a create or a revoke, in its own words. A 422 also says which field
    and why; a 403 gives the API's reason (e.g. "You can only revoke grants your own department
    owns."), not the generic "permission to view" wording."""
    if err.not_built_yet or err.status_code in (0, 401):
        show_api_error(err)  # unreachable, not built yet, logged out: the usual message
        return
    st.error(err.detail)
    for reason in err.errors:
        field = str(reason["loc"][-1]) if reason["loc"] else ""
        label = FIELD_LABELS.get(field, field)
        message = reason["msg"].removeprefix("Value error, ")
        st.text(f"{label}: {message}" if label else message)  # plain text: never markdown


def _now() -> datetime:
    return datetime.now(UTC)


def _end_of(day: date) -> datetime:
    return datetime.combine(day, END_OF_DAY, tzinfo=UTC)


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _day(value: str | None) -> str:
    parsed = _parse(value)
    return f"{parsed.day} {parsed:%B %Y}" if parsed else ""
