"""Card M4-07: tickets from the mock ticketing system become searchable documents.

The ticketing system is loaded into the test database (schema `ticketing`) by the
`ticket_system` fixture. Tests that change tickets do it through `db`, and read them back with a
connector on that same connection (`on(db)`), so every change is rolled back.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta

import pytest
from sqlalchemy import Connection, select, text
from sqlalchemy.orm import Session

from app.modules.policies.service import scope_for
from app.modules.retrieval.gateway import search
from app.modules.sources import pipeline
from app.modules.sources.connectors.base import ConnectorError
from app.modules.sources.connectors.tickets import (
    CURSOR_OVERLAP,
    DEFAULT_LINK_BASE,
    TicketsConnector,
)
from app.modules.sources.models import Chunk, Document, Source
from app.modules.sources.seed import CANARY, read_inventory, seed
from app.shared.types import Sensitivity, SourceType
from tests import factories as make

TICKET_CANARIES = [c for c in read_inventory() if c.source_type == SourceType.TICKETS]


def on(db: Session):
    """Connect the connector to the test's own transaction, so it sees the test's changes."""

    @contextmanager
    def connect() -> Iterator[Connection]:
        yield db.connection()

    return connect


def tickets(db: Session) -> list[dict]:
    return [dict(r) for r in db.execute(text("SELECT * FROM ticketing.tickets")).mappings()]


def tickets_source(db: Session, team: str = "finance", **kwargs) -> Source:
    src = make.source(db, team, SourceType.TICKETS, name=f"{team}-tickets", **kwargs)
    src.config = {"department": team}
    db.flush()
    return src


def ingest(db: Session, src: Source, connector=None) -> pipeline.IngestReport:
    connector = connector or TicketsConnector(src.config["department"], on(db))
    return pipeline.ingest_source(db, src, connector)


# The seed tickets


def test_both_teams_have_tickets_at_every_sensitivity(db, ticket_system):
    found = {(t["department"], t["sensitivity"]) for t in tickets(db)}
    assert found == {(d, s.value) for d in ("engineering", "finance") for s in Sensitivity}


def test_canaries_sit_only_in_internal_and_restricted_tickets_and_are_all_listed(db, ticket_system):
    planted = {}
    for ticket in tickets(db):
        found = CANARY.findall(f"{ticket['title']} {ticket['body']}")
        if ticket["sensitivity"] == "public":
            assert found == [], ticket["id"]
        assert len(found) <= 1, ticket["id"]
        for canary in found:
            planted[canary] = (ticket["department"], ticket["sensitivity"], ticket["id"])
    listed = {c.canary: (c.department, c.sensitivity.value, c.file) for c in TICKET_CANARIES}
    assert planted == listed


def test_the_seed_registers_a_tickets_source_per_department(db, ticket_system):
    seed(db)
    rows = db.scalars(select(Source).where(Source.source_type == SourceType.TICKETS)).all()
    assert {(s.name, s.department_id, s.config["department"]) for s in rows} == {
        ("engineering-tickets", "engineering", "engineering"),
        ("finance-tickets", "finance", "finance"),
    }


def test_seed_tickets_ingest_with_their_own_labels(db, ticket_system):
    seed(db)
    sources = db.scalars(
        select(Source).where(Source.source_type == SourceType.TICKETS).order_by(Source.name)
    ).all()
    for src in sources:  # the real registration, reading through TICKETS_DATABASE_URL
        report = pipeline.ingest_source(db, src, pipeline.connector_for(src))
        assert (report.added, report.skipped, report.error) == (12, 0, None)

    expected = {t["id"]: (t["department"], t["sensitivity"]) for t in tickets(db)}
    docs = db.scalars(select(Document).where(Document.source_type == SourceType.TICKETS)).all()
    assert {d.external_id: (d.department_id, d.sensitivity.value) for d in docs} == expected

    for canary in TICKET_CANARIES:
        rows = db.execute(
            select(Chunk.department_id, Chunk.source_type, Chunk.sensitivity, Document.external_id)
            .join(Document, Document.id == Chunk.document_id)
            .where(Chunk.text.contains(canary.canary))
        ).all()
        assert rows == [(canary.department, SourceType.TICKETS, canary.sensitivity, canary.file)]


def test_tickets_are_searchable_with_a_citation_to_the_ticket(db, ticket_system):
    from app.modules.auth.dev_users import DEV_USERS

    seed(db)
    for src in db.scalars(select(Source).where(Source.source_type == SourceType.TICKETS)):
        pipeline.ingest_source(db, src, pipeline.connector_for(src))

    query = "written confirmation of the Northwind late-fee waiver"
    [top, *_] = search(db, scope_for(db, DEV_USERS["fin.member"]), query)
    assert top.document_title == (
        "FIN-1049 Get written confirmation of the Northwind late-fee waiver"
    )
    assert top.link == f"{DEFAULT_LINK_BASE}FIN-1049"
    assert (top.pool.department, top.pool.source_type, top.pool.sensitivity) == (
        "finance",
        SourceType.TICKETS,
        Sensitivity.INTERNAL,
    )
    # An engineer can't read Finance's internal tickets, so the ticket never comes back.
    hits = search(db, scope_for(db, DEV_USERS["eng.member"]), query)
    assert "FIN-1049" not in {hit.document_title.split()[0] for hit in hits}


# One ticket, one item


def test_a_ticket_becomes_one_item_with_its_fields_in_the_text(db, ticket_system):
    connector = TicketsConnector("finance", on(db))
    items = {item.external_id: item for item in connector.fetch(None)}
    assert set(items) == {t["id"] for t in tickets(db) if t["department"] == "finance"}
    item = items["FIN-1038"]
    assert item.title == "FIN-1038 Call back Northwind Hosting about the bank change request"
    assert item.text.startswith(
        "Status: closed. Priority: urgent. Assignee: Olivia Grant. Opened: 2026-11-18. "
        "Closed: 2026-11-19.\n\nAn email asking"
    )
    assert item.link == f"{DEFAULT_LINK_BASE}FIN-1038"
    assert item.sensitivity == Sensitivity.RESTRICTED
    assert item.updated_at.utcoffset() is not None
    assert items["FIN-1049"].text.startswith("Status: in progress.")
    assert connector.current_ids() == set(items)


def test_the_link_base_comes_from_the_registration(db, ticket_system):
    connector = TicketsConnector("finance", on(db), link_base="https://tracker.example/t/")
    assert next(iter(connector.fetch(None))).link.startswith("https://tracker.example/t/FIN-")


@pytest.mark.parametrize(
    ("default", "stored"),
    [(None, Sensitivity.RESTRICTED), (Sensitivity.INTERNAL, Sensitivity.INTERNAL)],
)
def test_an_unlabelled_ticket_gets_the_source_default_else_restricted(
    db, ticket_system, default, stored
):
    db.execute(
        text(
            "INSERT INTO ticketing.tickets (id, department, sensitivity, status, priority, title, "
            "created_at, updated_at) VALUES ('FIN-9001', 'finance', NULL, 'open', 'low', "
            "'Unlabelled', now(), now())"
        )
    )
    src = tickets_source(db, default_sensitivity=default)
    ingest(db, src)
    doc = db.scalar(select(Document).where(Document.external_id == "FIN-9001"))
    assert doc.sensitivity == stored


# The cursor


def test_the_cursor_reads_only_tickets_updated_since(db, ticket_system):
    first = TicketsConnector("finance", on(db))
    assert len(list(first.fetch(None))) == 12
    cursor = first.next_cursor()
    assert cursor is not None

    again = TicketsConnector("finance", on(db))
    assert list(again.fetch(cursor)) == []  # every seed ticket is older than the cursor
    assert len(again.current_ids()) == 12  # but every ticket still exists

    db.execute(text("UPDATE ticketing.tickets SET status = 'in_progress' WHERE id = 'FIN-1045'"))
    changed = TicketsConnector("finance", on(db))
    assert [item.external_id for item in changed.fetch(cursor)] == ["FIN-1045"]


def test_the_cursor_reaches_back_past_the_snapshot_start(db, ticket_system):
    connector = TicketsConnector("finance", on(db))
    list(connector.fetch(None))
    started = db.scalar(text("SELECT transaction_timestamp()"))
    # A ticket stamped just before the snapshot but committed after it is read next time.
    stamped = started - CURSOR_OVERLAP + timedelta(seconds=1)
    db.execute(text("ALTER TABLE ticketing.tickets DISABLE TRIGGER tickets_touch_updated_at"))
    db.execute(
        text("UPDATE ticketing.tickets SET updated_at = :t WHERE id = 'FIN-1021'"), {"t": stamped}
    )
    late = TicketsConnector("finance", on(db))
    assert [i.external_id for i in late.fetch(connector.next_cursor())] == ["FIN-1021"]


@pytest.mark.parametrize("cursor", ["not a time", "2026-11-01T00:00:00", "", '{"v": 1}'])
def test_a_cursor_from_elsewhere_means_read_everything(db, ticket_system, cursor):
    assert len(list(TicketsConnector("finance", on(db)).fetch(cursor))) == 12


def test_no_cursor_is_given_out_until_a_fetch_has_finished(db, ticket_system):
    connector = TicketsConnector("finance", on(db))
    assert connector.next_cursor() is None
    items = connector.fetch(None)
    next(items)
    assert connector.next_cursor() is None
    list(items)
    assert connector.next_cursor() is not None


# Through the pipeline


def test_an_edited_ticket_is_re_ingested_and_the_rest_left_alone(db, ticket_system):
    src = tickets_source(db)
    assert ingest(db, src).added == 12
    db.execute(text("UPDATE ticketing.tickets SET body = body || ' Done.' WHERE id = 'FIN-1045'"))
    report = ingest(db, src)
    assert (report.full, report.seen, report.rechunked, report.removed) == (False, 1, 1, 0)


def test_a_deleted_ticket_leaves_search(db, ticket_system):
    src = tickets_source(db)
    ingest(db, src)
    db.execute(text("DELETE FROM ticketing.tickets WHERE id = 'FIN-1047'"))
    assert ingest(db, src).removed == 1
    doc = db.scalar(select(Document).where(Document.external_id == "FIN-1047"))
    assert doc.deleted
    assert db.scalar(select(Chunk.id).where(Chunk.document_id == doc.id)) is None


def test_department_comes_from_the_registration_not_the_ticket(db, ticket_system):
    # An engineering source registered to read the finance team's tickets files them under
    # engineering: the registration decides, as for every connector.
    src = make.source(db, "engineering", SourceType.TICKETS, name="odd-tickets")
    src.config = {"department": "finance"}
    db.flush()
    ingest(db, src)
    found = db.execute(
        select(Document.department_id).where(Document.source_id == src.id).distinct()
    ).scalars()
    assert list(found) == ["engineering"]


# Failures an admin can fix, shown on the Sources page without secrets or ticket text


def test_a_team_with_no_tickets_fails_instead_of_removing_everything(db, ticket_system):
    src = tickets_source(db)
    ingest(db, src)
    src.config = {"department": "fiance"}  # a typo
    db.flush()
    with pytest.raises(ConnectorError, match="no tickets for team 'fiance'"):
        ingest(db, src)
    assert src.last_sync_status == "failed"
    alive = db.scalars(
        select(Document.id).where(Document.source_id == src.id, Document.deleted.is_(False))
    ).all()
    assert len(alive) == 12


@pytest.mark.parametrize("team", ["", "../finance", "Finance", "x" * 51, 7])
def test_a_team_name_that_cant_be_one_is_refused(db, ticket_system, team):
    with pytest.raises(ConnectorError, match="not a ticket system team name"):
        list(TicketsConnector(team, on(db)).fetch(None))


def test_without_a_tickets_database_url_the_run_fails_and_says_why(db, monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("TICKETS_DATABASE_URL", "")
    get_settings.cache_clear()
    src = tickets_source(db)
    with pytest.raises(ConnectorError):
        pipeline.ingest_source(db, src, pipeline.connector_for(src))
    assert src.last_sync_status == "failed"
    assert "TICKETS_DATABASE_URL is not set" in src.last_error


def test_an_unreachable_ticket_system_is_named_without_its_password(db):
    url = "postgresql+psycopg://reader:hunter2-secret@127.0.0.1:1/ticketing"
    connector = TicketsConnector.from_config({"department": "finance"}, database_url=url)
    with pytest.raises(ConnectorError, match="can't connect to the ticket system") as raised:
        list(connector.fetch(None))
    assert "hunter2" not in str(raised.value)


def test_a_missing_ticket_table_says_how_to_load_it(db, ticket_system):
    db.execute(text("DROP SCHEMA ticketing CASCADE"))
    with pytest.raises(ConnectorError, match="no ticketing.tickets table"):
        list(TicketsConnector("finance", on(db)).fetch(None))


def test_the_apps_own_login_cannot_read_the_ticket_system(db, ticket_system):
    # The API's limited role was given nothing in the ticketing schema; only the reader is.
    db.execute(text("SET LOCAL ROLE capybara_app"))
    with pytest.raises(ConnectorError, match="may not read ticketing.tickets") as raised:
        list(TicketsConnector("finance", on(db)).fetch(None))
    assert not re.search(r"CANARY|Northwind", str(raised.value))
