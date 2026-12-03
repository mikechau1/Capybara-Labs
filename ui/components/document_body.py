"""A document's text, laid out for reading in the viewer (components/document_viewer.py).

The API returns each item's stored text, which is plain text (api/app/modules/sources/):

- docs: Markdown reduced to text. Headings are bare lines, lists keep "- " and "1. ", tables
  keep their "| a | b |" rows, and paragraphs are wrapped at about 90 characters.
- tickets: "Status: open. Priority: low. Assignee: Maya Chen. Opened: 2026-11-19." then the
  description.
- discord: one line per message, "[YYYY-MM-DD HH:MM] Name: text".

`blocks` turns that into a few kinds of block, and `render_blocks` draws them: headings,
paragraphs with their line breaks joined, lists, real tables, ticket fields, and one chat
bubble per Discord message.

The text is a document's own words, from any connector, so none of it is ever read as Markdown:
every ASCII punctuation character is escaped (`escape`), which also stops web addresses and
email addresses from turning into links. Tables are drawn as data frames, which show text as
it is. No link, image or HTML in a document can become live.
"""

import re
from dataclasses import dataclass, field

import streamlit as st

_PUNCTUATION = frozenset("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")
_LIST_ITEM = re.compile(r"^(?:[-*+]|\d{1,3}[.)])\s+")
_TABLE_RULE = re.compile(r"^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_MESSAGE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\] ([^:]{1,80}): (.*)$")
_FIELD = re.compile(r"^([A-Z][A-Za-z ]{1,20}): (.+)$")
MAX_HEADING_CHARS = 60


@dataclass
class Block:
    kind: str  # heading, paragraph, list, table, fields, message
    text: str = ""
    items: list[str] = field(default_factory=list)  # list items
    rows: list[list[str]] = field(default_factory=list)  # a table: header first
    fields: list[tuple[str, str]] = field(default_factory=list)  # ticket fields
    name: str = ""  # a message's author
    when: str = ""  # a message's time
    ordered: bool = False


_TICKET_ID = re.compile(r"^[A-Z][A-Z0-9]*-\d+$")
_CHANNEL = re.compile(r"^(#[\w-]+)(:?)")
ORIGIN_ICONS = {
    "docs": ":material/description:",
    "tickets": ":material/confirmation_number:",
    "discord": ":material/forum:",
}


def origin(document: dict) -> str:
    """Where the item lives, in words: its file, its ticket ID or its Discord channel. Shown
    under the title so a document reads as tied to its source even when its link opens
    nothing (a repo path, the mock tickets' placeholder, the saved Discord copy)."""
    kind, title, link = document["source_type"], document["title"], document.get("link") or ""
    where = ""
    if kind == "docs" and link and not link.startswith(("http://", "https://")):
        where = f"File {link}"
    elif kind == "tickets":
        first = title.split(" ", 1)[0]
        ticket = first if _TICKET_ID.match(first) else link.rstrip("/").rsplit("/", 1)[-1]
        where = f"Ticket {ticket} in the ticketing system" if _TICKET_ID.match(ticket) else ""
    elif kind == "discord" and (match := _CHANNEL.match(title)):
        channel, thread = match.groups()
        where = (
            f"A thread in the {channel} Discord channel"
            if thread
            else f"Messages in the {channel} Discord channel"
        )
    if where and (updated := str(document.get("updated_at") or "")[:10]) and kind == "docs":
        where += f" · updated {updated}"
    return where


def escape(text: str) -> str:
    """`text` for st.markdown, shown exactly as written: no formatting, links or HTML."""
    return "".join("\\" + c if c in _PUNCTUATION else c for c in text)


def blocks(source_type: str, title: str, text: str) -> list[Block]:
    if source_type == "discord":
        return _messages(text)
    found = _doc_blocks(text, title, headings=source_type != "tickets")
    if source_type == "tickets" and found and found[0].kind == "paragraph":
        if fields := _fields(found[0].text):
            found[0] = Block("fields", fields=fields)
    return found


def _doc_blocks(text: str, title: str, *, headings: bool = True) -> list[Block]:
    out: list[Block] = []
    for chunk in re.split(r"\n\s*\n", text.strip()):
        lines = [line.rstrip() for line in chunk.splitlines() if line.strip()]
        if not lines:
            continue
        if not out and len(lines) == 1 and lines[0].strip() == title.strip():
            continue  # the title again: the dialog shows it already
        if all(line.lstrip().startswith("|") for line in lines):
            out.append(_table(lines))
        elif _LIST_ITEM.match(lines[0].lstrip()):
            out.append(_list(lines))
        elif headings and len(lines) == 1 and _looks_like_heading(lines[0]):
            out.append(Block("heading", text=lines[0].strip()))
        else:
            out.append(Block("paragraph", text=" ".join(line.strip() for line in lines)))
    return out


def _looks_like_heading(line: str) -> bool:
    line = line.strip()
    if _FIELD.match(line):  # "Reference: CANARY-...": a label and its value
        return False
    return len(line) <= MAX_HEADING_CHARS and not line.endswith((".", ",", ";", ":", "?", "!"))


def _list(lines: list[str]) -> Block:
    items: list[str] = []
    for line in lines:
        stripped = line.strip()
        if _LIST_ITEM.match(stripped) or not items:
            items.append(_LIST_ITEM.sub("", stripped))
        else:  # a wrapped item's next line
            items[-1] += " " + stripped
    ordered = bool(re.match(r"^\d", lines[0].lstrip()))
    return Block("list", items=items, ordered=ordered)


def _table(lines: list[str]) -> Block:
    rows = [
        [cell.strip() for cell in line.strip().strip("|").split("|")]
        for line in lines
        if not _TABLE_RULE.match(line.strip())
    ]
    width = max(len(row) for row in rows)
    rows = [row + [""] * (width - len(row)) for row in rows]
    return Block("table", rows=rows)


def _fields(paragraph: str) -> list[tuple[str, str]]:
    """A ticket's first paragraph as (name, value) pairs, or [] if it isn't only fields."""
    parts = [p.strip() for p in re.split(r"(?<=\.)\s+(?=[A-Z][A-Za-z ]{1,20}: )", paragraph)]
    pairs = []
    for part in parts:
        match = _FIELD.match(part.rstrip("."))
        if not match:
            return []
        pairs.append((match.group(1), match.group(2)))
    return pairs


def _messages(text: str) -> list[Block]:
    out: list[Block] = []
    for line in text.splitlines():
        if match := _MESSAGE.match(line):
            out.append(Block("message", when=match[1], name=match[2], text=match[3]))
        elif out and line.strip():  # a message's next line
            out[-1].text += "\n" + line.strip()
        elif line.strip():
            out.append(Block("paragraph", text=line.strip()))
    return out


def render_blocks(found: list[Block]) -> None:
    for block in found:
        match block.kind:
            case "heading":
                st.markdown(f"#### {escape(block.text)}")
            case "paragraph":
                st.markdown(escape(block.text))
            case "list":
                st.markdown(
                    "\n".join(
                        f"{n}. {escape(item)}" if block.ordered else f"- {escape(item)}"
                        for n, item in enumerate(block.items, start=1)
                    )
                )
            case "table":
                header, *body = block.rows
                columns = _unique(header)
                st.dataframe(
                    [dict(zip(columns, row, strict=True)) for row in body]
                    or [dict.fromkeys(columns, "")],
                    hide_index=True,
                    width="stretch",
                )
            case "fields":
                st.markdown(
                    " · ".join(
                        f"**{escape(name)}:** {escape(value)}" for name, value in block.fields
                    )
                )
            case "message":
                with st.chat_message(block.name or "?"):
                    st.caption(f"{escape(block.name)} · {escape(block.when)}")
                    st.markdown(escape(block.text).replace("\n", "  \n"))


def _unique(header: list[str]) -> list[str]:
    """Column names a data frame accepts: blanks and repeats get a number."""
    seen: dict[str, int] = {}
    out = []
    for i, name in enumerate(header, start=1):
        name = name or f"Column {i}"
        seen[name] = seen.get(name, 0) + 1
        out.append(name if seen[name] == 1 else f"{name} ({seen[name]})")
    return out
