"""The contract every connector follows. Card M2-04 owns this file.

A connector reads one kind of source (a docs folder, the ticket system, Discord) and turns what
it finds into `SourceItem`s. It knows nothing about departments, chunks, embeddings or the
database: the ingestion pipeline (pipeline.py) does all of that, the same way for every source.

The pipeline calls a connector in this order, once per run:

    for item in connector.fetch(cursor):   # cursor: what next_cursor() returned last time
        ...
    connector.current_ids()                # everything that still exists, to find deletions
    connector.next_cursor()                # stored only if the whole run succeeded

Rules for connector authors:
- An item has no department, on purpose. Department always comes from how the source was
  registered, never from the item or its text, so a connector cannot put data in the wrong
  department even by mistake.
- Set `sensitivity` only when the item itself carries a label (front matter, a ticket field).
  Leave it None otherwise: the pipeline then uses the source's default, and if the source has
  none, `restricted`. Never guess a label from what the text says.
- `external_id` must be stable and unique within the source: the same item gets the same ID on
  every run (a file path relative to the folder, a ticket number). At most 500 characters.
- `text` is plain text: convert Markdown, PDF or HTML first. Blank text is allowed (the item is
  stored but has nothing to search).
- `updated_at` must be timezone-aware.
- `fetch(None)` yields every item. `fetch(cursor)` may yield only items changed since that
  cursor; yielding everything every time is also correct, just slower.
- `next_cursor()` must not skip changes made while `fetch` was running: record the high-water
  mark when fetching starts, not when it ends.
- `current_ids()` must list every item that still exists, including ones `fetch` skipped as
  unchanged. Anything missing from it is marked deleted and removed from search. If the source
  can't be read (folder missing, API down), raise: never return an empty or partial set.
- Raise `ConnectorError` for problems an admin can fix (a missing folder, a refused token):
  its message is shown on the Sources page, so it must never quote document text. Any other
  exception is shown only by its type.
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from app.shared.types import Sensitivity


class ConnectorError(Exception):
    """A connector can't read its source, for a reason that is safe to show to admins.

    The message must name the problem (a folder, a channel ID, a status code) and never quote
    document text: it is stored as the source's last error (card M4-10)."""


@dataclass(frozen=True)
class SourceItem:
    """One item from a source, normalized. There is deliberately no department field."""

    external_id: str
    title: str
    text: str
    updated_at: datetime
    link: str
    sensitivity: Sensitivity | None = None  # None: use the source default, else restricted


class Connector(Protocol):
    def fetch(self, cursor: str | None) -> Iterator[SourceItem]:
        """Yield items changed since `cursor` (None means everything)."""
        ...

    def next_cursor(self) -> str | None:
        """Cursor to store after a successful run. None means "fetch everything next time"."""
        ...

    def current_ids(self) -> set[str]:
        """Every external ID that still exists, so the pipeline can remove deleted items."""
        ...
