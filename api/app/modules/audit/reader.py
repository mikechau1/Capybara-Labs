"""Reading the audit log: who may see which events, and how much of each. Card M4-03.

- App admins see every event, whole.
- A department owner sees the events whose `departments` holds their department, trimmed to
  their department's part: its pools, its chunks and the grants it owns. `departments` holds the
  departments of the pools searched and used plus any named explicitly, never those that were
  only denied (audit/writer.py), so a planner's guess never shows a question to another
  department's owner. Who acted and the question stay whole: the owners of the departments
  involved may read the question (card M3-07). `detail` holds only ids and small facts
  (AuditEventCreate) and stays whole too, except a ticket count's list of the departments it
  counted (card M4-08), which is cut to the owner's own like the pools.
- Everyone else is refused (403), and so is an owner who asks for another department's events.

Events come newest first, at most `limit` of them. `at` is the insert time, not the commit time
(audit/models.py): an event with an earlier `at` can still appear after a reader has looked, so
page by narrowing the time range and allow for overlap; "older than the last one seen" does
not mean "already seen".

The documents behind the chunks returned are named by title (`document_titles`). A deleted
document keeps its row and its title. Chunk text is never read.

Reading writes nothing, including no audit event of its own.

Stored rows are read through the write-time model (AuditEventView extends AuditEventCreate),
so its validators run again. Every row came in through `audit.writer.record` with those same
validators, and the API's login can only insert, so today they all pass. A validator made
stricter later must come with a check of the stored rows, or one bad row fails the page.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.audit import models
from app.modules.audit.schemas import AuditEventView, EventType
from app.modules.policies.models import Grant
from app.modules.sources.models import Document
from app.shared.errors import ApiError
from app.shared.types import Principal, Role

DEFAULT_LIMIT = 200
MAX_LIMIT = 500


@dataclass(frozen=True)
class Filters:
    user_id: str | None = None
    department: str | None = None
    event_type: EventType | None = None
    since: datetime | None = None  # at or after
    until: datetime | None = None  # before
    limit: int = DEFAULT_LIMIT


def list_events(db: Session, principal: Principal, filters: Filters) -> list[AuditEventView]:
    own = _own_department(principal, filters)
    if filters.since and filters.until and filters.since > filters.until:
        raise ApiError(422, "The time range starts after it ends.")

    query = select(models.AuditEvent)
    for department in {d for d in (own, filters.department) if d}:
        query = query.where(models.AuditEvent.departments.contains([department]))
    if filters.user_id is not None:
        query = query.where(models.AuditEvent.user_id == filters.user_id)
    if filters.event_type is not None:
        query = query.where(models.AuditEvent.type == filters.event_type)
    if filters.since is not None:
        query = query.where(models.AuditEvent.at >= filters.since)
    if filters.until is not None:
        query = query.where(models.AuditEvent.at < filters.until)
    query = query.order_by(models.AuditEvent.at.desc(), models.AuditEvent.id.desc())
    rows = db.scalars(query.limit(filters.limit)).all()

    events = [AuditEventView.model_validate(row, from_attributes=True) for row in rows]
    if own is not None:
        named = {g for e in events for g in e.grant_ids}
        named |= {g for e in events if (g := _detail_grant(e.detail)) is not None}
        owned = _grants_owned_by(db, own, named)
        events = [_trimmed(e, own, owned) for e in events]
    return _with_titles(db, events)


def _own_department(principal: Principal, filters: Filters) -> str | None:
    """None for an app admin (everything); the department an owner is limited to."""
    if principal.is_admin:
        return None
    if principal.role != Role.OWNER:
        raise ApiError(403, "Only department owners and app admins can read the audit log.")
    if filters.department is not None and filters.department != principal.department:
        raise ApiError(403, "Department owners can read only their own department's events.")
    return principal.department


def _trimmed(event: AuditEventView, department: str, owned: set[uuid.UUID]) -> AuditEventView:
    def mine(items: list) -> list:
        return [item for item in items if item.department == department]

    return event.model_copy(
        update={
            "pools_searched": mine(event.pools_searched),
            "pools_denied": mine(event.pools_denied),
            "pools_used": mine(event.pools_used),
            "chunks_retrieved": mine(event.chunks_retrieved),
            "chunks_cited": mine(event.chunks_cited),
            "grant_ids": [g for g in event.grant_ids if g in owned],
            "departments": [department],
            "detail": _detail_for(event.detail, department, owned),
        }
    )


def _detail_for(detail: dict, department: str, owned: set[uuid.UUID]) -> dict:
    """`detail` as an owner sees it, by the same rules as the rest of the event:
    - a grant id (`detail["grant_id"]`, e.g. on an approved access request) only if their
      department owns that grant, as with `grant_ids`;
    - a ticket count (card M4-08) lists every department it counted in
      `detail["metric"]["departments_counted"]`; an owner sees only their own."""
    if "grant_id" in detail and _detail_grant(detail) not in owned:
        detail = {key: value for key, value in detail.items() if key != "grant_id"}
    metric = detail.get("metric")
    if not isinstance(metric, dict) or not isinstance(metric.get("departments_counted"), list):
        return detail
    counted = [d for d in metric["departments_counted"] if d == department]
    return detail | {"metric": metric | {"departments_counted": counted}}


def _detail_grant(detail: dict) -> uuid.UUID | None:
    """The grant `detail` names, if any (stored as text)."""
    try:
        return uuid.UUID(str(detail["grant_id"])) if detail.get("grant_id") else None
    except ValueError:
        return None


def _grants_owned_by(db: Session, department: str, ids: set[uuid.UUID]) -> set[uuid.UUID]:
    if not ids:
        return set()
    return set(
        db.scalars(select(Grant.id).where(Grant.id.in_(ids), Grant.owning_department == department))
    )


def _with_titles(db: Session, events: list[AuditEventView]) -> list[AuditEventView]:
    def document_ids(event: AuditEventView) -> set[uuid.UUID]:
        return {c.document_id for c in event.chunks_retrieved + event.chunks_cited}

    wanted = set().union(*(document_ids(e) for e in events)) if events else set()
    if not wanted:
        return events
    titles = dict(
        db.execute(select(Document.id, Document.title).where(Document.id.in_(wanted))).all()
    )
    return [
        e.model_copy(
            update={"document_titles": {d: titles[d] for d in document_ids(e) if d in titles}}
        )
        for e in events
    ]
