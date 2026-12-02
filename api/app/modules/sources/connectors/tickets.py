"""Tickets connector: reads the mock ticketing system over SQL. Card M4-07 owns this file.

The ticketing system is a database of its own (`ticketing`, see seed/tickets/README.md),
standing in for the company's ticket tracker. The connector reaches it through
`TICKETS_DATABASE_URL`, as a login that can only read `ticketing.tickets`; that URL holds a
password, so it lives only in the environment, never in a source's config.

Registered with `config = {"department": "finance"}`: the ticket system's team whose tickets
this source reads. Which Capybara department they land in is the source's own department, set
when it was registered, as for every connector. Optional: `"link_base"`, the address a ticket's
ID is appended to for its link.

- One ticket is one document. Its external ID is the ticket ID (`FIN-1042`), its title the ID
  and the ticket's title, and its text a line with status, priority, assignee and dates, then
  the ticket's body.
- Sensitivity is the ticket's own label. An unlabelled ticket has none, so the pipeline uses
  the source's default, else `restricted`.
- The cursor is the ticket system's updated time. A run reads, in one snapshot, the tickets
  updated since the cursor and the IDs of every ticket the team has (for deletions). The next
  cursor is the snapshot's start time less five minutes, so a ticket whose update committed
  just after the snapshot, stamped a little earlier, is still read next time. Re-reading an
  unchanged ticket costs nothing: the pipeline leaves it alone.
- A team with no tickets at all is refused rather than read as empty, so a mistyped team name
  can't remove every ticket the source already has from search.

Ticket metrics (counting queries) are card M4-08, in retrieval/metrics.py.
"""

import math
import re
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Connection, create_engine, make_url, text
from sqlalchemy.exc import ArgumentError, DBAPIError
from sqlalchemy.pool import NullPool

from app.modules.sources.connectors.base import ConnectorError, SourceItem
from app.shared.types import Sensitivity

DEFAULT_LINK_BASE = "https://tickets.capybara-labs.example/browse/"
# A ticket updated in a transaction that began before our snapshot but committed after it is
# stamped earlier than the snapshot; reading this far back catches it on the next run.
CURSOR_OVERLAP = timedelta(minutes=5)
CONNECT_TIMEOUT_SECONDS = 5
TEAM = re.compile(r"^[a-z0-9][a-z0-9-]{0,49}$")

STATUS_LABELS = {
    "open": "open",
    "in_progress": "in progress",
    "resolved": "resolved",
    "closed": "closed",
}

Connect = Callable[[], AbstractContextManager[Connection]]

_TICKETS = text(
    """
    SELECT id, title, body, status, priority, assignee, sensitivity,
           created_at, updated_at, closed_at
    FROM ticketing.tickets
    WHERE department = :team
      AND (CAST(:since AS timestamptz) IS NULL OR updated_at >= CAST(:since AS timestamptz))
    ORDER BY id
    """
)
_IDS = text("SELECT id FROM ticketing.tickets WHERE department = :team")
_SNAPSHOT_START = text("SELECT transaction_timestamp()")


class TicketsConnector:
    def __init__(self, team: str, connect: Connect, link_base: str = DEFAULT_LINK_BASE) -> None:
        # Settings are checked when a run starts, not here, so a bad one is recorded as the
        # source's failed sync on the Sources page.
        self.team = team
        self.link_base = link_base
        self._connect = connect
        self._ids: set[str] | None = None  # every ticket ID, read in the last fetch's snapshot
        self._next: str | None = None

    @classmethod
    def from_config(
        cls, config: dict[str, Any], database_url: str | None = None
    ) -> "TicketsConnector":
        """The connector for a registered source. A missing "department" raises KeyError."""
        team = config["department"]
        if database_url is None:
            from app.config import get_settings

            database_url = get_settings().tickets_database_url
        return cls(team, connect_to(database_url), config.get("link_base", DEFAULT_LINK_BASE))

    def fetch(self, cursor: str | None) -> Iterator[SourceItem]:
        """Yield the team's tickets updated since `cursor` (every ticket if None)."""
        self._ids = None
        self._next = None
        since = _read_cursor(cursor)
        with self._reading() as db:
            started = db.scalar(_SNAPSHOT_START)
            ids = set(db.scalars(_IDS, {"team": self.team}))
            if not ids:
                raise ConnectorError(
                    f"the ticket system has no tickets for team {self.team!r}; check the "
                    "source's department setting"
                )
            rows = db.execute(_TICKETS, {"team": self.team, "since": since}).mappings().all()
        # Read in full first, so no ticket-system transaction stays open while items are embedded.
        for row in rows:
            yield self._item(row)
        self._ids = ids
        self._next = (started - CURSOR_OVERLAP).astimezone(UTC).isoformat()

    def next_cursor(self) -> str | None:
        return self._next  # None until a fetch has run to the end: read everything next time

    def current_ids(self) -> set[str]:
        if self._ids is not None:
            return set(self._ids)
        with self._reading() as db:
            ids = set(db.scalars(_IDS, {"team": self.team}))
        if not ids:
            raise ConnectorError(f"the ticket system has no tickets for team {self.team!r}")
        return ids

    @contextmanager
    def _reading(self) -> Iterator[Connection]:
        if not isinstance(self.team, str) or not TEAM.fullmatch(self.team):
            raise ConnectorError(f"tickets source: {self.team!r} is not a ticket system team name")
        if not isinstance(self.link_base, str):
            raise ConnectorError("tickets source: link_base must be text")
        try:
            with self._connect() as db:
                yield db
        except DBAPIError as exc:
            raise _explain(exc) from None

    def _item(self, row: Any) -> SourceItem:
        label = row["sensitivity"]
        return SourceItem(
            external_id=row["id"],
            title=f"{row['id']} {row['title']}",
            text=ticket_text(row),
            updated_at=row["updated_at"],
            link=f"{self.link_base}{row['id']}",
            sensitivity=Sensitivity(label) if label else None,
        )


def ticket_text(row: Any) -> str:
    """What a reader of the ticket sees: its fields in one line, then its body."""
    fields = [
        f"Status: {STATUS_LABELS.get(row['status'], row['status'])}",
        f"Priority: {row['priority']}",
        f"Assignee: {row['assignee'] or 'nobody'}",
        f"Opened: {row['created_at'].date().isoformat()}",
    ]
    if row["closed_at"] is not None:
        fields.append(f"Closed: {row['closed_at'].date().isoformat()}")
    return ". ".join(fields) + ".\n\n" + (row["body"] or "").strip()


def connect_to(database_url: str, connect_timeout: float = CONNECT_TIMEOUT_SECONDS) -> Connect:
    """Open a read-only, repeatable-read connection to the ticket system for each use, giving up
    on connecting after `connect_timeout` seconds (whole seconds, at least 1)."""

    @contextmanager
    def connect() -> Iterator[Connection]:
        if not database_url:
            raise ConnectorError(
                "TICKETS_DATABASE_URL is not set, so the ticket system can't be reached "
                "(see seed/tickets/README.md)"
            )
        try:
            url = make_url(database_url)
        except ArgumentError:
            raise ConnectorError("TICKETS_DATABASE_URL is not a database URL") from None
        engine = create_engine(
            url,
            poolclass=NullPool,
            connect_args={"connect_timeout": max(1, math.ceil(connect_timeout))},
        )
        try:
            with (
                engine.connect().execution_options(
                    isolation_level="REPEATABLE READ", postgresql_readonly=True
                ) as db,
                db.begin(),
            ):
                yield db
        finally:
            engine.dispose()

    return connect


def _explain(exc: DBAPIError) -> ConnectorError:
    """A message for the Sources page: what went wrong, never a password or ticket text."""
    code = getattr(exc.orig, "sqlstate", None)
    if code == "42P01":  # undefined_table
        return ConnectorError(
            "the ticket system has no ticketing.tickets table; load seed/tickets "
            "(see seed/tickets/README.md)"
        )
    if code == "42501":  # insufficient_privilege
        return ConnectorError("the ticket system's login may not read ticketing.tickets")
    if code and code.startswith("28"):  # invalid authorization
        return ConnectorError("the ticket system refused TICKETS_DATABASE_URL's login")
    if exc.connection_invalidated or code is None or code.startswith("08"):
        return ConnectorError(
            "can't connect to the ticket system: check TICKETS_DATABASE_URL's address, login "
            f"and password ({type(exc.orig).__name__})"
        )
    return ConnectorError(f"the ticket system failed ({type(exc.orig).__name__} {code})")


def _read_cursor(cursor: str | None) -> datetime | None:
    """The updated time to read from, or None (everything) for no cursor or a foreign one."""
    if not cursor:
        return None
    try:
        since = datetime.fromisoformat(cursor)
    except (TypeError, ValueError):
        return None
    return since if since.utcoffset() is not None else None
