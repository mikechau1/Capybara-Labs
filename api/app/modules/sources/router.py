"""Sources page and "Sync now". Card M4-10 owns this file.

Who may do what:
- List sources: app admins see every source, department owners see their own department's.
  Everyone else gets 403 (the UI doesn't show them the page either).
- Sync now: app admins for any source, owners for their own department's.

"Sync now" starts the run in the background and answers 202 straight away; the Sources page
polls the list until the run finishes. It is the same pipeline run as the scheduler's, so the
source's lock (card M2-04) keeps the two from ever running one source at the same time.
"""

import logging
import uuid
from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import DbSession
from app.modules.auth.dependencies import CurrentUser
from app.modules.sources import pipeline
from app.modules.sources.models import Document, Source
from app.modules.sources.schemas import SourceStatus, SyncStarted
from app.shared.errors import ApiError
from app.shared.types import Principal, Role

log = logging.getLogger(__name__)

router = APIRouter(tags=["sources"])

# Shown for a source whose stored status says "running" although no run holds its lock: the
# process doing it was stopped or crashed. The next run (scheduled or Sync now) clears it.
INTERRUPTED = "The last sync stopped before finishing. The next sync starts it again."


def run_sync(source_name: str) -> None:
    """Run one source, in the background after a "Sync now" response. Never raises.

    Its outcome is stored on the source (status, error) by the pipeline, which is what the
    Sources page shows; nothing waits for this function.
    """
    try:
        report = pipeline.run_ingest(source_name)
    except pipeline.SourceBusy:
        log.info("sync now skipped: already running", extra={"source": source_name})
    except Exception as exc:  # noqa: BLE001 - stored on the source already; log a safe line
        log.warning(
            "sync now failed", extra={"source": source_name, "error": pipeline.safe_error(exc)}
        )
    else:
        log.info(report.summary())


def get_sync_runner() -> Callable[[str], None]:
    """What "Sync now" runs in the background. Tests replace it."""
    return run_sync


SyncRunner = Annotated[Callable[[str], None], Depends(get_sync_runner)]


@router.get("/sources", response_model=list[SourceStatus])
def list_sources(user: CurrentUser, db: DbSession) -> list[SourceStatus]:
    _require_owner_or_admin(user)
    items = (
        select(Document.source_id, func.count().label("n"))
        .where(Document.deleted.is_(False))
        .group_by(Document.source_id)
        .subquery()
    )
    query = (
        select(Source, func.coalesce(items.c.n, 0))
        .outerjoin(items, items.c.source_id == Source.id)
        .order_by(Source.department_id, Source.name)
    )
    if not user.is_admin:
        query = query.where(Source.department_id == user.department)
    rows = db.execute(query).all()
    running = pipeline.ingesting_now(db, [source.id for source, _ in rows])
    return [_status(source, count, source.id in running) for source, count in rows]


@router.post("/sources/{source_id}/sync", status_code=202, response_model=SyncStarted)
def sync_now(
    source_id: str,
    user: CurrentUser,
    db: DbSession,
    background: BackgroundTasks,
    runner: SyncRunner,
) -> SyncStarted:
    _require_owner_or_admin(user)
    source = _get_source(db, source_id)
    if not user.is_admin and source.department_id != user.department:
        raise ApiError(403, "Only an app admin or that department's owner can sync this source.")
    if pipeline.ingesting_now(db, [source.id]):
        raise ApiError(409, f"{source.name} is already syncing.", code="sync_running")
    background.add_task(runner, source.name)
    return SyncStarted(source=source.name)


def _require_owner_or_admin(user: Principal) -> None:
    if not (user.is_admin or user.role == Role.OWNER):
        raise ApiError(403, "Only department owners and app admins can see the sources.")


def _get_source(db: Session, source_id: str) -> Source:
    try:
        key = uuid.UUID(source_id)
    except ValueError:
        key = None
    source = db.get(Source, key) if key else None
    if source is None:
        raise ApiError(404, "No source with that ID.")
    return source


def _status(source: Source, item_count: int, running: bool) -> SourceStatus:
    status, error = source.last_sync_status, None
    if running:
        status = "running"
    elif status == "running":
        status, error = "failed", INTERRUPTED
    elif status == "failed":
        error = source.last_error
    return SourceStatus(
        id=str(source.id),
        name=source.name,
        department=source.department_id,
        source_type=source.source_type,
        default_sensitivity=source.default_sensitivity,
        item_count=item_count,
        last_sync_at=source.last_sync_at,
        last_sync_status=status,
        last_error=error,
    )
