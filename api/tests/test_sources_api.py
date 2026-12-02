"""Sources page API and "Sync now" (card M4-10)."""

import logging
import uuid
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text, update
from sqlalchemy.orm import Session

from app.modules.sources import pipeline, router
from app.modules.sources.connectors.base import SourceItem
from app.modules.sources.models import Document, Source
from app.shared.types import SourceType
from tests import factories as make
from tests.conftest import as_user

SOURCES = "/api/v1/sources"


@pytest.fixture
def runs(db_client: TestClient) -> list[str]:
    """Replaces the background run of "Sync now" and records which sources it was asked for."""
    started: list[str] = []
    db_client.app.dependency_overrides[router.get_sync_runner] = lambda: started.append
    return started


@contextmanager
def syncing(db_engine: Engine, source: Source):
    """Holds the source's lock on another connection, as a run in another process would."""
    with db_engine.connect() as other:
        other.execute(text("SELECT pg_advisory_lock(:k)"), {"k": pipeline._lock_key(source.id)})
        try:
            yield
        finally:
            other.execute(text("SELECT pg_advisory_unlock_all()"))


def names(response) -> list[str]:
    assert response.status_code == 200, response.text
    return [row["name"] for row in response.json()]


def by_name(response) -> dict[str, dict]:
    assert response.status_code == 200, response.text
    return {row["name"]: row for row in response.json()}


# Who sees what


@pytest.mark.parametrize("username", ["eng.member", "eng.manager", "fin.member", "fin.manager"])
def test_only_owners_and_admins_can_list_sources(db_client, username):
    response = db_client.get(SOURCES, headers=as_user(username))
    assert response.status_code == 403
    assert response.json()["detail"] == "Only department owners and app admins can see the sources."


def test_owners_see_their_own_departments_sources(db: Session, db_client):
    make.source(db, "engineering", name="engineering-docs")
    make.source(db, "engineering", SourceType.DISCORD, name="engineering-discord")
    make.source(db, "finance", name="finance-docs")
    assert names(db_client.get(SOURCES, headers=as_user("eng.owner"))) == [
        "engineering-discord",
        "engineering-docs",
    ]
    assert names(db_client.get(SOURCES, headers=as_user("fin.owner"))) == ["finance-docs"]


def test_app_admins_see_every_source_by_department_then_name(db: Session, db_client):
    make.source(db, "finance", name="finance-docs")
    make.source(db, "engineering", name="engineering-docs")
    make.source(db, "engineering", SourceType.DISCORD, name="engineering-discord")
    assert names(db_client.get(SOURCES, headers=as_user("app.admin"))) == [
        "engineering-discord",
        "engineering-docs",
        "finance-docs",
    ]


# What each row says


def test_a_row_has_the_source_its_count_and_its_status(db: Session, db_client):
    src = make.source(db, "engineering", name="engineering-docs")
    for name in ("a", "b", "gone"):
        make.document(db, src, external_id=name)
    db.execute(update(Document).where(Document.external_id == "gone").values(deleted=True))
    finished = datetime(2026, 11, 30, 18, 0, tzinfo=UTC)
    src.last_sync_status, src.last_sync_at = "ok", finished
    db.flush()

    [row] = db_client.get(SOURCES, headers=as_user("eng.owner")).json()

    assert row == {
        "id": str(src.id),
        "name": "engineering-docs",
        "department": "engineering",
        "source_type": "docs",
        "default_sensitivity": None,
        "item_count": 2,  # the deleted document isn't searchable, so it isn't counted
        "last_sync_at": "2026-11-30T18:00:00Z",
        "last_sync_status": "ok",
        "last_error": None,
    }


def test_a_source_never_synced_has_no_items_and_no_time(db: Session, db_client):
    make.source(db, name="new-source")
    row = by_name(db_client.get(SOURCES, headers=as_user("app.admin")))["new-source"]
    assert (row["item_count"], row["last_sync_at"], row["last_sync_status"]) == (0, None, "never")


def test_a_failed_source_shows_its_error(db: Session, db_client):
    src = make.source(db, name="broken")
    src.last_sync_status, src.last_error = "failed", "401: Unauthorized"
    src.last_sync_at = datetime.now(UTC)
    db.flush()
    row = by_name(db_client.get(SOURCES, headers=as_user("app.admin")))["broken"]
    assert (row["last_sync_status"], row["last_error"]) == ("failed", "401: Unauthorized")


def test_an_old_error_is_not_shown_once_the_source_is_ok_again(db: Session, db_client):
    src = make.source(db, name="fixed")
    src.last_sync_status, src.last_error = "ok", "a leftover error"
    db.flush()
    row = by_name(db_client.get(SOURCES, headers=as_user("app.admin")))["fixed"]
    assert row["last_error"] is None


def test_running_comes_from_the_lock_not_the_stored_status(db: Session, db_client, db_engine):
    src = make.source(db, name="eng-docs")
    src.last_sync_status, src.last_error = "running", "the previous run's error"
    db.flush()
    with syncing(db_engine, src):
        row = by_name(db_client.get(SOURCES, headers=as_user("app.admin")))["eng-docs"]
        assert (row["last_sync_status"], row["last_error"]) == ("running", None)

    # The lock is gone but the status still says running: that run was killed.
    row = by_name(db_client.get(SOURCES, headers=as_user("app.admin")))["eng-docs"]
    assert (row["last_sync_status"], row["last_error"]) == ("failed", router.INTERRUPTED)


# Sync now


def test_an_owner_can_sync_their_departments_source(db: Session, db_client, runs):
    src = make.source(db, "engineering", name="engineering-docs")
    response = db_client.post(f"{SOURCES}/{src.id}/sync", headers=as_user("eng.owner"))
    assert response.status_code == 202
    assert response.json() == {"source": "engineering-docs", "status": "started"}
    assert runs == ["engineering-docs"]


def test_an_admin_can_sync_any_source(db: Session, db_client, runs):
    src = make.source(db, "finance", name="finance-docs")
    response = db_client.post(f"{SOURCES}/{src.id}/sync", headers=as_user("app.admin"))
    assert response.status_code == 202
    assert runs == ["finance-docs"]


def test_an_owner_cannot_sync_another_departments_source(db: Session, db_client, runs):
    src = make.source(db, "finance", name="finance-docs")
    response = db_client.post(f"{SOURCES}/{src.id}/sync", headers=as_user("eng.owner"))
    assert response.status_code == 403
    assert "that department's owner" in response.json()["detail"]
    assert runs == []


@pytest.mark.parametrize("username", ["eng.member", "eng.manager"])
def test_members_and_managers_cannot_sync(db: Session, db_client, runs, username):
    src = make.source(db, "engineering", name="engineering-docs")
    response = db_client.post(f"{SOURCES}/{src.id}/sync", headers=as_user(username))
    assert response.status_code == 403
    assert runs == []


@pytest.mark.parametrize("source_id", [str(uuid.uuid4()), "not-a-uuid"])
def test_syncing_an_unknown_source_is_404(db_client, runs, source_id):
    response = db_client.post(f"{SOURCES}/{source_id}/sync", headers=as_user("app.admin"))
    assert response.status_code == 404
    assert runs == []


def test_a_source_already_syncing_is_not_started_again(db: Session, db_client, db_engine, runs):
    src = make.source(db, name="eng-docs")
    with syncing(db_engine, src):
        response = db_client.post(f"{SOURCES}/{src.id}/sync", headers=as_user("app.admin"))
    assert response.status_code == 409
    assert response.json()["code"] == "sync_running"
    assert runs == []


# The background run


def test_the_background_run_ingests_the_source(monkeypatch, caplog):
    ran: list[str] = []
    report = pipeline.IngestReport(source="eng-docs", added=2, seen=2)
    monkeypatch.setattr(pipeline, "run_ingest", lambda name: ran.append(name) or report)
    with caplog.at_level(logging.INFO, logger=router.__name__):
        router.run_sync("eng-docs")
    assert ran == ["eng-docs"]
    assert "eng-docs: incremental run, 2 items seen: 2 added" in caplog.text


@pytest.mark.parametrize(
    ("error", "logged"),
    [
        (pipeline.SourceBusy("busy"), "already running"),
        (pipeline.IngestError("no 'folder' in its config"), "no 'folder' in its config"),
        # Not one of our own messages, so it could quote a document: only its type is logged.
        (ValueError("secret document text"), "ValueError (details in the ingest logs)"),
    ],
)
def test_the_background_run_never_raises(monkeypatch, caplog, error, logged):
    def fail(name):
        raise error

    monkeypatch.setattr(pipeline, "run_ingest", fail)
    with caplog.at_level(logging.INFO, logger=router.__name__):
        router.run_sync("eng-docs")  # nothing to catch it in a background task
    record = caplog.records[-1]
    assert logged in f"{record.getMessage()} {getattr(record, 'error', '')}"
    assert "secret document text" not in caplog.text


# Done when: a failing source shows its error on the page and does not stop the others


class _Connector:
    def __init__(self, *ids: str) -> None:
        self.ids = ids

    def fetch(self, cursor):
        for external_id in self.ids:
            yield SourceItem(
                external_id=external_id,
                title=external_id,
                text=f"Text of {external_id}.",
                sensitivity=None,
                updated_at=datetime(2026, 11, 30, tzinfo=UTC),
                link=f"https://example.com/{external_id}",
            )

    def current_ids(self):
        return set(self.ids)

    def next_cursor(self):
        return None


def test_a_failing_source_shows_its_error_and_the_others_still_sync(
    db: Session, db_client, monkeypatch
):
    make.source(db, "engineering", name="engineering-broken")
    make.source(db, "engineering", name="engineering-docs")

    def connector_for(source: Source):
        if source.name == "engineering-broken":
            raise pipeline.IngestError("source 'engineering-broken' has no 'folder' in its config")
        return _Connector("a", "b")

    monkeypatch.setattr(pipeline, "open_session", lambda: nullcontext(db))
    monkeypatch.setattr(pipeline, "connector_for", connector_for)
    pipeline.run_all()

    rows = by_name(db_client.get(SOURCES, headers=as_user("eng.owner")))
    assert rows["engineering-broken"]["last_sync_status"] == "failed"
    assert "has no 'folder'" in rows["engineering-broken"]["last_error"]
    assert rows["engineering-docs"]["last_sync_status"] == "ok"
    assert rows["engineering-docs"]["item_count"] == 2
