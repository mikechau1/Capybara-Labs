"""The scoring reads answers the way the answer step writes them (card M5-01, #46 review).

`scoring.py` re-implements, with the standard library only, how `app.shared.answer_text`
writes an answer: escapes, word joiners, line-break marks, code and citation markers. This
checks it against the real `to_markdown`, so a change there shows up here instead of as wrong
numbers. Run it with the API's environment: `api/.venv/bin/python -m pytest eval`.
"""

import sys
from pathlib import Path

import pytest
import scoring

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def answer_text():
    sys.path.insert(0, str(ROOT / "api"))
    try:
        from app.shared import answer_text
    finally:
        sys.path.remove(str(ROOT / "api"))
    return answer_text


WORDS = [
    "ops@northwind-hosting.co",
    "flag:PAYMENTS_EXPORT_V03",
    "www.example.com",
    "02:00",
    "412,800",
    "net 30",
    "C:\\Users",
    "a->b",
    "`tick`",
    "[3.14]",
]


def test_every_word_reads_back_as_written(answer_text):
    Segment = answer_text.Segment
    for word in WORDS:
        markdown = answer_text.to_markdown([Segment("text", f"Say {word} now.")])
        assert scoring.mentions(scoring.plain(markdown), (word,)), (word, markdown)


def test_markers_are_the_citations_and_nothing_in_code(answer_text):
    Segment, Cite = answer_text.Segment, answer_text.Cite
    markdown = answer_text.to_markdown(
        [
            Segment("text", "First, C:\\ then "),
            Cite(1),
            Segment("text", " and [3.14], see "),
            Segment("inline_code", "rows[2]"),
            Segment("text", "\nnext line "),
            Cite(2),
            Segment("inline_code", "path\\_name"),
            Segment("code_block", "x = a[4]\ny = `b`", "python"),
            Segment("text", "end"),
        ]
    )
    assert scoring.markers(markdown) == [1, 2]
    text = scoring.plain(markdown)
    for words in ("rows[2]", "x = a[4]", "[3.14]", "next line", "path\\_name"):
        assert words in text, (words, text)
