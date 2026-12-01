"""Card M4-02: the Policies page, against a fake grants API (the real one is M4-01's).

The fake keeps the grants and records every call, so the tests see what the page sends.
"""

from datetime import UTC, date, datetime, timedelta

import pytest
from streamlit.testing.v1 import AppTest

from core import api_client
from core.api_client import ApiError
from views.policies import describe_grant, grant_status

FIN_OWNER = {
    "user_id": "u-fin-owner",
    "username": "fin.owner",
    "display_name": "Farah (Finance owner)",
    "department": "finance",
    "role": "owner",
    "is_admin": False,
}
ADMIN = {**FIN_OWNER, "user_id": "u-admin", "department": "engineering", "role": "member",
         "is_admin": True}  # fmt: skip
SOON = (datetime.now(UTC) + timedelta(days=10)).isoformat()
PAST = (datetime.now(UTC) - timedelta(days=1)).isoformat()
CREATED = "2026-11-20T09:00:00+00:00"


def grant(id: str, **fields) -> dict:
    return {
        "id": id,
        "owning_department": "finance",
        "grantee_department": None,
        "grantee_min_role": "manager",
        "grantee_user_id": None,
        "source_type": "tickets",
        "max_sensitivity": "internal",
        "expires_at": SOON,
        "created_by": "u-fin-owner",
        "created_at": CREATED,
        "revoked_at": None,
    } | fields


class FakeApi:
    def __init__(self, grants=None, error=None):
        self.grants = list(grants or [])
        self.calls: list[tuple[str, str, dict | None]] = []
        self.error = error

    def __call__(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs.get("json")))
        if self.error and method == "POST":
            raise self.error
        if path == "/grants" and method == "GET":
            return self.grants
        if path == "/grants" and method == "POST":
            return grant("new", **kwargs["json"])
        if path.endswith("/revoke"):
            return grant(path.split("/")[2], revoked_at=CREATED)
        raise ApiError(501, "Not implemented yet.")

    def posts(self):
        return [(path, body) for method, path, body in self.calls if method == "POST"]


def _page(me: dict) -> None:
    import streamlit as st

    from views import policies

    st.session_state["me"] = me
    policies.render()


def run(monkeypatch, api: FakeApi, me: dict = FIN_OWNER) -> AppTest:
    monkeypatch.setattr(api_client, "_request", api)
    at = AppTest.from_function(_page, kwargs={"me": me}).run()
    assert not at.exception, at.exception
    return at


def texts(at: AppTest) -> str:
    parts = [m.value for m in at.markdown] + [i.value for i in at.info]
    parts += [c.value for c in at.caption] + [w.value for w in at.warning]
    parts += [s.value for s in at.success] + [e.value for e in at.error]
    return " ".join(parts)


# The sentence that says who can read what


@pytest.mark.parametrize(
    ("fields", "sentence"),
    [
        (
            {"expires_at": "2026-12-16T23:59:59+00:00"},
            "Managers and above in any department can read Finance tickets labelled internal"
            " or below, until 16 December 2026.",
        ),
        (
            {"grantee_department": "engineering", "grantee_min_role": "member",
             "source_type": None, "expires_at": None},
            "Members and above in Engineering can read every Finance source labelled internal"
            " or below, with no end date.",
        ),
        (
            {"grantee_user_id": "u-42", "grantee_min_role": None, "source_type": "discord",
             "max_sensitivity": "restricted", "expires_at": "2027-01-05T23:59:59+00:00"},
            "The user u-42 can read Finance Discord messages labelled restricted or below,"
            " until 5 January 2027.",
        ),
    ],
)  # fmt: skip
def test_a_grant_is_described_in_plain_words(fields, sentence):
    assert describe_grant(grant("g", **fields), "finance") == sentence


def test_a_grant_is_active_expired_or_revoked():
    assert grant_status(grant("g")) == "active"
    assert grant_status(grant("g", expires_at=None)) == "active"
    assert grant_status(grant("g", expires_at=PAST)) == "expired"
    assert grant_status(grant("g", revoked_at=CREATED)) == "revoked"


# The table


def test_the_table_lists_every_grant_with_its_status(monkeypatch):
    api = FakeApi([grant("a"), grant("b", expires_at=PAST), grant("c", revoked_at=CREATED)])
    at = run(monkeypatch, api)
    [table] = at.dataframe
    rows = table.value.to_dict("records")
    assert [r["Status"] for r in rows] == ["active", "expired", "revoked"]
    assert rows[0]["Who can read what"].startswith("Managers and above in any department")


def test_no_grants_says_so(monkeypatch):
    at = run(monkeypatch, FakeApi([]))
    assert "No grants yet" in texts(at)


def test_a_refused_list_shows_the_reason_and_nothing_else(monkeypatch):
    class Refused(FakeApi):
        def __call__(self, method, path, **kwargs):
            raise ApiError(403, "Only department owners and app admins can see grants.")

    at = run(monkeypatch, Refused())
    assert "permission" in texts(at)
    assert not at.button


# Creating


def test_the_form_states_what_becomes_readable_before_sending(monkeypatch):
    api = FakeApi([])
    at = run(monkeypatch, api)
    at.selectbox(key="grant_role").set_value("manager")
    at.selectbox(key="grant_source").set_value("tickets")
    at.date_input(key="grant_until").set_value(date(2026, 12, 16))
    at.run()
    assert at.info[0].value == (
        "Managers and above in any department can read Finance tickets labelled internal"
        " or below, until 16 December 2026."
    )
    assert api.posts() == []  # nothing sent yet


def test_creating_a_department_grant_sends_what_the_form_says(monkeypatch):
    api = FakeApi([])
    at = run(monkeypatch, api)
    at.text_input(key="grant_department").set_value("Engineering ")
    at.selectbox(key="grant_role").set_value("member")
    at.selectbox(key="grant_source").set_value("docs")
    at.date_input(key="grant_until").set_value(date(2026, 12, 16))
    at.button(key="grant_create").click().run()

    [(path, body)] = api.posts()
    assert path == "/grants"
    assert body == {
        "grantee_department": "engineering",
        "grantee_min_role": "member",
        "source_type": "docs",
        "max_sensitivity": "internal",
        "expires_at": "2026-12-16T23:59:59+00:00",
    }
    assert "Grant created" in texts(at)


def test_creating_a_grant_for_one_person(monkeypatch):
    api = FakeApi([])
    at = run(monkeypatch, api)
    at.radio(key="grant_kind").set_value("One person").run()
    at.text_input(key="grant_user").set_value("u-42")
    at.selectbox(key="grant_level").set_value("restricted").run()
    at.button(key="grant_create").click().run()

    [(_, body)] = api.posts()
    assert body["grantee_user_id"] == "u-42"
    assert "grantee_department" not in body and "grantee_min_role" not in body
    assert body["max_sensitivity"] == "restricted" and body["expires_at"]


def test_a_restricted_grant_always_ends(monkeypatch):
    at = run(monkeypatch, FakeApi([]))
    at.selectbox(key="grant_level").set_value("restricted").run()
    assert not [c for c in at.checkbox if c.key == "grant_forever"]
    assert "must end" in texts(at)


def test_an_internal_grant_may_have_no_end_date(monkeypatch):
    api = FakeApi([])
    at = run(monkeypatch, api)
    at.checkbox(key="grant_forever").check().run()
    assert "with no end date" in at.info[0].value
    at.button(key="grant_create").click().run()
    [(_, body)] = api.posts()
    assert "expires_at" not in body


def test_a_person_grant_needs_a_user_id(monkeypatch):
    api = FakeApi([])
    at = run(monkeypatch, api)
    at.radio(key="grant_kind").set_value("One person").run()
    at.button(key="grant_create").click().run()
    assert api.posts() == []
    assert "Enter the user ID" in texts(at)


def test_the_apis_reason_is_shown_when_it_refuses(monkeypatch):
    api = FakeApi([], error=ApiError(422, "There is no department 'legal'."))
    at = run(monkeypatch, api)
    at.text_input(key="grant_department").set_value("legal")
    at.button(key="grant_create").click().run()
    assert "There is no department 'legal'." in texts(at)


def test_an_admin_gets_no_create_form(monkeypatch):
    at = run(monkeypatch, FakeApi([grant("a")]), me=ADMIN)
    assert not [b for b in at.button if b.key == "grant_create"]
    assert "can revoke grants but not create them" in texts(at)


# Revoking


def test_revoking_asks_first_then_sends(monkeypatch):
    api = FakeApi([grant("a"), grant("b", expires_at=PAST)])
    at = run(monkeypatch, api)
    # Only the active grant can be revoked.
    assert [b.key for b in at.button if b.key.startswith("revoke_")] == ["revoke_a"]

    at.button(key="revoke_a").click().run()
    assert api.posts() == []  # not yet: a confirmation first
    assert "Revoke this grant?" in texts(at)

    at.button(key="revoke_yes_a").click().run()
    assert api.posts() == [("/grants/a/revoke", None)]
    assert "Grant revoked" in texts(at)


def test_cancelling_a_revoke_sends_nothing(monkeypatch):
    api = FakeApi([grant("a")])
    at = run(monkeypatch, api)
    at.button(key="revoke_a").click().run()
    at.button(key="revoke_no_a").click().run()
    assert api.posts() == []
    assert "Revoke this grant?" not in texts(at)


def test_an_admin_can_revoke(monkeypatch):
    api = FakeApi([grant("a")])
    at = run(monkeypatch, api, me=ADMIN)
    at.button(key="revoke_a").click().run()
    at.button(key="revoke_yes_a").click().run()
    assert api.posts() == [("/grants/a/revoke", None)]
