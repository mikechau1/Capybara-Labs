"""The viewer's layout of a document's text (components/document_body.py)."""

from components.document_body import Block, blocks, escape

DOC = """Q4 vendor payments hold

Why Q4 vendor payments are on hold and what happens next.

Status

Q4 vendor payments have been on hold since November 4. The bank rejects the payment files
from the new ERP, Ledgerly (Engineering is fixing this in ENG-412).

- Held: 37 invoices, 412,800 dollars in total.
- Late fees so far: none. Northwind agreed to waive fees
  until December 12.

Next steps

1. Pay the held invoices in one manual run.
2. Tell affected vendors the new date.

| Date | Step |
|---|---|
| December 31 | Quarter ends |
| January 5 | Accruals due |"""

TICKET = """Status: in progress. Priority: urgent. Assignee: Maya Chen. Opened: 2026-11-25.

Loading the invoices tab takes more than 20 seconds for the largest accounts. Add
pagination to the invoices query and an index on (account_id, issued_at)."""

DISCORD = """[2026-11-16 09:05] Omar Haddad: Reminder: the freeze runs December 15 to January 5.
[2026-11-16 09:12] Eli Park: Noted. Does the freeze cover the docs site too?
and the status page?"""


def test_a_doc_becomes_headings_paragraphs_lists_and_a_table():
    found = blocks("docs", "Q4 vendor payments hold", DOC)
    assert [b.kind for b in found] == [
        "paragraph", "heading", "paragraph", "list", "heading", "list", "table",
    ]  # fmt: skip
    assert found[1].text == "Status"
    # Wrapped lines are joined into one paragraph and one list item.
    assert found[2].text.startswith("Q4 vendor payments have been on hold since November 4. The")
    assert "\n" not in found[2].text
    assert (
        found[3].items[1]
        == "Late fees so far: none. Northwind agreed to waive fees until December 12."
    )
    assert found[3].ordered is False and found[5].ordered is True
    assert found[5].items == [
        "Pay the held invoices in one manual run.",
        "Tell affected vendors the new date.",
    ]
    assert found[6].rows == [
        ["Date", "Step"],
        ["December 31", "Quarter ends"],
        ["January 5", "Accruals due"],
    ]


def test_the_title_isnt_repeated_but_a_sentence_is_never_a_heading():
    found = blocks("docs", "Runbook", "Runbook\n\nHow to check the job.\n\nShort line")
    assert [(b.kind, b.text) for b in found] == [
        ("paragraph", "How to check the job."),
        ("heading", "Short line"),
    ]


def test_a_ticket_shows_its_fields_then_its_description():
    found = blocks("tickets", "ENG-426 Customer dashboard is slow", TICKET)
    assert found[0] == Block(
        "fields",
        fields=[
            ("Status", "in progress"),
            ("Priority", "urgent"),
            ("Assignee", "Maya Chen"),
            ("Opened", "2026-11-25"),
        ],
    )
    assert found[1].kind == "paragraph" and found[1].text.endswith("(account_id, issued_at).")


def test_a_ticket_without_fields_is_just_text():
    found = blocks("tickets", "T", "Something broke. Please look.")
    assert [b.kind for b in found] == ["paragraph"]


def test_discord_lines_become_messages_and_a_next_line_stays_with_its_message():
    found = blocks("discord", "#eng-general on 2026-11-16", DISCORD)
    assert [(b.kind, b.name, b.when) for b in found] == [
        ("message", "Omar Haddad", "2026-11-16 09:05"),
        ("message", "Eli Park", "2026-11-16 09:12"),
    ]
    assert found[0].text == "Reminder: the freeze runs December 15 to January 5."
    assert found[1].text == "Noted. Does the freeze cover the docs site too?\nand the status page?"


def test_nothing_in_a_document_can_become_a_link_image_or_html():
    shown = escape(
        "[click](https://evil.example) ![x](https://evil.example/a.png) <b>hi</b> "
        "https://evil.example www.evil.example me@evil.example **bold** $x$"
    )
    for live in ("](", "![", "<b>", "https://", "www.", "me@", "**", "$x$"):
        assert live not in shown
    assert shown.replace("\\", "") == (
        "[click](https://evil.example) ![x](https://evil.example/a.png) <b>hi</b> "
        "https://evil.example www.evil.example me@evil.example **bold** $x$"
    )  # every character still there, as written


def test_an_empty_document_has_no_blocks():
    assert blocks("docs", "T", "") == []
    assert blocks("discord", "T", "  \n ") == []


def test_a_label_and_value_line_is_never_a_heading():
    found = blocks("docs", "T", "Reference: CANARY-FIN-INT-02-PUFFIN\n\nStatus")
    assert [(b.kind, b.text) for b in found] == [
        ("paragraph", "Reference: CANARY-FIN-INT-02-PUFFIN"),
        ("heading", "Status"),
    ]


def test_a_ticket_has_no_headings():
    found = blocks("tickets", "T", TICKET + "\n\nDone on Friday")
    assert "heading" not in [b.kind for b in found]


def test_each_kind_says_where_it_comes_from():
    from components.document_body import origin

    doc = {
        "source_type": "docs",
        "title": "Expense policy",
        "link": "seed/docs/finance/public/expense-policy.md",
        "updated_at": "2026-11-20T10:00:00Z",
    }
    ticket = {
        "source_type": "tickets",
        "title": "FIN-1042 Pay the held Q4 vendor invoices",
        "link": "https://tickets.capybara-labs.example/browse/FIN-1042",
        "updated_at": None,
    }
    day = {
        "source_type": "discord",
        "title": "#fin-announcements on 2026-11-02",
        "link": "https://discord.example/channels/1/2/3",
        "updated_at": None,
    }
    thread = {
        "source_type": "discord",
        "title": "#eng-payments: ENG-412: export pain.001 v03",
        "link": "https://discord.example/channels/1/4",
        "updated_at": None,
    }
    assert origin(doc) == "File seed/docs/finance/public/expense-policy.md · updated 2026-11-20"
    assert origin(ticket) == "Ticket FIN-1042 in the ticketing system"
    assert origin(day) == "Messages in the #fin-announcements Discord channel"
    assert origin(thread) == "A thread in the #eng-payments Discord channel"
    assert origin({"source_type": "docs", "title": "T", "link": "", "updated_at": None}) == ""
