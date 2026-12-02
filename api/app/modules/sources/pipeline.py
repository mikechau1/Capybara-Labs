"""Shared ingestion pipeline. Card M2-04 owns this file.

Every connector feeds this one pipeline, so labels, chunks and deletions are handled the same
way for every source:

    python -m app.modules.sources.cli --source finance-docs
    python -m app.modules.sources.cli --all

One run of one source (`ingest_source`):
1. Take the source's lock. A second run of the same source at the same time is refused, so a
   scheduled run and a "Sync now" click (card M4-10) can't interleave.
2. Ask the connector for items changed since the stored cursor.
3. For each item: work out its labels, then insert it, update it, or leave it alone.
   - Department and source type always come from the source registration. A connector has
     no way to set them (`SourceItem` has no such field).
   - Sensitivity is the item's own label, else the source's default, else `restricted`. It is
     worked out again on every run, so a tightened default reaches existing documents too.
   - The text is chunked and embedded only when something that affects the vectors changed:
     the content hash, the title (it is embedded with every chunk), the embedder, or the item
     coming back after being deleted. Otherwise its chunks are left exactly as they are.
   Each item is committed on its own, so a run that fails halfway keeps what it finished.
4. Mark deleted every stored document the connector no longer lists. The database's triggers
   (migration 0002) remove their chunks in the same statement, so they leave search at once.
5. Store the connector's new cursor and the sync status. On failure the old cursor is kept and
   the next run starts from the same place; nothing is ingested twice, because unchanged items
   are left alone.

The stored cursor also records the source's default sensitivity and the embedder's model_id.
If either has changed since the last run, the cursor is ignored and everything is fetched again,
so every document gets the new label or new vectors. `--full` forces the same.

Nothing here logs or stores document text: only IDs, counts and error types.
"""

import hashlib
import json
import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import Connection, delete, func, insert, select, text, update
from sqlalchemy.orm import Session

from app.db import get_engine
from app.modules.sources import chunking
from app.modules.sources.connectors.base import Connector, ConnectorError, SourceItem
from app.modules.sources.models import (
    Chunk,
    Document,
    Source,
    keep_chunk_maintenance,
    stop_chunk_maintenance,
)
from app.shared.embeddings import Embedder, get_embedder
from app.shared.types import Sensitivity, SourceType

log = logging.getLogger(__name__)

MAX_EXTERNAL_ID = 500  # documents.external_id is String(500)
_CURSOR_VERSION = 1
_MAX_ERROR = 300


class IngestError(Exception):
    """A run failed for a reason that is safe to show: the message holds no document text."""


class UnknownSource(IngestError):
    pass


class SourceBusy(IngestError):
    pass


class _SkipItem(Exception):
    """One item is malformed; it is skipped and the run goes on."""


@dataclass
class IngestReport:
    source: str
    full: bool = False  # True if everything was fetched, not just changes since the cursor
    seen: int = 0
    added: int = 0
    rechunked: int = 0  # text, title or embedder changed, or the item came back: new chunks
    updated: int = 0  # only labels, link or dates changed; chunks kept
    unchanged: int = 0
    removed: int = 0
    skipped: int = 0
    error: str | None = None  # set when the run failed (run_all reports instead of raising)
    busy: bool = False  # run_all only: another run of this source was going, so it was left alone

    @property
    def ok(self) -> bool:
        return self.error is None

    def summary(self) -> str:
        if self.error:
            return f"{self.source}: failed: {self.error}"
        if self.busy:
            return f"{self.source}: skipped, it is already being synced"
        kind = "full" if self.full else "incremental"
        return (
            f"{self.source}: {kind} run, {self.seen} items seen: {self.added} added, "
            f"{self.rechunked} re-chunked, {self.updated} updated, {self.unchanged} unchanged, "
            f"{self.removed} removed, {self.skipped} skipped"
        )


def derive_sensitivity(item: Sensitivity | None, source_default: Sensitivity | None) -> Sensitivity:
    """The item's own label, else the source's default, else restricted."""
    return item or source_default or Sensitivity.RESTRICTED


# Running a source


def connector_for(source: Source) -> Connector:
    """Build the connector for a registered source from its `config`."""
    # Imported here so a connector's own imports (PDF readers, HTTP clients) load only when used.
    from app.modules.sources.connectors.discord import DiscordConnector
    from app.modules.sources.connectors.docs import DocsConnector
    from app.modules.sources.connectors.tickets import TicketsConnector

    config = dict(source.config or {})
    try:
        if source.source_type == SourceType.DOCS:
            return DocsConnector(folder=config["folder"])
        if source.source_type == SourceType.TICKETS:
            return TicketsConnector.from_config(config)
        if source.source_type == SourceType.DISCORD:
            return DiscordConnector.from_config(config)
    except KeyError as missing:
        raise IngestError(
            f"source {source.name!r} has no {missing.args[0]!r} in its config"
        ) from None
    raise IngestError(f"no connector for source type {source.source_type!r}")


def run_ingest(source_name: str, *, full: bool = False) -> IngestReport:
    """Ingest one registered source by name. Raises IngestError (or the cause) on failure."""
    with open_session() as db:
        source = db.scalar(select(Source).where(Source.name == source_name))
        if source is None:
            names = ", ".join(db.scalars(select(Source.name).order_by(Source.name))) or "none"
            raise UnknownSource(f"no source named {source_name!r} (registered: {names})")
        try:
            connector = connector_for(source)
        except Exception as exc:
            # Any reason counts (a bad config, a Discord replay file that's missing): the
            # Sources page must show the source as failed, with a message safe to show.
            _set_status(db, source, "failed", error=safe_error(exc))
            db.commit()
            raise
        return ingest_source(db, source, connector, full=full)


def run_all(*, full: bool = False) -> list[IngestReport]:
    """Ingest every registered source, in name order. One failing source doesn't stop the rest.

    A source that is already being ingested (a "Sync now" still going when the scheduler comes
    round) is skipped, not failed: it is being brought up to date anyway.
    """
    with open_session() as db:
        names = list(db.scalars(select(Source.name).order_by(Source.name)))
    reports = []
    for name in names:
        try:
            reports.append(run_ingest(name, full=full))
        except SourceBusy:
            reports.append(IngestReport(source=name, busy=True))
        except Exception as exc:  # noqa: BLE001 - reported per source; the others still run
            reports.append(IngestReport(source=name, error=safe_error(exc)))
    return reports


@contextmanager
def open_session() -> Iterator[Session]:
    """A session pinned to one connection for the whole run: the source's lock lives on it."""
    with get_engine().connect() as connection, Session(bind=connection) as db:
        yield db


def ingest_source(
    db: Session,
    source: Source,
    connector: Connector,
    embedder: Embedder | None = None,
    *,
    full: bool = False,
) -> IngestReport:
    """Run one source through the pipeline (see the module docstring). Commits as it goes.

    `db` must be bound to a single Connection (see `open_session`): the source's lock is held on
    the connection across the run's many commits.
    """
    if not isinstance(db.get_bind(), Connection):
        raise TypeError("ingest_source needs a Session bound to a Connection; use open_session()")
    embedder = embedder or get_embedder()
    report = IngestReport(source=source.name)
    lock_key = _lock_key(source.id)
    if not db.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": lock_key}):
        raise SourceBusy(f"source {source.name!r} is already being ingested")
    # Under row-level security (card ST-01) the API's role sees no chunks otherwise: every
    # stored document would look unchunked, and re-chunking it would fail on the
    # (document_id, position) constraint. On for every commit of the run, off after it.
    try:
        keep_chunk_maintenance(db)
        settings = _cursor_settings(source, embedder)
        cursor = None if full else _read_cursor(source.sync_cursor, settings)
        report.full = cursor is None
        _set_status(db, source, "running")
        db.commit()
        try:
            _run(db, source, connector, embedder, cursor, settings, report)
        except Exception as exc:
            db.rollback()
            report.error = safe_error(exc)
            _set_status(db, source, "failed", error=report.error)
            db.commit()
            log.error(
                "ingest failed",
                extra={"source": source.name, "error_type": type(exc).__name__},
                # Full tracebacks only at DEBUG: a connector's error message may quote content.
                exc_info=log.isEnabledFor(logging.DEBUG),
            )
            raise
        log.info("ingest finished", extra={"source": source.name, **_counts(report)})
        return report
    finally:
        try:
            db.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": lock_key})
            db.commit()
        except Exception:  # noqa: BLE001 - don't hide the run's own error; a lost connection
            # releases the lock anyway.
            log.warning("could not release the source lock", extra={"source": report.source})
        # After the commit above, so no transaction of this session still has maintenance on.
        stop_chunk_maintenance(db)


def _run(
    db: Session,
    source: Source,
    connector: Connector,
    embedder: Embedder,
    cursor: str | None,
    settings: dict,
    report: IngestReport,
) -> None:
    stored = _stored_documents(db, source.id)
    seen: set[str] = set()
    for item in connector.fetch(cursor):
        report.seen += 1
        try:
            outcome = _ingest_item(db, source, item, stored, seen, embedder)
        except _SkipItem as reason:  # raised before anything is written for the item
            report.skipped += 1
            external_id = getattr(item, "external_id", None)
            log.warning(
                "item skipped",
                extra={
                    "source": source.name,
                    "external_id": external_id[:200] if isinstance(external_id, str) else None,
                    "reason": str(reason),
                },
            )
            continue
        setattr(report, outcome, getattr(report, outcome) + 1)
        db.commit()

    present = _current_ids(connector) | seen
    gone = [doc.id for ext, doc in stored.items() if not doc.deleted and ext not in present]
    if gone:
        live = sum(1 for doc in stored.values() if not doc.deleted)
        if len(gone) == live:
            log.warning("removing every document of the source", extra={"source": source.name})
        # The documents_delete_chunks trigger deletes their chunks in this same statement.
        db.execute(update(Document).where(Document.id.in_(gone)).values(deleted=True))
    report.removed = len(gone)

    source.sync_cursor = _write_cursor(connector.next_cursor(), settings)
    _set_status(db, source, "ok")
    db.commit()


# One item


@dataclass
class _Stored:
    id: uuid.UUID
    title: str
    link: str
    sensitivity: Sensitivity
    content_hash: str
    source_updated_at: datetime | None
    deleted: bool
    chunk_models: frozenset[str]


@dataclass(frozen=True)
class _CleanItem:
    external_id: str
    title: str
    text: str
    link: str
    updated_at: datetime
    sensitivity: Sensitivity | None


def _ingest_item(
    db: Session,
    source: Source,
    item: object,
    stored: dict[str, _Stored],
    seen: set[str],
    embedder: Embedder,
) -> str:
    """Insert, update or leave one item. Returns the report field to count it under."""
    clean = _clean(item)
    if clean.external_id in seen:
        raise _SkipItem("the connector sent this external_id twice in one run")
    seen.add(clean.external_id)

    sensitivity = derive_sensitivity(clean.sensitivity, source.default_sensitivity)
    content_hash = hashlib.sha256(clean.text.encode()).hexdigest()
    columns = {
        "title": clean.title,
        "link": clean.link,
        "sensitivity": sensitivity,
        "content_hash": content_hash,
        "source_updated_at": clean.updated_at,
        "deleted": False,
    }

    old = stored.get(clean.external_id)
    if old is None:
        # Embed before writing, so the slow part holds no locks.
        chunks = _chunks(clean, embedder)
        document_id = db.scalar(
            insert(Document)
            .values(
                source_id=source.id,
                # Labels from the source registration, never from the item.
                department_id=source.department_id,
                source_type=source.source_type,
                external_id=clean.external_id,
                **columns,
            )
            .returning(Document.id)
        )
        _insert_chunks(db, document_id, source, sensitivity, chunks, embedder.model_id)
        return "added"

    expected_models = frozenset({embedder.model_id}) if clean.text.strip() else frozenset()
    rechunk = (
        old.deleted
        or old.content_hash != content_hash
        or old.title != clean.title
        or old.chunk_models != expected_models
    )
    changed = {name: value for name, value in columns.items() if getattr(old, name) != value}
    if not rechunk and not changed:
        return "unchanged"

    chunks = _chunks(clean, embedder) if rechunk else []
    # Lock the document before touching its chunks (see the rules in models.py). The UPDATE
    # also carries a new sensitivity down to the chunks (ON UPDATE CASCADE).
    db.execute(select(Document.id).where(Document.id == old.id).with_for_update(key_share=True))
    if changed:
        db.execute(update(Document).where(Document.id == old.id).values(**changed))
    if rechunk:
        db.execute(delete(Chunk).where(Chunk.document_id == old.id))
        _insert_chunks(db, old.id, source, sensitivity, chunks, embedder.model_id)
    return "rechunked" if rechunk else "updated"


def _clean(item: object) -> _CleanItem:
    """Check one item and make its strings safe to store. Malformed items raise _SkipItem."""
    if not isinstance(item, SourceItem):
        # A programming error in the connector, not bad data: fail the run.
        raise IngestError(f"connector yielded {type(item).__name__}, not a SourceItem")
    for name in ("external_id", "title", "text", "link"):
        if not isinstance(getattr(item, name), str):
            raise _SkipItem(f"{name} is not a string")
    external_id = item.external_id
    if not external_id.strip():
        raise _SkipItem("external_id is blank")
    if len(external_id) > MAX_EXTERNAL_ID:
        raise _SkipItem(f"external_id is longer than {MAX_EXTERNAL_ID} characters")
    if external_id != _safe_text(external_id):
        raise _SkipItem("external_id contains characters the database can't store")
    if not isinstance(item.updated_at, datetime) or item.updated_at.utcoffset() is None:
        raise _SkipItem("updated_at is not a timezone-aware datetime")
    sensitivity = item.sensitivity
    if sensitivity is not None:
        try:
            sensitivity = Sensitivity(sensitivity)
        except ValueError:
            raise _SkipItem("sensitivity is not public, internal or restricted") from None
    title = " ".join(_safe_text(item.title).split()) or external_id
    return _CleanItem(
        external_id=external_id,
        title=title,
        text=_safe_text(item.text),
        link=_safe_text(item.link).strip(),
        updated_at=item.updated_at.astimezone(UTC),
        sensitivity=sensitivity,
    )


def _safe_text(value: str) -> str:
    """Drop what PostgreSQL text can't hold: NUL characters and unpaired surrogates."""
    return value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def _chunks(item: _CleanItem, embedder: Embedder) -> list[tuple[str, list[float]]]:
    """The item's chunks with their vectors. Each vector embeds the title plus the chunk."""
    prefix, pieces = chunking.chunk_document(item.title, item.text, embedder.count_tokens)
    if not pieces:
        return []
    vectors = embedder.embed([chunking.embedding_input(prefix, piece) for piece in pieces])
    return list(zip(pieces, vectors, strict=True))


def _insert_chunks(
    db: Session,
    document_id: uuid.UUID,
    source: Source,
    sensitivity: Sensitivity,
    chunks: list[tuple[str, list[float]]],
    model_id: str,
) -> None:
    if not chunks:
        return
    db.execute(
        insert(Chunk),
        [
            {
                "document_id": document_id,
                "position": position,
                "text": chunk_text,
                "embedding": vector,
                "embedding_model": model_id,
                # Copied from the document; the composite foreign key refuses any mismatch.
                "department_id": source.department_id,
                "source_type": source.source_type,
                "sensitivity": sensitivity,
            }
            for position, (chunk_text, vector) in enumerate(chunks)
        ],
    )


def _stored_documents(db: Session, source_id: uuid.UUID) -> dict[str, _Stored]:
    models = (
        select(Chunk.document_id, func.array_agg(Chunk.embedding_model.distinct()).label("models"))
        .group_by(Chunk.document_id)
        .subquery()
    )
    rows = db.execute(
        select(Document, models.c.models)
        .outerjoin(models, models.c.document_id == Document.id)
        .where(Document.source_id == source_id)
    )
    return {
        doc.external_id: _Stored(
            id=doc.id,
            title=doc.title,
            link=doc.link,
            sensitivity=doc.sensitivity,
            content_hash=doc.content_hash,
            source_updated_at=doc.source_updated_at,
            deleted=doc.deleted,
            chunk_models=frozenset(chunk_models or ()),
        )
        for doc, chunk_models in rows
    }


def _current_ids(connector: Connector) -> set[str]:
    ids = connector.current_ids()
    if isinstance(ids, str) or not all(isinstance(i, str) for i in ids):
        raise IngestError("connector.current_ids() must return a set of strings")
    return set(ids)


# Cursor, status and errors


def _cursor_settings(source: Source, embedder: Embedder) -> dict:
    """What, besides the connector's own cursor, decides whether a full run is needed."""
    default = source.default_sensitivity
    return {
        "default_sensitivity": default.value if default else None,
        "embedding_model": embedder.model_id,
    }


def _read_cursor(stored: str | None, settings: dict) -> str | None:
    """The connector's cursor, or None (fetch everything) if anything it depended on changed."""
    if not stored:
        return None
    try:
        data = json.loads(stored)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("v") != _CURSOR_VERSION:
        return None
    if data.get("settings") != settings:
        return None
    cursor = data.get("connector")
    return cursor if isinstance(cursor, str) else None


def _write_cursor(connector_cursor: str | None, settings: dict) -> str:
    if connector_cursor is not None and not isinstance(connector_cursor, str):
        raise IngestError("connector.next_cursor() must return a string or None")
    return json.dumps(
        {"v": _CURSOR_VERSION, "connector": connector_cursor, "settings": settings},
        sort_keys=True,
    )


def _set_status(db: Session, source: Source, status: str, *, error: str | None = None) -> None:
    source.last_sync_status = status
    if status != "running":
        source.last_sync_at = datetime.now(UTC)
        source.last_error = error


def safe_error(exc: BaseException) -> str:
    """A short description of a failure that can be shown on the sources page (card M4-10).

    Only our own messages are passed through, and connectors' `ConnectorError`s, which promise
    to hold no document text. Anything else (a parse error, a database error) might quote
    document text, so only its type is kept; the logs say more.
    """
    if isinstance(exc, (IngestError, ConnectorError, NotImplementedError)):
        return str(exc)[:_MAX_ERROR]
    return f"{type(exc).__name__} (details in the ingest logs)"


def _lock_key(source_id: uuid.UUID) -> int:
    """A 64-bit advisory lock key for one source."""
    return int.from_bytes(source_id.bytes[:8], "big", signed=True)


def ingesting_now(db: Session, source_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """Which of these sources some process is ingesting right now, in this database.

    Read from the source locks themselves (pg_locks), not from `last_sync_status`: a run that
    was killed leaves its status at "running", but its lock goes with its connection.
    PostgreSQL shows a 64-bit lock key as two 32-bit halves, `classid` (high) and `objid` (low).
    """
    held = set(
        db.scalars(
            text(
                "SELECT (classid::bigint << 32) | objid::bigint FROM pg_locks "
                "WHERE locktype = 'advisory' AND objsubid = 1 AND granted "
                "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
            )
        )
    )
    return {source_id for source_id in source_ids if _lock_key(source_id) in held}


_COUNTS = ("seen", "added", "rechunked", "updated", "unchanged", "removed", "skipped")


def _counts(report: IngestReport) -> dict:
    return {"full": report.full} | {name: getattr(report, name) for name in _COUNTS}
