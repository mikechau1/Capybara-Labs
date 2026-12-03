"""Card M4-03: the Audit log page, against a fake audit API (the real one is in this card too:
api/app/modules/audit/reader.py decides what each reader sees; the page only shows it)."""

import json
from datetime import date, datetime, timedelta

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


def test_more_than_a_page_says_older_events_exist_and_exactly_a_page_does_not(monkeypatch):
    # The page asks for LIMIT + 1, so it knows whether more exist (#36 review).
    at = run(monkeypatch, FakeApi(events=many(LIMIT + 1)))
    assert len(table(at)) == LIMIT
    assert any("Older events" in c.value for c in at.caption)
    assert [b for b in at.button if b.key == "audit_older"]
    at = run(monkeypatch, FakeApi(events=many(LIMIT)))
    assert len(table(at)) == LIMIT
    assert not any("Older events" in c.value for c in at.caption)
    assert not [b for b in at.button if b.key == "audit_older"]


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
    assert api.params == [{"limit": LIMIT + 1}]


def test_an_admin_can_filter_by_department(monkeypatch):
    api = FakeApi()
    at = run(monkeypatch, api, ADMIN)
    at.text_input(key="audit_department").input("  Finance ").run()
    assert api.params[-1] == {"limit": LIMIT + 1, "department": "finance"}


def test_user_and_event_type_filters_are_sent(monkeypatch):
    api = FakeApi()
    at = run(monkeypatch, api)
    at.text_input(key="audit_user").input(" u-eng-member ").run()
    at.selectbox(key="audit_type").select("grant_revoked").run()
    assert api.params[-1] == {
        "limit": LIMIT + 1,
        "user_id": "u-eng-member",
        "event_type": "grant_revoked",
    }


def test_a_date_range_is_sent_as_whole_utc_days(monkeypatch):
    api = FakeApi()
    at = run(monkeypatch, api)
    at.date_input(key="audit_from").set_value(date(2026, 12, 1)).run()
    at.date_input(key="audit_to").set_value(date(2026, 12, 3)).run()
    assert api.params[-1] == {
        "limit": LIMIT + 1,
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


# Review of #36: every event of a busy day can be reached


def many(count: int, start: str = "2026-12-01T18:00:00+00:00", same_at: set | None = None) -> list:
    """`count` chat events, newest first, a second apart. Indexes in `same_at` share the `at` of
    the event before them."""
    events, at = [], datetime.fromisoformat(start)
    for i in range(count):
        if i and i not in (same_at or set()):
            at -= timedelta(seconds=1)
        events.append({**CHAT, "id": f"e{i:04d}", "at": at.isoformat()})
    return events


class PagingApi(FakeApi):
    """The audit API's order and limits: newest first, `at < until`, at most `limit`."""

    def __call__(self, method, path, **kwargs):
        params = kwargs.get("params") or {}
        self.params.append(params)
        found = self.events
        if "until" in params:
            until = datetime.fromisoformat(params["until"])
            found = [e for e in found if datetime.fromisoformat(e["at"]) < until]
        return found[: params["limit"]]


def test_older_events_are_reached_page_by_page(monkeypatch):
    api = PagingApi(events=many(450))
    at = run(monkeypatch, api)
    seen = list(at.session_state["audit_shown"])
    assert len(seen) == LIMIT
    at.button(key="audit_older").click().run()
    assert len(at.session_state["audit_shown"]) == LIMIT
    seen += at.session_state["audit_shown"]
    at.button(key="audit_older").click().run()
    seen += at.session_state["audit_shown"]
    assert len(at.session_state["audit_shown"]) == 50
    assert not [b for b in at.button if b.key == "audit_older"]  # nothing older left
    assert seen == [e["id"] for e in api.events]  # every event, once, in order
    at.button(key="audit_newest").click().run()
    assert at.session_state["audit_shown"] == seen[:LIMIT]


def test_events_at_the_same_moment_across_a_page_break_are_shown_once(monkeypatch):
    # The 200th and 201st events share their time: the next page starts at that moment again
    # (reader.py: allow for overlap), and drops the ones already shown.
    api = PagingApi(events=many(260, same_at={LIMIT, LIMIT + 1}))
    at = run(monkeypatch, api)
    first = list(at.session_state["audit_shown"])
    at.button(key="audit_older").click().run()
    second = list(at.session_state["audit_shown"])
    assert first + second == [e["id"] for e in api.events]


def test_changing_the_filters_starts_again_from_the_newest(monkeypatch):
    api = PagingApi(events=many(450))
    at = run(monkeypatch, api)
    at.button(key="audit_older").click().run()
    assert "until" in api.params[-1]
    at.selectbox(key="audit_type").select("chat").run()
    assert "until" not in api.params[-1]
    assert at.session_state["audit_shown"][0] == "e0000"


def test_nested_details_read_as_json():
    metric = {"name": "ticket_count_by_status", "params": {"department": "finance"}}
    row = event_row({**CHAT, "detail": {"fell_back": False, "metric": metric}})
    assert row["Details"] == f"fell_back: false, metric: {json.dumps(metric)}"


def test_a_broad_search_says_how_wide_it_was():
    # It records only the pools its sent chunks came from (#45), so an empty "Searched" cell
    # would read as "nothing was searched" (#45 review).
    nothing = event_row({**CHAT, "pools_searched": [], "detail": {"pools_searched_broadly": 9}})
    assert nothing["Searched"] == "a broad search over 9 pools"
    some = event_row(
        {**CHAT, "pools_searched": [FIN_TICKETS], "detail": {"pools_searched_broadly": 1}}
    )
    assert some["Searched"].endswith("; a broad search over 1 pool")
    assert event_row({**CHAT, "detail": {}})["Searched"] == event_row(CHAT)["Searched"]


# Names, not user IDs

PEOPLE = {"u-eng-member": "Eli Park", "u-fin-owner": "Olivia Grant"}


def test_a_row_names_the_user():
    assert event_row(CHAT, PEOPLE)["User"] == "Eli Park (Engineering member)"
    assert event_row(CHAT)["User"] == "u-eng-member (Engineering member)"  # no directory


class NamedApi(FakeApi):
    def __call__(self, method, path, **kwargs):
        if path == "/directory":
            people = [{"user_id": k, "display_name": v, "department": "x", "role": "member"}
                      for k, v in PEOPLE.items()]  # fmt: skip
            return {"people": people, "departments": []}
        return super().__call__(method, path, **kwargs)


def test_the_user_filter_is_a_list_of_names(monkeypatch):
    api = NamedApi()
    monkeypatch.setattr(api_client, "_request", api)
    at = AppTest.from_function(_page, kwargs={"me": FIN_OWNER}).run()
    pick = at.selectbox(key="audit_user_pick")
    assert sorted(pick.options) == ["Eli Park", "Olivia Grant"]
    pick.set_value("u-eng-member").run()
    assert api.params[-1]["user_id"] == "u-eng-member"
