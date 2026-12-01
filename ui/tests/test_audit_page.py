"""Card M4-03: the Audit log page, against a fake audit API (the real one is in this card too:
api/app/modules/audit/reader.py decides what each reader sees; the page only shows it)."""

from datetime import date

import pytest
from streamlit.testing.v1 import AppTest

from core import api_client
from core.api_client import ApiError
from views.audit import LIMIT, event_row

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
DOC = "6f1c0d52-1111-4222-8333-944455556666"
OTHER_DOC = "7a2b0c41-aaaa-4bbb-8ccc-dddddddddddd"
GRANT = "0b7e5d1e-2222-4333-8444-955566667777"

FIN_TICKETS = {"department": "finance", "source_type": "tickets", "sensitivity": "internal"}
FIN_RESTRICTED = {"department": "finance", "source_type": "docs", "sensitivity": "restricted"}


def chunk(document_id: str, department: str = "finance") -> dict:
    return {
        "chunk_id": "c-" + document_id[:8],
        "document_id": document_id,
        "department": department,
        "source_type": "tickets",
        "sensitivity": "internal",
    }


CHAT = {
    "id": "e1",
    "type": "chat",
    "at": "2026-12-01T16:30:05.123456+00:00",
    "request_id": "r1",
    "user_id": "u-eng-member",
    "user_department": "engineering",
    "user_role": "member",
    "user_is_admin": False,
    "question": "What's blocking the Q4 vendor payments?",
    "pools_searched": [FIN_TICKETS],
    "pools_denied": [FIN_RESTRICTED],
    "pools_used": [FIN_TICKETS],
    "chunks_retrieved": [chunk(DOC), chunk(DOC), chunk(OTHER_DOC)],
    "chunks_cited": [chunk(DOC)],
    "grant_ids": [GRANT],
    "departments": ["finance"],
    "detail": {},
    "document_titles": {DOC: "Q4 vendor payments hold", OTHER_DOC: "Bank change checklist"},
}
GRANT_REVOKED = {
    **CHAT,
    "id": "e2",
    "type": "grant_revoked",
    "at": "2026-12-01T09:00:00+00:00",
    "user_id": "u-admin",
    "user_is_admin": True,
    "question": None,
    "pools_searched": [],
    "pools_denied": [],
    "pools_used": [],
    "chunks_retrieved": [],
    "chunks_cited": [],
    "grant_ids": [],
    "detail": {"grant_id": GRANT},
    "document_titles": {},
}


class FakeApi:
    def __init__(self, events=None, error=None):
        self.events = [CHAT, GRANT_REVOKED] if events is None else events
        self.error = error
        self.params: list[dict] = []

    def __call__(self, method, path, **kwargs):
        if (method, path) != ("GET", "/audit"):
            raise ApiError(501, "Not implemented yet.")
        self.params.append(kwargs.get("params") or {})
        if self.error:
            raise self.error
        return self.events


def _page(me: dict) -> None:
    import streamlit as st

    from views import audit

    st.session_state["me"] = me
    audit.render()


def run(monkeypatch, api: FakeApi, me: dict = FIN_OWNER) -> AppTest:
    monkeypatch.setattr(api_client, "_request", api)
    at = AppTest.from_function(_page, kwargs={"me": me}).run()
    assert not at.exception, at.exception
    return at


def table(at: AppTest) -> list[dict]:
    return at.dataframe[0].value.to_dict("records")


# The table


def test_events_show_titles_not_document_ids(monkeypatch):
    at = run(monkeypatch, FakeApi())
    first, second = table(at)
    assert first["Event"] == "Question asked"
    assert first["When (UTC)"] == "2026-12-01 16:30:05"
    assert first["Question"] == "What's blocking the Q4 vendor payments?"
    assert first["User"] == "u-eng-member (Engineering member)"
    assert first["Cited"] == "Q4 vendor payments hold"
    # Each document once, in order.
    assert first["Retrieved"] == "Q4 vendor payments hold; Bank change checklist"
    assert first["Searched"] == first["Used"] == "Finance tickets (internal)"
    assert first["Denied"] == "Finance docs (restricted)"
    assert first["Grants"] == GRANT
    for value in first.values():
        assert DOC not in str(value) and OTHER_DOC not in str(value)
    assert second["Event"] == "Grant revoked"
    assert second["User"] == "u-admin (Engineering member, app admin)"
    assert second["Details"] == f"grant_id: {GRANT}"
    assert second["Question"] == second["Cited"] == ""


def test_a_missing_title_shows_as_untitled_never_as_an_id():
    row = event_row({**CHAT, "document_titles": {}})
    assert row["Cited"] == "(untitled document)"
    assert DOC not in str(row)


def test_times_are_shown_in_utc():
    assert event_row({**CHAT, "at": "2026-12-01T08:30:05-08:00"})["When (UTC)"] == (
        "2026-12-01 16:30:05"
    )


def test_no_events(monkeypatch):
    at = run(monkeypatch, FakeApi(events=[]))
    assert not at.dataframe
    assert "No events match these filters." in [c.value for c in at.caption]


def test_a_full_page_says_older_events_are_hidden(monkeypatch):
    at = run(monkeypatch, FakeApi(events=[CHAT] * LIMIT))
    assert any("newest 200" in c.value for c in at.caption)
    at = run(monkeypatch, FakeApi(events=[CHAT]))
    assert not any("newest" in c.value for c in at.caption)


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (ApiError(403, "Only department owners and app admins can read the audit log."), "warning"),
        (ApiError(0, "Cannot reach the API."), "error"),
    ],
)
def test_api_errors_are_shown(monkeypatch, error, shown):
    at = run(monkeypatch, FakeApi(error=error))
    assert not at.dataframe
    assert len(getattr(at, shown)) == 1


# Filters


def test_an_owner_gets_no_department_box_and_is_told_what_they_see(monkeypatch):
    api = FakeApi()
    at = run(monkeypatch, api)
    assert [t.label for t in at.text_input] == ["User ID"]
    assert any("touched Finance" in c.value for c in at.caption)
    assert api.params == [{"limit": LIMIT}]


def test_an_admin_can_filter_by_department(monkeypatch):
    api = FakeApi()
    at = run(monkeypatch, api, ADMIN)
    at.text_input(key="audit_department").input("  Finance ").run()
    assert api.params[-1] == {"limit": LIMIT, "department": "finance"}


def test_user_and_event_type_filters_are_sent(monkeypatch):
    api = FakeApi()
    at = run(monkeypatch, api)
    at.text_input(key="audit_user").input(" u-eng-member ").run()
    at.selectbox(key="audit_type").select("grant_revoked").run()
    assert api.params[-1] == {
        "limit": LIMIT,
        "user_id": "u-eng-member",
        "event_type": "grant_revoked",
    }


def test_a_date_range_is_sent_as_whole_utc_days(monkeypatch):
    api = FakeApi()
    at = run(monkeypatch, api)
    at.date_input(key="audit_from").set_value(date(2026, 12, 1)).run()
    at.date_input(key="audit_to").set_value(date(2026, 12, 3)).run()
    assert api.params[-1] == {
        "limit": LIMIT,
        "since": "2026-12-01T00:00:00+00:00",
        "until": "2026-12-04T00:00:00+00:00",
    }


def test_a_backwards_date_range_is_not_sent(monkeypatch):
    api = FakeApi()
    at = run(monkeypatch, api)
    calls = len(api.params)
    at.date_input(key="audit_from").set_value(date(2026, 12, 3))
    at.date_input(key="audit_to").set_value(date(2026, 12, 1)).run()
    assert len(api.params) == calls
    assert [e.value for e in at.error] == ["The start date is after the end date."]
    assert not at.dataframe


def test_every_pool_is_listed_once():
    eng_docs = {"department": "engineering", "source_type": "docs", "sensitivity": "public"}
    row = event_row({**CHAT, "pools_searched": [eng_docs, FIN_TICKETS, eng_docs]})
    assert row["Searched"] == "Engineering docs (public); Finance tickets (internal)"
