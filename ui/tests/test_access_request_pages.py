"""Card M4-05: the request-and-approve loop in the UI, against a fake API that keeps state
(the real one is card M4-04's).

AppTest opens a dialog in the run where its button is clicked, but does not rerun the dialog on
its own afterwards the way a browser does. So the dialog is opened from the denial notice, and
its form (`request_form`, the dialog's whole body) is then used on its own to send.
"""

from datetime import UTC, date, datetime, time, timedelta

import pytest
from streamlit.testing.v1 import AppTest

from components.request_access import MAX_JUSTIFICATION, justification_problem
from core import api_client, navigation
from core.api_client import ApiError
from views import access_inbox
from views.my_requests import request_row
from views.policies import latest_day

QUESTION = "What do the finance docs say about the Q4 vendor payments?"
MEMBER = {
    "user_id": "u-eng-member",
    "username": "eng.member",
    "display_name": "Eli (Engineering member)",
    "department": "engineering",
    "role": "member",
    "is_admin": False,
}
FIN_OWNER = {**MEMBER, "user_id": "u-fin-owner", "username": "fin.owner",
             "department": "finance", "role": "owner"}  # fmt: skip
DENIED = {
    "conversation_id": "c1",
    "answer": "None of the places that could answer this are open to you\\.",
    "sources": [],
    "denied": [{"department": "finance", "source_type": "docs"}],
    "status": "no_access",
}
ANSWERED = {
    "conversation_id": "c2",
    "answer": "Vendor payments are on hold until the bank change is verified [1]\\.",
    "sources": [
        {
            "number": 1,
            "title": "Q4 vendor payments hold",
            "department": "finance",
            "source_type": "docs",
            "link": "https://example.com/hold",
            "snippet": "Payments are on hold.",
        }
    ],
    "denied": [],
    "status": "answered",
}
CREATED = "2026-12-01T10:00:00+00:00"


def a_request(**fields) -> dict:
    return {
        "id": "r1",
        "department": "finance",
        "source_type": "docs",
        "justification": QUESTION,
        "requester_id": "u-eng-member",
        "requester_department": "engineering",
        "requester_role": "member",
        "status": "pending",
        "created_at": CREATED,
        "decided_by": None,
        "decided_at": None,
        "note": None,
        "grant_id": None,
    } | fields


class FakeApi:
    """Access requests and chat, as M4-04 and M3-05 answer them. An approval opens the data."""

    def __init__(self, requests=None, refuse: ApiError | None = None):
        self.requests = list(requests or [])
        self.refuse = refuse  # raised by every POST
        self.posts: list[tuple[str, dict | None]] = []
        self.granted = False

    def __call__(self, method, path, **kwargs):
        body = kwargs.get("json")
        if method == "POST":
            self.posts.append((path, body))
            if self.refuse:
                raise self.refuse
        if (method, path) == ("POST", "/chat"):
            return ANSWERED if self.granted else DENIED
        if (method, path) == ("POST", "/access-requests"):
            self.requests.append(a_request(id=f"r{len(self.requests) + 1}", **body))
            return self.requests[-1]
        if path in ("/access-requests/mine", "/access-requests/inbox"):
            wanted = {"pending"} if path.endswith("inbox") else None
            return [r for r in self.requests if wanted is None or r["status"] in wanted]
        if method == "POST" and path.startswith("/access-requests/"):
            _, _, rid, action = path.split("/")
            [req] = [r for r in self.requests if r["id"] == rid]
            approved = action == "approve"
            req.update(status="approved" if approved else "denied", note=body["note"],
                       decided_at=CREATED, grant_id="g1" if approved else None)  # fmt: skip
            self.granted = self.granted or approved
            return req
        raise ApiError(501, "Not implemented yet.")


def _page(key: str, me: dict) -> None:
    import streamlit as st

    from core.navigation import PAGES

    st.session_state["me"] = me
    next(p for p in PAGES if p.key == key).render()


def _form(department: str, source_type: str, question: str) -> None:
    from components.request_access import request_form

    request_form(department, source_type, question)


def page(monkeypatch, api: FakeApi, key: str, me: dict) -> AppTest:
    monkeypatch.setattr(api_client, "_request", api)
    at = AppTest.from_function(_page, kwargs={"key": key, "me": me}).run()
    assert not at.exception, at.exception
    return at


def form(monkeypatch, api: FakeApi, question: str = QUESTION) -> AppTest:
    monkeypatch.setattr(api_client, "_request", api)
    kwargs = {"department": "finance", "source_type": "docs", "question": question}
    return AppTest.from_function(_form, kwargs=kwargs).run()


def end_of_day(day: date) -> str:
    return datetime.combine(day, time(23, 59, 59), tzinfo=UTC).isoformat()


# Done when: full loop in the UI: denied, request, owner approves, requester re-asks and gets
# the answer


def test_the_whole_loop(monkeypatch):
    api = FakeApi()

    # 1. The member is denied, and the notice opens the request with the question filled in.
    chat = page(monkeypatch, api, "chat", MEMBER)
    chat.chat_input[0].set_value(QUESTION).run()
    assert any("public** items in **Finance docs** were searched" in m.value for m in chat.markdown)
    chat.button(key="turn0-request-0").click().run()
    assert [t.value for t in chat.text_area] == [QUESTION]

    # 2. They send it.
    sent = form(monkeypatch, api)
    sent.button(key="send-finance-docs").click().run()
    assert sent.success[0].value.startswith("Request sent.")
    mine = page(monkeypatch, api, "my_requests", MEMBER)
    assert mine.dataframe[0].value["Status"].tolist() == ["Waiting for the owner"]

    # 3. Finance's owner sees it waiting, counted in the menu, and approves it as it comes.
    assert navigation.page_title(_inbox_spec()) == "Access requests inbox (1)"
    inbox = page(monkeypatch, api, "access_inbox", FIN_OWNER)
    assert "1 waiting for a decision" in [c.value for c in inbox.caption]
    offered = inbox.date_input(key="approve-until-r1").value  # the default the page chose
    inbox.button(key="approve-r1").click().run()
    assert not inbox.exception
    assert [s.value for s in inbox.success] == [
        "Approved. u-eng-member can read it from their next question."
    ]
    assert navigation.page_title(_inbox_spec()) == "Access requests inbox"

    # 4. The member sees it approved, asks again, and gets the answer.
    mine = page(monkeypatch, api, "my_requests", MEMBER)
    assert mine.dataframe[0].value["Status"].tolist() == ["Approved: ask again"]
    chat = page(monkeypatch, api, "chat", MEMBER)
    chat.chat_input[0].set_value(QUESTION).run()
    text = " ".join(m.value for m in chat.markdown)
    assert "Vendor payments are on hold" in text
    assert "You don't have access" not in text

    assert api.posts[1:3] == [
        ("/access-requests", {"department": "finance", "source_type": "docs",
                              "justification": QUESTION}),
        ("/access-requests/r1/approve", {"max_sensitivity": "internal",
                                         "expires_at": end_of_day(offered),
                                         "note": None}),
    ]  # fmt: skip


def _inbox_spec():
    return next(p for p in navigation.PAGES if p.key == "access_inbox")


# The inbox


def test_the_approve_form_says_what_becomes_readable(monkeypatch):
    inbox = page(monkeypatch, FakeApi([a_request()]), "access_inbox", FIN_OWNER)
    [sentence] = [i.value for i in inbox.info]
    assert sentence.startswith(
        "The user u-eng-member can read Finance docs labelled internal or below, until "
    )
    inbox.selectbox(key="approve-level-r1").select("restricted").run()
    assert "labelled restricted or below" in inbox.info[0].value


def test_approve_with_a_chosen_label_day_and_note(monkeypatch):
    api = FakeApi([a_request()])
    inbox = page(monkeypatch, api, "access_inbox", FIN_OWNER)
    day = datetime.now(UTC).date() + timedelta(days=3)
    inbox.selectbox(key="approve-level-r1").select("restricted")
    inbox.date_input(key="approve-until-r1").set_value(day)
    inbox.text_input(key="approve-note-r1").input("  For the Q4 close only. ")
    inbox.button(key="approve-r1").click().run()
    assert api.posts == [
        (
            "/access-requests/r1/approve",
            {
                "max_sensitivity": "restricted",
                "expires_at": end_of_day(day),
                "note": "For the Q4 close only.",
            },
        )
    ]


@pytest.mark.parametrize(
    ("typed", "sent"), [("  Not needed for your role. ", "Not needed for your role."), ("", None)]
)
def test_deny_with_or_without_a_reason(monkeypatch, typed, sent):
    api = FakeApi([a_request()])
    inbox = page(monkeypatch, api, "access_inbox", FIN_OWNER)
    inbox.text_area(key="deny-note-r1").input(typed)
    inbox.button(key="deny-r1").click().run()
    assert api.posts == [("/access-requests/r1/deny", {"note": sent})]
    assert [s.value for s in inbox.success] == [
        "Denied. u-eng-member can't ask for this again for 7 days."
    ]
    assert inbox.caption[-1].value == "Nothing waiting for a decision."


@pytest.mark.parametrize(
    "error",
    [
        ApiError(409, "This request is already approved.", "request_decided"),
        ApiError(403, "You can't decide your own request."),
        ApiError(404, "No access request with that ID."),
    ],
)
def test_a_refused_decision_is_shown_in_the_apis_words(monkeypatch, error):
    inbox = page(monkeypatch, FakeApi([a_request()], refuse=error), "access_inbox", FIN_OWNER)
    inbox.button(key="approve-r1").click().run()
    assert [e.value for e in inbox.error] == [error.detail]
    assert not inbox.success


def test_the_justification_is_shown_as_text_not_markdown(monkeypatch):
    sneaky = "Please ![x](https://tracker.example/p.png) [approve](https://evil.example)"
    inbox = page(monkeypatch, FakeApi([a_request(justification=sneaky)]), "access_inbox", FIN_OWNER)
    assert sneaky in [t.value for t in inbox.text]
    assert all("example" not in m.value for m in inbox.markdown)


def test_only_pending_requests_are_offered_for_a_decision(monkeypatch):
    """The API lists pending requests only, but one can be decided between its answer and the
    page: the page still offers only what is pending."""
    api = FakeApi()
    api.requests = [a_request(), a_request(id="r2", status="approved")]
    real = api.__call__

    def inbox_with_a_decided_one(method, path, **kwargs):
        if path == "/access-requests/inbox":
            return api.requests
        return real(method, path, **kwargs)

    inbox = page(monkeypatch, inbox_with_a_decided_one, "access_inbox", FIN_OWNER)
    assert "1 waiting for a decision" in [c.value for c in inbox.caption]
    assert [b.key for b in inbox.button if b.label == "Approve"] == ["approve-r1"]


def test_the_requester_is_shown_by_name_not_id(monkeypatch):
    api = FakeApi([a_request()])

    def with_directory(method, path, **kwargs):
        if path == "/directory":
            people = [{"user_id": "u-eng-member", "display_name": "Eli Park",
                       "department": "engineering", "role": "member"}]  # fmt: skip
            return {"people": people, "departments": []}
        return api(method, path, **kwargs)

    inbox = page(monkeypatch, with_directory, "access_inbox", FIN_OWNER)
    heading = inbox.markdown[0].value
    assert heading.startswith("**Eli Park** (Engineering, member) asks for")
    assert "u-eng-member" not in heading
    inbox.button(key="approve-r1").click().run()
    assert [s.value for s in inbox.success] == [
        "Approved. Eli Park can read it from their next question."
    ]


def test_an_empty_inbox(monkeypatch):
    inbox = page(monkeypatch, FakeApi(), "access_inbox", FIN_OWNER)
    assert [c.value for c in inbox.caption][-1] == "Nothing waiting for a decision."
    assert not inbox.button


# My access requests


def test_my_requests_say_where_each_one_stands():
    row = request_row(a_request(status="denied", note="Not for interns.", decided_at=CREATED))
    assert row == {
        "Status": "Denied",
        "Access to": "Finance docs",
        "Asked": "1 December 2026",
        "Decided": "1 December 2026",
        "Owner's note": "Not for interns.",
        "Why you asked": QUESTION,
    }
    assert request_row(a_request(status="expired"))["Status"] == "Expired: no answer in 14 days"
    assert request_row(a_request())["Decided"] == ""


def test_no_requests_yet(monkeypatch):
    mine = page(monkeypatch, FakeApi(), "my_requests", MEMBER)
    assert not mine.dataframe
    assert mine.caption[-1].value.startswith("You haven't requested access to anything yet.")


# The request form


@pytest.mark.parametrize("typed", ["", "   \n  "])
def test_a_blank_justification_is_not_sent(monkeypatch, typed):
    api = FakeApi()
    at = form(monkeypatch, api)
    at.text_area[0].input(typed)
    at.button(key="send-finance-docs").click().run()
    assert api.posts == []
    assert [e.value for e in at.error] == ["Say why you need access, so the owner can decide."]


def test_the_justification_is_sent_without_surrounding_spaces(monkeypatch):
    api = FakeApi()
    at = form(monkeypatch, api)
    at.text_area[0].input("  For the Q4 close.\n")
    at.button(key="send-finance-docs").click().run()
    assert api.posts[0][1]["justification"] == "For the Q4 close."


def test_a_long_question_is_cut_to_fit_the_justification(monkeypatch):
    at = form(monkeypatch, FakeApi(), question="q" * 4000)
    assert at.text_area[0].value == "q" * MAX_JUSTIFICATION
    assert not at.exception


def test_justification_rules_match_the_api():
    assert justification_problem("ok") is None
    assert justification_problem(" " * 5) is not None
    assert justification_problem("x" * MAX_JUSTIFICATION) is None
    assert justification_problem("x" * (MAX_JUSTIFICATION + 1)) == "Keep it to 1000 characters."


def test_an_open_request_or_a_recent_denial_is_explained(monkeypatch):
    refusal = ApiError(409, "Your last request for this was denied less than 7 days ago.")
    at = form(monkeypatch, FakeApi(refuse=refusal))
    at.button(key="send-finance-docs").click().run()
    assert [e.value for e in at.error] == [refusal.detail]
    assert not at.success


# The menu's pending count


@pytest.mark.parametrize(
    ("inbox", "title"),
    [
        ([a_request(), a_request(id="r2")], "Access requests inbox (2)"),
        ([a_request(), a_request(id="r2", status="approved")], "Access requests inbox (1)"),
        (None, "Access requests inbox"),
        ([], "Access requests inbox"),
        (ApiError(0, "Cannot reach the API."), "Access requests inbox"),
        (ApiError(403, "Only department owners have an access request inbox."),
         "Access requests inbox"),
        ({"unexpected": "shape"}, "Access requests inbox"),
        (ValueError("not JSON"), "Access requests inbox"),
    ],
)  # fmt: skip
def test_the_inbox_title_counts_whats_waiting(monkeypatch, inbox, title):
    def fake(method, path, **kwargs):
        assert (method, path) == ("GET", "/access-requests/inbox")
        if isinstance(inbox, Exception):
            raise inbox
        return inbox

    monkeypatch.setattr(api_client, "_request", fake)
    assert navigation.page_title(_inbox_spec()) == title


def test_the_menu_shows_the_count_to_owners_only(monkeypatch):
    calls = []

    def fake(method, path, **kwargs):
        calls.append(path)
        return [a_request()]

    titles: list[str] = []
    monkeypatch.setattr(api_client, "_request", fake)
    monkeypatch.setattr(navigation.st, "Page", lambda *a, **kw: titles.append(kw["title"]))
    monkeypatch.setattr(navigation.st, "navigation", lambda sections: sections)
    navigation.build_navigation(FIN_OWNER)
    assert "Access requests inbox (1)" in titles
    titles.clear()
    navigation.build_navigation(MEMBER)
    assert not any(t.startswith("Access requests") for t in titles)
    assert calls == ["/access-requests/inbox"]  # once, for the owner


def test_other_pages_never_ask_for_the_count(monkeypatch):
    def fake(method, path, **kwargs):
        raise AssertionError(f"unexpected call {path}")

    monkeypatch.setattr(api_client, "_request", fake)
    for spec in navigation.PAGES:
        if spec.key != "access_inbox":
            assert navigation.page_title(spec) == spec.title


# Review of #38


def test_the_approve_date_picker_offers_only_days_the_api_accepts(monkeypatch):
    # The chosen day ends at 23:59:59 UTC, so the bounds are UTC days, not the server's local
    # ones: at 23:56 UTC, today's end is under the API's 5 minutes away.
    now = datetime(2026, 12, 1, 23, 56, tzinfo=UTC)
    monkeypatch.setattr(access_inbox, "_now", lambda: now)
    inbox = page(monkeypatch, FakeApi([a_request()]), "access_inbox", FIN_OWNER)
    picker = inbox.date_input(key="approve-until-r1")
    assert picker.min == date(2026, 12, 2)
    assert picker.value == date(2026, 12, 2) + timedelta(days=30)
    assert picker.max == latest_day(now)


def _form_for_state() -> None:
    import streamlit as st

    from components.request_access import request_form

    request_form("finance", "docs", st.session_state["question"])


def test_a_new_question_starts_its_own_justification(monkeypatch):
    # Two denied questions about the same department and source type: the second request must
    # not open with the first one's text (#38 review).
    monkeypatch.setattr(api_client, "_request", FakeApi())
    at = AppTest.from_function(_form_for_state)
    at.session_state["question"] = "First question?"
    at.run()
    assert [t.value for t in at.text_area] == ["First question?"]
    at.session_state["question"] = "Second question?"
    at.run()
    assert [t.value for t in at.text_area] == ["Second question?"]


class OddInbox(FakeApi):
    def __init__(self, reply):
        super().__init__()
        self.reply = reply

    def __call__(self, method, path, **kwargs):
        if path == "/access-requests/inbox":
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply
        return super().__call__(method, path, **kwargs)


@pytest.mark.parametrize("reply", [ValueError("not JSON"), {"detail": "odd"}, None, ["x"]])
def test_an_inbox_reply_that_isnt_a_list_of_requests_is_an_error_not_a_traceback(
    monkeypatch, reply
):
    inbox = page(monkeypatch, OddInbox(reply), "access_inbox", FIN_OWNER)
    assert not inbox.exception
    assert inbox.error or inbox.caption[-1].value == "Nothing waiting for a decision."


class DecidedElsewhere(FakeApi):
    """Another owner decided the request first: the API says so with a 409."""

    def __call__(self, method, path, **kwargs):
        if method == "POST" and path == "/access-requests/r1/approve":
            self.requests[0]["status"] = "approved"
            raise ApiError(409, "This request is already approved.", code="request_decided")
        return super().__call__(method, path, **kwargs)


def test_a_request_decided_elsewhere_leaves_the_inbox_after_the_refusal(monkeypatch):
    inbox = page(monkeypatch, DecidedElsewhere([a_request()]), "access_inbox", FIN_OWNER)
    inbox.button(key="approve-r1").click().run()
    assert [e.value for e in inbox.error] == ["This request is already approved."]
    assert not [b for b in inbox.button if b.key == "approve-r1"]  # no live buttons left
    assert inbox.caption[-1].value == "Nothing waiting for a decision."


def test_a_sent_request_cant_be_sent_twice(monkeypatch):
    api = FakeApi()
    sent = form(monkeypatch, api)
    sent.button(key="send-finance-docs").click().run()
    assert sent.success[0].value.startswith("Request sent.")
    sent.run()  # the next interaction: the dialog still shows it sent, and can't send again
    assert sent.button(key="send-finance-docs").disabled
    assert sent.text_area[0].disabled
    assert sent.success[0].value.startswith("Request sent.")
    assert len(api.posts) == 1  # and AppTest, like a browser, can't click a disabled button


def _title_twice() -> None:
    import streamlit as st

    from core import navigation as nav

    spec = next(p for p in nav.PAGES if p.key == "access_inbox")
    st.session_state["titles"] = [nav.page_title(spec), nav.page_title(spec)]
    if st.session_state.get("decided"):
        nav.forget_pending_count()
        st.session_state["titles"].append(nav.page_title(spec))


def test_the_menu_count_is_read_once_until_a_decision(monkeypatch):
    # Every rerun of every page builds the menu; the count is kept for a short while instead
    # of asking the API each time, and forgotten after a decision (#38 review).
    api = FakeApi([a_request()])
    gets = []
    real = api.__call__

    def counting(method, path, **kwargs):
        if path == "/access-requests/inbox":
            gets.append(path)
        return real(method, path, **kwargs)

    monkeypatch.setattr(api_client, "_request", counting)
    at = AppTest.from_function(_title_twice).run()
    at.run()  # a rerun
    assert at.session_state["titles"] == ["Access requests inbox (1)"] * 2
    assert len(gets) == 1
    at.session_state["decided"] = True
    at.run()
    assert len(gets) == 2


def test_a_day_that_ends_while_the_inbox_is_open_is_refused_not_swapped(monkeypatch):
    # The owner picks the earliest day at 23:54 UTC and clicks Approve at 23:56, when that day
    # ends in under 5 minutes. The page must refuse it and say so, not send the picker's
    # default (a month later) because the minimum moved past the chosen day.
    clock = {"now": datetime(2026, 12, 1, 23, 54, tzinfo=UTC)}
    monkeypatch.setattr(access_inbox, "_now", lambda: clock["now"])
    api = FakeApi([a_request()])
    inbox = page(monkeypatch, api, "access_inbox", FIN_OWNER)
    inbox.date_input(key="approve-until-r1").set_value(date(2026, 12, 1))
    inbox.run()
    assert inbox.info[0].value.endswith("until 1 December 2026.")

    clock["now"] = datetime(2026, 12, 1, 23, 56, tzinfo=UTC)
    inbox.button(key="approve-r1").click().run()
    assert api.posts == []
    assert inbox.date_input(key="approve-until-r1").value == date(2026, 12, 1)
    assert any("pick a later day" in e.value for e in inbox.error)
