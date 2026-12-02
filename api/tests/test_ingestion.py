"""Card M2-04: the ingestion pipeline and its command, run against the test database.

Connectors here are in-memory fakes. Commits inside the pipeline become savepoints of the test's
own transaction (see the `db` fixture), so everything is rolled back afterwards.

"Did this run rewrite a row?" is checked with PostgreSQL's `ctid` (where the row version lives),
because `updated_at` can't tell inside one test: now() is the same for the whole transaction.
"""

import json
import logging
import uuid
from contextlib import nullcontext
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from app.modules.sources import cli, pipeline
from app.modules.sources.chunking import MAX_WORDS, embedding_input
from app.modules.sources.connectors.base import SourceItem
from app.modules.sources.connectors.discord import DiscordConnector, DiscordError
from app.modules.sources.connectors.docs import DocsConnector
from app.modules.sources.models import Chunk, Document, Source
from app.modules.sources.pipeline import IngestError, SourceBusy, UnknownSource
from app.shared.embeddings import MAX_INPUT_TOKENS, FakeEmbedder
from app.shared.logs import JsonFormatter
from app.shared.types import Sensitivity, SourceType
from tests import factories as make

T0 = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
CANARY = "CANARY-TEST-INGEST-OTTER"


def item(
    external_id: str = "doc-1",
    text: str = "Q4 vendor payments are on hold until the bank accepts the new format.",
    *,
    title: str | None = None,
    sensitivity: Sensitivity | None = None,
    updated_at: datetime = T0,
    link: str | None = None,
) -> SourceItem:
    return SourceItem(
        external_id=external_id,
        title=title if title is not None else f"Title of {external_id}",
        text=text,
        updated_at=updated_at,
        link=link if link is not None else f"https://docs.example.com/{external_id}",
        sensitivity=sensitivity,
    )


class FakeConnector:
    """A source held in memory: `items` is what exists right now.

    With `incremental=True` it behaves like a real incremental connector: the cursor is the
    newest `updated_at` it has handed out, and fetch(cursor) yields only newer items.
    """

    def __init__(self, *items: object, incremental: bool = False) -> None:
        self.items: dict[str, object] = {i.external_id: i for i in items}
        self.incremental = incremental
        self.cursors: list[str | None] = []
        self.fail_after: int | None = None
        self.error: Exception = ConnectionError("the source went away")

    def put(self, *items: object) -> None:
        for i in items:
            self.items[i.external_id] = i

    def remove(self, external_id: str) -> None:
        del self.items[external_id]

    def fetch(self, cursor):
        self.cursors.append(cursor)
        for n, current in enumerate(sorted(self.items.values(), key=lambda i: i.external_id)):
            if self.fail_after is not None and n >= self.fail_after:
                raise self.error
            if self.incremental and cursor and current.updated_at.isoformat() <= cursor:
                continue
            yield current

    def next_cursor(self):
        stamps = [i.updated_at for i in self.items.values() if i.updated_at.tzinfo is not None]
        return max(stamps).isoformat() if stamps else None

    def current_ids(self):
        return set(self.items)


def ingest(db: Session, src: Source, connector, **kwargs) -> pipeline.IngestReport:
    return pipeline.ingest_source(db, src, connector, **kwargs)


def documents(db: Session) -> dict[str, Document]:
    rows = db.scalars(select(Document).execution_options(populate_existing=True))
    return {d.external_id: d for d in rows}


def chunks_of(db: Session, external_id: str) -> list[Chunk]:
    return list(
        db.scalars(
            select(Chunk)
            .join(Document, Document.id == Chunk.document_id)
            .where(Document.external_id == external_id)
            .order_by(Chunk.position)
            .execution_options(populate_existing=True)
        )
    )


def snapshot(db: Session) -> tuple[list, list]:
    """Every document and chunk row, with its row version: equal snapshots mean no writes."""
    docs = db.execute(text("SELECT ctid::text, * FROM documents ORDER BY external_id")).all()
    chunk_rows = db.execute(
        text(
            "SELECT ctid::text, id, document_id, position, text, embedding_model,"
            " department_id, source_type, sensitivity FROM chunks ORDER BY document_id, position"
        )
    ).all()
    return docs, chunk_rows


# Running twice


def test_first_run_stores_items_with_the_source_labels(db: Session):
    src = make.source(db, "finance", SourceType.DOCS, default_sensitivity=Sensitivity.INTERNAL)
    report = ingest(db, src, FakeConnector(item("a"), item("b", sensitivity=Sensitivity.PUBLIC)))

    assert (report.added, report.seen, report.full) == (2, 2, True)
    docs = documents(db)
    assert {k: (d.department_id, d.source_type, d.sensitivity) for k, d in docs.items()} == {
        "a": ("finance", SourceType.DOCS, Sensitivity.INTERNAL),
        "b": ("finance", SourceType.DOCS, Sensitivity.PUBLIC),
    }
    assert docs["a"].title == "Title of a"
    assert docs["a"].link == "https://docs.example.com/a"
    assert docs["a"].source_updated_at == T0
    assert docs["a"].deleted is False
    [chunk] = chunks_of(db, "a")
    assert chunk.text == item("a").text
    assert chunk.embedding_model == "fake-v2"
    assert (chunk.department_id, chunk.sensitivity) == ("finance", Sensitivity.INTERNAL)
    expected = FakeEmbedder().embed([embedding_input("Title of a", item("a").text)])[0]
    assert list(chunk.embedding) == pytest.approx(expected)


def test_running_twice_changes_nothing_the_second_time(db: Session):
    src = make.source(db)
    connector = FakeConnector(item("a"), item("b"), item("empty", text=""))
    ingest(db, src, connector)
    before = snapshot(db)

    report = ingest(db, src, connector)  # this connector hands back every item every time

    assert snapshot(db) == before
    assert (report.seen, report.unchanged) == (3, 3)
    assert report.added == report.rechunked == report.updated == report.removed == 0


def test_an_incremental_connector_gets_its_cursor_back_and_nothing_changes(db: Session):
    src = make.source(db)
    connector = FakeConnector(item("a"), item("b", updated_at=T0 + timedelta(hours=1)))
    connector.incremental = True
    first = ingest(db, src, connector)
    before = snapshot(db)

    second = ingest(db, src, connector)

    assert connector.cursors == [None, (T0 + timedelta(hours=1)).isoformat()]
    assert (first.full, second.full) == (True, False)
    assert second.seen == 0 and second.removed == 0
    assert snapshot(db) == before


def test_status_and_cursor_are_stored_after_a_successful_run(db: Session):
    src = make.source(db)
    ingest(db, src, FakeConnector(item("a")))
    db.refresh(src)
    assert src.last_sync_status == "ok"
    assert src.last_sync_at is not None
    assert src.last_error is None
    stored = json.loads(src.sync_cursor)
    assert stored["connector"] == T0.isoformat()
    assert stored["settings"] == {"default_sensitivity": None, "embedding_model": "fake-v2"}


# Deletions


def test_removing_an_item_removes_it_from_search_on_the_next_run(db: Session):
    src = make.source(db)
    connector = FakeConnector(item("keep"), item("gone"))
    ingest(db, src, connector)
    assert chunks_of(db, "gone")

    connector.remove("gone")
    report = ingest(db, src, connector)

    assert report.removed == 1
    assert documents(db)["gone"].deleted is True
    assert chunks_of(db, "gone") == []  # nothing left for retrieval to find
    assert chunks_of(db, "keep") and documents(db)["keep"].deleted is False


def test_an_item_unchanged_since_the_cursor_is_not_mistaken_for_a_deleted_one(db: Session):
    src = make.source(db)
    connector = FakeConnector(item("old"), incremental=True)
    ingest(db, src, connector)
    connector.put(item("new", updated_at=T0 + timedelta(days=1)))

    report = ingest(db, src, connector)  # yields only "new"; "old" is still in current_ids

    assert (report.added, report.removed) == (1, 0)
    assert documents(db)["old"].deleted is False


def test_an_item_that_comes_back_is_restored_and_chunked_again(db: Session):
    src = make.source(db)
    connector = FakeConnector(item("a"))
    ingest(db, src, connector)
    connector.remove("a")
    ingest(db, src, connector)

    connector.put(item("a"))  # same content as before it was deleted
    report = ingest(db, src, connector)

    assert report.rechunked == 1
    assert documents(db)["a"].deleted is False
    assert len(chunks_of(db, "a")) == 1


# Department


def test_an_item_has_no_department_field():
    assert "department" not in {f.name for f in fields(SourceItem)}
    with pytest.raises(TypeError):
        SourceItem("a", "t", "x", T0, "l", department="finance")  # type: ignore[call-arg]
    with pytest.raises(AttributeError):
        item().department = "finance"  # type: ignore[attr-defined]


@dataclass(frozen=True)
class _ItemClaimingADepartment(SourceItem):
    department: str = "finance"


def test_a_connector_cannot_set_the_department(db: Session):
    src = make.source(db, "engineering")
    sneaky = _ItemClaimingADepartment(
        "a", "Finance only", "Department: finance. Owner: Finance.", T0, "l"
    )
    ingest(db, src, FakeConnector(sneaky))

    assert documents(db)["a"].department_id == "engineering"
    assert {c.department_id for c in chunks_of(db, "a")} == {"engineering"}


def test_a_connector_cannot_change_the_department_of_a_stored_item(db: Session):
    src = make.source(db, "engineering")
    connector = FakeConnector(item("a"))
    ingest(db, src, connector)
    make.department(db, "finance")

    connector.put(_ItemClaimingADepartment("a", "Moved?", "Now belongs to finance.", T0, "l", None))
    report = ingest(db, src, connector)

    assert report.rechunked == 1
    assert documents(db)["a"].department_id == "engineering"
    assert {c.department_id for c in chunks_of(db, "a")} == {"engineering"}


# Sensitivity


def test_no_sensitivity_on_a_source_with_no_default_is_stored_as_restricted(db: Session):
    src = make.source(db, default_sensitivity=None)
    ingest(db, src, FakeConnector(item("a", sensitivity=None)))

    assert documents(db)["a"].sensitivity == Sensitivity.RESTRICTED
    assert {c.sensitivity for c in chunks_of(db, "a")} == {Sensitivity.RESTRICTED}


@pytest.mark.parametrize(
    ("own", "default", "stored"),
    [
        (Sensitivity.PUBLIC, Sensitivity.RESTRICTED, Sensitivity.PUBLIC),
        (Sensitivity.RESTRICTED, Sensitivity.PUBLIC, Sensitivity.RESTRICTED),
        (None, Sensitivity.INTERNAL, Sensitivity.INTERNAL),
        (None, None, Sensitivity.RESTRICTED),
    ],
)
def test_sensitivity_is_the_items_own_then_the_source_default_then_restricted(
    db: Session, own, default, stored
):
    src = make.source(db, default_sensitivity=default)
    ingest(db, src, FakeConnector(item("a", sensitivity=own)))
    assert documents(db)["a"].sensitivity == stored


def test_a_sensitivity_given_as_text_is_accepted(db: Session):
    src = make.source(db)
    ingest(db, src, FakeConnector(item("a", sensitivity="internal")))  # type: ignore[arg-type]
    assert documents(db)["a"].sensitivity == Sensitivity.INTERNAL


def test_a_tightened_source_default_reaches_stored_items_despite_the_cursor(db: Session):
    src = make.source(db, default_sensitivity=Sensitivity.PUBLIC)
    connector = FakeConnector(item("a"), item("own", sensitivity=Sensitivity.PUBLIC))
    connector.incremental = True
    ingest(db, src, connector)

    src.default_sensitivity = Sensitivity.RESTRICTED
    db.flush()
    report = ingest(db, src, connector)

    assert report.full is True  # the cursor was ignored, so every item was seen again
    assert (report.updated, report.unchanged) == (1, 1)
    assert documents(db)["a"].sensitivity == Sensitivity.RESTRICTED
    assert {c.sensitivity for c in chunks_of(db, "a")} == {Sensitivity.RESTRICTED}
    assert documents(db)["own"].sensitivity == Sensitivity.PUBLIC  # its own label still wins


def test_an_items_label_change_moves_its_chunks_with_it(db: Session):
    src = make.source(db)
    connector = FakeConnector(item("a", sensitivity=Sensitivity.PUBLIC))
    ingest(db, src, connector)
    chunk_ids = [c.id for c in chunks_of(db, "a")]

    connector.put(item("a", sensitivity=Sensitivity.RESTRICTED))
    report = ingest(db, src, connector)

    assert report.updated == 1
    assert [c.id for c in chunks_of(db, "a")] == chunk_ids  # same chunks, not re-embedded
    assert {c.sensitivity for c in chunks_of(db, "a")} == {Sensitivity.RESTRICTED}


# Content changes


def test_changed_text_replaces_the_chunks(db: Session):
    src = make.source(db)
    connector = FakeConnector(item("a", text="Old text about payments."))
    ingest(db, src, connector)

    connector.put(item("a", text="New text about the bank format."))
    report = ingest(db, src, connector)

    assert report.rechunked == 1
    assert [c.text for c in chunks_of(db, "a")] == ["New text about the bank format."]


def test_a_new_title_is_embedded_again(db: Session):
    src = make.source(db)
    connector = FakeConnector(item("a", title="Old title"))
    ingest(db, src, connector)
    old_ids = {c.id for c in chunks_of(db, "a")}

    connector.put(item("a", title="Vendor payment hold"))
    report = ingest(db, src, connector)

    assert report.rechunked == 1
    [chunk] = chunks_of(db, "a")
    assert chunk.id not in old_ids
    expected = FakeEmbedder().embed([embedding_input("Vendor payment hold", item("a").text)])[0]
    assert list(chunk.embedding) == pytest.approx(expected)


def test_a_new_link_or_date_updates_the_document_but_keeps_its_chunks(db: Session):
    src = make.source(db)
    connector = FakeConnector(item("a"))
    ingest(db, src, connector)
    chunks_before = snapshot(db)[1]

    later = T0 + timedelta(days=2)
    connector.put(item("a", link="https://docs.example.com/moved", updated_at=later))
    report = ingest(db, src, connector)

    assert report.updated == 1
    assert snapshot(db)[1] == chunks_before
    assert documents(db)["a"].link == "https://docs.example.com/moved"
    assert documents(db)["a"].source_updated_at == later


class _OtherEmbedder(FakeEmbedder):
    model_id = "other-model"


def test_a_new_embedder_re_embeds_everything(db: Session):
    src = make.source(db)
    connector = FakeConnector(item("a"), item("b"), incremental=True)
    ingest(db, src, connector)

    report = ingest(db, src, connector, embedder=_OtherEmbedder())

    assert report.full is True and report.rechunked == 2
    assert {c.embedding_model for c in db.scalars(select(Chunk))} == {"other-model"}


def test_full_ignores_the_cursor_but_still_changes_nothing_unchanged(db: Session):
    src = make.source(db)
    connector = FakeConnector(item("a"), incremental=True)
    ingest(db, src, connector)
    before = snapshot(db)

    report = ingest(db, src, connector, full=True)

    assert connector.cursors[-1] is None
    assert (report.full, report.unchanged) == (True, 1)
    assert snapshot(db) == before


def test_blank_text_is_stored_without_chunks(db: Session):
    src = make.source(db)
    ingest(db, src, FakeConnector(item("a", text="  \n ")))
    assert "a" in documents(db)
    assert chunks_of(db, "a") == []


def test_long_text_is_stored_as_several_chunks_that_fit_the_model(db: Session):
    src = make.source(db)
    paragraph = " ".join(f"Payment batch {n} waits for approval." for n in range(30))
    long_text = "\n\n".join([paragraph] * 6)
    ingest(db, src, FakeConnector(item("a", text=long_text, title="Payment batches")))

    stored = chunks_of(db, "a")
    assert len(stored) > 3
    assert [c.position for c in stored] == list(range(len(stored)))
    count = FakeEmbedder().count_tokens
    for c in stored:
        assert len(c.text.split()) <= MAX_WORDS
        assert count(embedding_input("Payment batches", c.text)) <= MAX_INPUT_TOKENS
    assert " ".join(c.text for c in stored).split() == long_text.split()


def test_text_the_database_cannot_hold_is_cleaned(db: Session):
    src = make.source(db)
    ingest(db, src, FakeConnector(item("a", text="before\x00after \ud800", title="  A \n title ")))
    assert [c.text for c in chunks_of(db, "a")] == ["beforeafter ?"]
    assert documents(db)["a"].title == "A title"


def test_a_blank_title_falls_back_to_the_external_id(db: Session):
    src = make.source(db)
    ingest(db, src, FakeConnector(item("finance/q4.md", title="   ")))
    assert documents(db)["finance/q4.md"].title == "finance/q4.md"


# Bad input and failures


def test_malformed_items_are_skipped_and_the_rest_are_ingested(db: Session):
    src = make.source(db)
    bad = [
        item(" "),
        item("x" * 501),
        item("nul\x00id"),
        item("naive", updated_at=datetime(2026, 11, 1, 9, 0)),
        item("label", sensitivity="secret"),  # type: ignore[arg-type]
        SourceItem("no-text", "t", None, T0, "l"),  # type: ignore[arg-type]
    ]
    connector = FakeConnector(item("good"))
    connector.items.update({f"bad-{n}": b for n, b in enumerate(bad)})

    report = ingest(db, src, connector)

    assert (report.added, report.skipped) == (1, len(bad))
    assert set(documents(db)) == {"good"}
    assert src.last_sync_status == "ok"


def test_the_same_external_id_twice_in_one_run_keeps_the_first(db: Session):
    src = make.source(db)

    class Twice(FakeConnector):
        def fetch(self, cursor):
            yield item("a", text="first copy")
            yield item("a", text="second copy")

    report = ingest(db, src, Twice(item("a")))

    assert (report.added, report.skipped) == (1, 1)
    assert [c.text for c in chunks_of(db, "a")] == ["first copy"]


def test_a_connector_that_yields_something_else_fails_the_run(db: Session):
    src = make.source(db)
    connector = FakeConnector(item("a"))
    connector.items["dict"] = type("Fake", (), {"external_id": "dict", "updated_at": T0})()

    with pytest.raises(IngestError, match="not a SourceItem"):
        ingest(db, src, connector)
    assert src.last_sync_status == "failed"


def test_a_failed_run_keeps_what_it_finished_and_the_old_cursor(db: Session):
    src = make.source(db)
    connector = FakeConnector(item("a"), incremental=True)
    ingest(db, src, connector)
    cursor_before = src.sync_cursor

    connector.put(item("b", updated_at=T0 + timedelta(days=1)))
    connector.put(item("c", updated_at=T0 + timedelta(days=1)))
    connector.fail_after = 2  # dies after handing out "a" (skipped: unchanged) and "b"
    with pytest.raises(ConnectionError):
        ingest(db, src, connector)

    db.refresh(src)
    assert src.last_sync_status == "failed"
    assert src.last_error == "ConnectionError (details in the ingest logs)"
    assert src.sync_cursor == cursor_before
    assert set(documents(db)) == {"a", "b"}  # "b" was committed before the failure

    connector.fail_after = None
    report = ingest(db, src, connector)
    assert (report.added, report.unchanged) == (1, 1)  # "c" added; "b" not added twice
    assert src.last_sync_status == "ok"


def test_a_failure_never_stores_or_logs_document_text(db: Session, caplog):
    src = make.source(db)
    connector = FakeConnector(item("a", text=f"Secret plan {CANARY}"), item("b"))
    connector.fail_after = 1
    # A connector's own error may quote the content it choked on.
    connector.error = ValueError(f"could not parse line: 'Secret plan {CANARY}'")

    with caplog.at_level(logging.INFO, logger="app"), pytest.raises(ValueError):
        ingest(db, src, connector)

    db.refresh(src)
    assert src.last_error == "ValueError (details in the ingest logs)"
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == [
        "ingest failed"
    ]
    for record in caplog.records:  # every field of every log line, as it is written out
        assert CANARY not in JsonFormatter().format(record)
        assert not record.exc_info  # tracebacks are logged only at DEBUG level


def test_a_bad_cursor_from_the_connector_fails_the_run(db: Session):
    src = make.source(db)

    class BadCursor(FakeConnector):
        def next_cursor(self):
            return 12345

    with pytest.raises(IngestError, match="next_cursor"):
        ingest(db, src, BadCursor(item("a")))


def test_a_source_already_being_ingested_is_refused(db: Session, db_engine: Engine):
    src = make.source(db)
    with db_engine.connect() as other:
        other.execute(text("SELECT pg_advisory_lock(:k)"), {"k": pipeline._lock_key(src.id)})
        try:
            with pytest.raises(SourceBusy):
                ingest(db, src, FakeConnector(item("a")))
        finally:
            other.execute(text("SELECT pg_advisory_unlock_all()"))
    assert documents(db) == {}
    report = ingest(db, src, FakeConnector(item("a")))  # the lock is free again
    assert report.added == 1


def test_ingest_source_needs_a_session_on_one_connection(db_engine: Engine):
    with Session(bind=db_engine) as session, pytest.raises(TypeError, match="Connection"):
        pipeline.ingest_source(session, Source(id=uuid.uuid4(), name="x"), FakeConnector())


# Connectors from source registrations


def test_connectors_are_built_from_the_source_config(db: Session):
    docs = make.source(db, source_type=SourceType.DOCS)
    docs.config = {"folder": "seed/docs/engineering"}
    connector = pipeline.connector_for(docs)
    assert isinstance(connector, DocsConnector) and connector.folder == "seed/docs/engineering"

    discord = make.source(db, source_type=SourceType.DISCORD)
    discord.config = {
        "guild_id": "1",
        "channels": {"123": {"sensitivity": "internal"}, "456": {}},
        "replay": "seed/discord/demo-server.json",
    }
    built = pipeline.connector_for(discord)
    assert isinstance(built, DiscordConnector)
    assert built.guild_id == "1"
    assert {k: r.sensitivity for k, r in built.channels.items()} == {
        "123": Sensitivity.INTERNAL,
        "456": None,
    }


def test_a_source_missing_its_config_fails_with_a_clear_message(db: Session):
    src = make.source(db, source_type=SourceType.DOCS, name="eng-docs")
    with pytest.raises(IngestError, match="'eng-docs' has no 'folder'"):
        pipeline.connector_for(src)


# run_ingest, run_all and the command


@pytest.fixture
def wired(db: Session, monkeypatch):
    """Point the command at the test session, with a fake connector per source name."""
    connectors: dict[str, FakeConnector] = {}

    def connector_for(source: Source):
        if source.name not in connectors:
            raise IngestError(f"source {source.name!r} has no 'folder' in its config")
        return connectors[source.name]

    monkeypatch.setattr(pipeline, "open_session", lambda: nullcontext(db))
    monkeypatch.setattr(pipeline, "connector_for", connector_for)
    monkeypatch.setattr(cli, "configure_logging", lambda level: None)
    return connectors


def test_run_ingest_runs_one_source_by_name(db: Session, wired):
    make.source(db, name="eng-docs")
    wired["eng-docs"] = FakeConnector(item("a"))
    assert pipeline.run_ingest("eng-docs").added == 1


def test_run_ingest_names_the_registered_sources_when_one_is_unknown(db: Session, wired):
    make.source(db, name="eng-docs")
    with pytest.raises(UnknownSource, match=r"'nope'.*registered: eng-docs"):
        pipeline.run_ingest("nope")


def test_a_source_whose_connector_cannot_be_built_is_marked_failed(db: Session, wired):
    src = make.source(db, name="broken")
    with pytest.raises(IngestError):
        pipeline.run_ingest("broken")
    db.refresh(src)
    assert (src.last_sync_status, src.last_error) == (
        "failed",
        "source 'broken' has no 'folder' in its config",
    )


@pytest.mark.parametrize(
    ("error", "shown"),
    [
        (DiscordError("replay file 'x.json' must be inside the repo"), "replay file 'x.json'"),
        (ValueError("text from a document"), "ValueError (details in the ingest logs)"),
    ],
)
def test_any_failure_to_build_a_connector_marks_the_source_failed(
    db: Session, monkeypatch, error, shown
):
    # Not only IngestError: the Discord connector's config errors are ConnectorErrors, and the
    # Sources page (card M4-10) must still show the source as failed.
    src = make.source(db, name="broken")

    def connector_for(source):
        raise error

    monkeypatch.setattr(pipeline, "open_session", lambda: nullcontext(db))
    monkeypatch.setattr(pipeline, "connector_for", connector_for)
    with pytest.raises(type(error)):
        pipeline.run_ingest("broken")
    db.refresh(src)
    assert src.last_sync_status == "failed"
    assert src.last_error.startswith(shown)
    assert "text from a document" not in src.last_error


def test_run_all_carries_on_after_a_failing_source(db: Session, wired):
    make.source(db, name="a-broken")
    make.source(db, name="b-docs")
    wired["b-docs"] = FakeConnector(item("x"))

    reports = pipeline.run_all()

    assert [(r.source, r.ok) for r in reports] == [("a-broken", False), ("b-docs", True)]
    assert reports[1].added == 1


def test_run_all_skips_a_source_already_being_synced(db: Session, db_engine: Engine, wired, capsys):
    # A "Sync now" (card M4-10) still running when the scheduler comes round: skipped, not failed.
    busy = make.source(db, name="a-busy")
    make.source(db, name="b-docs")
    wired["a-busy"] = FakeConnector(item("x"))
    wired["b-docs"] = FakeConnector(item("y"))
    with db_engine.connect() as other:
        other.execute(text("SELECT pg_advisory_lock(:k)"), {"k": pipeline._lock_key(busy.id)})
        try:
            reports = pipeline.run_all()
            assert cli.main(["--all"]) == 0
        finally:
            other.execute(text("SELECT pg_advisory_unlock_all()"))

    assert [(r.source, r.ok, r.busy) for r in reports] == [
        ("a-busy", True, True),
        ("b-docs", True, False),
    ]
    assert reports[0].summary() == "a-busy: skipped, it is already being synced"
    assert "a-busy: skipped" in capsys.readouterr().out
    db.refresh(busy)
    assert busy.last_sync_status == "never"  # the skipped run touched nothing


def test_ingesting_now_reads_the_source_locks(db: Session, db_engine: Engine):
    running, idle = make.source(db), make.source(db)
    assert pipeline.ingesting_now(db, [running.id, idle.id]) == set()
    with db_engine.connect() as other:
        other.execute(text("SELECT pg_advisory_lock(:k)"), {"k": pipeline._lock_key(running.id)})
        try:
            assert pipeline.ingesting_now(db, [running.id, idle.id]) == {running.id}
        finally:
            other.execute(text("SELECT pg_advisory_unlock_all()"))
    assert pipeline.ingesting_now(db, [running.id, idle.id]) == set()


def test_the_command_prints_a_line_per_source_and_exits_1_on_any_failure(db, wired, capsys):
    make.source(db, name="a-broken")
    make.source(db, name="b-docs")
    wired["b-docs"] = FakeConnector(item("x"))

    assert cli.main(["--all"]) == 1
    out, err = capsys.readouterr()
    assert "b-docs: full run, 1 items seen: 1 added" in out
    assert "a-broken: failed: source 'a-broken' has no 'folder' in its config" in err

    assert cli.main(["--source", "b-docs"]) == 0
    assert "b-docs: incremental run, 1 items seen: 0 added" in capsys.readouterr().out


def test_the_command_reports_an_unknown_source(db, wired, capsys):
    assert cli.main(["--source", "nope"]) == 1
    assert "nope: failed: no source named 'nope'" in capsys.readouterr().err


def test_the_command_with_no_sources_says_how_to_add_them(db, wired, capsys):
    assert cli.main(["--all"]) == 0
    assert "python -m app.modules.sources.seed" in capsys.readouterr().out


def test_the_command_needs_a_source_or_all():
    with pytest.raises(SystemExit):
        cli.main([])
