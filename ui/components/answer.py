"""One assistant answer with numbered citations. Card M3-08 owns this file.

The answer arrives as markdown that is safe to render as it is (api/app/shared/answer_text.py,
card M3-04): every punctuation mark of its text is escaped, the only unescaped brackets are the
citation markers [n] the answer step checked, and the text holds no backtick at all, so every
run of backticks belongs to code. A marker inside code is code, not a citation.

`link_citations` turns each marker [n] outside code into a link to source n in the sources
panel (anchor `source-n`, components/sources_panel.py), for the numbers the answer's sources
have. Only the latest answer is linked, because the panel shows the latest answer's sources;
earlier answers list their own sources under them (views/chat.py).
"""

import re

import streamlit as st

from components.sources_panel import source_anchor

STATUS_MESSAGES = {
    "no_access": "None of the places that could answer this are open to you.",
    "nothing_found": "Nothing you have access to answers this question.",
}

_BACKTICKS = re.compile(r"`+")
# In text, a bracket the model wrote is escaped (\[ and \]), so an unescaped [n] is a marker.
_MARKER = re.compile(r"\[([0-9]+)\]")


def render_answer(response: dict, link: bool = False) -> None:
    if response["status"] in STATUS_MESSAGES:
        st.info(STATUS_MESSAGES[response["status"]])
        return
    answer = response["answer"]
    if link:
        answer = link_citations(answer, {s["number"] for s in response["sources"]})
    st.markdown(answer)


def link_citations(markdown: str, numbers: set[int]) -> str:
    """`markdown` with each marker [n] outside code, for n in `numbers`, made a link to source n.
    Everything else is left exactly as it was."""

    def link(match: re.Match) -> str:
        if int(match.group(1)) not in numbers:
            return match.group(0)
        number = int(match.group(1))
        return f"[\\[{number}\\]](#{source_anchor(number)})"

    return "".join(
        part if is_code else _MARKER.sub(link, part) for is_code, part in _split_code(markdown)
    )


def _split_code(markdown: str) -> list[tuple[bool, str]]:
    """The markdown as (is_code, part) pieces. A run of n backticks opens code that ends with the
    next run of exactly n: inline code and fenced blocks alike, as the answer step writes them.
    With no such run the rest is code, so nothing in it is ever linked."""
    parts: list[tuple[bool, str]] = []
    pos = 0
    while opening := _BACKTICKS.search(markdown, pos):
        size = len(opening.group())
        closing = next(
            (m for m in _BACKTICKS.finditer(markdown, opening.end()) if len(m.group()) == size),
            None,
        )
        end = closing.end() if closing else len(markdown)
        parts += [(False, markdown[pos : opening.start()]), (True, markdown[opening.start() : end])]
        pos = end
    parts.append((False, markdown[pos:]))
    return parts
