from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import AwareDatetime

from app.db import DbSession
from app.modules.audit import reader
from app.modules.audit.schemas import AuditEventView, DepartmentId, EventType
from app.modules.auth.dependencies import CurrentUser

router = APIRouter(tags=["audit"])

# ---- Audit log: card M4-03 -----------------------------------------------------------------
# Who sees which events, and how much of each, is decided in reader.py.

# An exact user id; NUL can't be stored, so it can't be searched for either.
UserIdFilter = Annotated[str, Query(min_length=1, max_length=255, pattern=r"^[^\x00]+$")]


@router.get("/audit", response_model=list[AuditEventView])
def list_audit_events(
    user: CurrentUser,
    db: DbSession,
    user_id: UserIdFilter | None = None,
    department: DepartmentId | None = None,
    event_type: EventType | None = None,
    # With a timezone, so a range means the same to every caller.
    since: AwareDatetime | None = None,
    until: AwareDatetime | None = None,
    limit: Annotated[int, Query(ge=1, le=reader.MAX_LIMIT)] = reader.DEFAULT_LIMIT,
) -> list[AuditEventView]:
    filters = reader.Filters(
        user_id=user_id,
        department=department,
        event_type=event_type,
        since=since,
        until=until,
        limit=limit,
    )
    return reader.list_events(db, user, filters)
