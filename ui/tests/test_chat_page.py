"""Card M3-08: the chat page, against a fake chat API (the real one is M3-05's).

Answers arrive as the markdown the answer step writes (api/app/shared/answer_text.py): text
escaped, markers [n] unescaped, code in backtick runs. These tests use that form.
"""

import re

import pytest
from streamlit.testing.v1 import AppTest

from components.answer import link_citations
from core import api_client
from core.api_client import ApiError

QUESTION = "What's blocking the Q4 vendor payments?"
FOLLOW_UP = "And who approves them?"


def source(number: int, title: str, **fields) -> dict:
    return {
        "number": number,
        "title": title,
        "department": "finance",
        "source_type": "docs",
        "link": f"https://example.com/{number}",
        "snippet": f"Snippet of {title}.",
    } | fields


FIRST = {
    "conversation_id": "c1",
    "answer": "Payments wait on the bank change check [1]\\. The hold ends in January [2]\\.",
    "sources": [source(2, "Q4 close calendar"), source(1, "Vendor payments hold")],
    "denied": [{"department": "engineering", "source_type": "tickets"}],
    "status": "answered",
}
SECOND = {
    "conversation_id": "c1",
    "answer": "The controller approves them [1]\\.",
    "sources": [source(1, "Expense policy")],
    "denied": [],
    "status": "answered",
}


class FakeChat:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.asked: list[dict] = []

    def __call__(self, method, path, **kwargs):
        if (method, path) == ("POST", "/chat"):
            self.asked.append(kwargs["json"])
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        raise ApiError(501, "Not implemented yet.")


def _page() -> None:
    from views import chat

    chat.render()


def ask(monkeypatch, api: FakeChat, *questions: str) -> AppTest:
    monkeypatch.setattr(api_client, "_request", api)
    at = AppTest.from_function(_page).run()
    for question in questions:
        at.chat_input[0].set_value(question).run()
        assert not at.exception, at.exception
    return at


def linked_numbers(markdown: str) -> list[int]:
    return [int(n) for n in re.findall(r"\]\(#source-([0-9]+)\)", markdown)]


def answers(at: AppTest) -> list[str]:
    return [m.value for m in at.markdown if "\\." in m.value]


def panel_numbers(at: AppTest) -> list[int]:
    return [int(h.value.strip("\\[]")) for h in at.subheader if h.value.startswith("\\[")]


# Done when: citation numbers match the sources panel


def test_each_citation_links_to_the_source_with_its_number(monkeypatch):
    at = ask(monkeypatch, FakeChat(FIRST), QUESTION)
    [answer] = answers(at)
    assert linked_numbers(answer) == [1, 2]
    # The panel lists the same numbers, in order, each heading its link target.
    assert panel_numbers(at) == [1, 2]
    anchors = [h.proto.anchor for h in at.subheader if h.value.startswith("\\[")]
    assert anchors == ["source-1", "source-2"]
    titles = [t.value for t in at.text]
    assert titles.index("Vendor payments hold") < titles.index("Q4 close calendar")


def test_earlier_answers_keep_their_own_sources(monkeypatch):
    at = ask(monkeypatch, FakeChat(FIRST, SECOND), QUESTION, FOLLOW_UP)
    first, second = answers(at)
    # Only the latest answer links into the panel, which shows its sources.
    assert linked_numbers(first) == [] and "[1]" in first and "[2]" in first
    assert linked_numbers(second) == [1]
    assert panel_numbers(at) == [1]
    [earlier] = at.expander
    assert earlier.label == "Sources (2)"
    assert [t.value for t in earlier.text if t.value.endswith("hold")] == ["Vendor payments hold"]
    assert "Expense policy" in [t.value for t in at.text]


def test_the_follow_up_is_sent_in_the_same_conversation(monkeypatch):
    api = FakeChat(FIRST, SECOND)
    ask(monkeypatch, api, QUESTION, FOLLOW_UP)
    assert api.asked == [
        {"question": QUESTION, "conversation_id": None},
        {"question": FOLLOW_UP, "conversation_id": "c1"},
    ]


# What the page shows besides answers


@pytest.mark.parametrize(
    ("status", "message"),
    [
        ("no_access", "None of the places that could answer this are open to you."),
        ("nothing_found", "Nothing you have access to answers this question."),
    ],
)
def test_no_answer_says_why(monkeypatch, status, message):
    reply = {**FIRST, "answer": "No answer\\.", "sources": [], "status": status}
    at = ask(monkeypatch, FakeChat(reply), QUESTION)
    assert [i.value for i in at.info] == [message]
    assert answers(at) == []


def test_one_denial_notice_per_denied_pool(monkeypatch):
    reply = {
        **FIRST,
        "denied": [
            {"department": "engineering", "source_type": "tickets"},
            {"department": "finance", "source_type": "discord"},
        ],
    }
    at = ask(monkeypatch, FakeChat(reply), QUESTION)
    notices = [m.value for m in at.markdown if "You don't have access" in m.value]
    assert len(notices) == 2
    assert "**Engineering tickets**" in notices[0] and "**Finance discord**" in notices[1]
    assert [b.label for b in at.button].count("Request access") == 2


def test_a_failed_answer_says_so_and_shows_the_question_to_ask_again(monkeypatch):
    down = ApiError(503, "The assistant can't answer right now. Try again in a minute.")
    at = ask(monkeypatch, FakeChat(down), QUESTION)
    assert [e.value for e in at.error] == [down.detail]
    assert f"Not answered: {QUESTION}" in [t.value for t in at.text]
    assert answers(at) == []
    assert "chat_turns" in at.session_state and at.session_state["chat_turns"] == []


def test_a_source_without_a_link_gets_no_open_button(monkeypatch):
    # A ticket count (card M4-08) is counted live from the ticket system: nothing to open.
    count = source(
        1,
        "Ticket count: Finance (ticket_count_by_status)",
        source_type="tickets",
        link="",
        snippet="Finance tickets, counted from the ticket system.\nOpen: 1.\nTotal: 3.",
    )
    reply = {**FIRST, "sources": [count, source(2, "Q4 close calendar")]}
    at = ask(monkeypatch, FakeChat(reply), QUESTION)
    assert [b.proto.url for b in at.get("link_button")] == ["https://example.com/2"]
    assert count["snippet"] in [t.value for t in at.text]


def test_titles_snippets_and_questions_never_render_as_markdown(monkeypatch):
    sneaky = source(
        1, "[Click here](https://evil.example)", snippet="![x](https://tracker.example/p.png)"
    )
    reply = {**FIRST, "sources": [sneaky], "answer": "See this [1]\\."}
    at = ask(monkeypatch, FakeChat(reply), "**Is** this <b>bold</b>?")
    texts = [t.value for t in at.text]
    assert "[Click here](https://evil.example)" in texts
    assert "![x](https://tracker.example/p.png)" in texts
    assert "**Is** this <b>bold</b>?" in texts
    for element in at.markdown:
        assert "evil.example" not in element.value and "tracker.example" not in element.value
        assert "<b>" not in element.value


# link_citations, on the markdown the answer step writes


@pytest.mark.parametrize(
    ("markdown", "numbers", "expected"),
    [
        ("Held [1] and [2]\\.", {1, 2}, "Held [\\[1\\]](#source-1) and [\\[2\\]](#source-2)\\."),
        # A number the answer has no source for stays as it is.
        ("Held [3]\\.", {1}, "Held [3]\\."),
        # Escaped brackets are text, not markers.
        ("Not \\[1\\] here\\.", {1}, "Not \\[1\\] here\\."),
        # An escaped backslash right before a marker: the marker still counts.
        ("C:\\\\[1]", {1}, "C:\\\\[\\[1\\]](#source-1)"),
        # Markers inside inline code are code.
        ("Run `x[1]` then [1]\\.", {1}, "Run `x[1]` then [\\[1\\]](#source-1)\\."),
        # Inline code fenced by two backticks, holding one.
        ("``a`[1]b`` and [1]", {1}, "``a`[1]b`` and [\\[1\\]](#source-1)"),
        # A fenced block, its info string and lines included.
        (
            "See [1]\\.\n\n```python\nprint(a[1])\n```\n\nAnd [1]\\.",
            {1},
            "See [\\[1\\]](#source-1)\\.\n\n```python\nprint(a[1])\n```\n\n"
            "And [\\[1\\]](#source-1)\\.",
        ),
        # A code span ends only at a run of as many backticks, as the renderer reads it.
        ("`a``b` [1]", {1}, "`a``b` [\\[1\\]](#source-1)"),
        # Code that never closes: nothing after it is linked.
        ("Before [1] `after [1]", {1}, "Before [\\[1\\]](#source-1) `after [1]"),
        # Full-width or other digits are not markers the answer step writes.
        ("Held [١]\\.", {1}, "Held [١]\\."),
    ],
)
def test_link_citations(markdown, numbers, expected):
    assert link_citations(markdown, numbers) == expected


def test_link_citations_changes_nothing_but_the_markers():
    markdown = "A \\[b\\] `c[1]` d\\_e [1]\\\nf"
    linked = link_citations(markdown, {1})
    assert linked.replace("[\\[1\\]](#source-1)", "[1]") == markdown
