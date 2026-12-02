"""Access requests: a denied user asks a department's owners for access. Card M4-04 owns this file.

    request = create_request(db, user, AccessRequestCreate(department=..., source_type=...,
                                                           justification=...))
    approve(db, owner, request_id, AccessRequestDecision(max_sensitivity=..., expires_at=...))
    db.commit()   # the router commits; every change and its audit event are saved together

Rules:
- Anyone can ask for one department's source type, with a justification. They never pick a
  sensitivity: the owner does, when approving.
- One open request per user per department and source type (also a unique index, so two sent
  at once can't both get in).
- After a denial, the same user can't ask for the same department and source type for
  DENIAL_COOLDOWN (7 days).
- A request nobody answers expires after REQUEST_LIFETIME (14 days). There is no scheduler:
  stale requests are expired whenever requests are read or changed, before anything else, and
  each expiry is audited.
- Only an owner of the requested department decides, and never on their own request. App admins
  can't decide either: like grants (M4-01), access is handed out by the department that owns it.
- Approving creates a named-user grant through the grants API's own `create_grant` (M4-01), as
  the approving owner: the owner's choice of maximum sensitivity (default internal) and expiry
  (default GRANT_DAYS, 30 days). The grant takes effect on the requester's next question, since
  the scope is resolved fresh each time.
- Two owners deciding at once: the second gets 409. Approval is a guarded update
  (`WHERE status = 'pending'`), so the losing approval's grant is rolled back with it.
- Audit events: access_request_created, _approved, _denied and _expired, naming both the
  requested department and the requester's, so both owners see them (M4-03).

For M4-05 (pages): `denied` on a chat answer (M3-05) names the department and source type to
prefill the request form. For M4-06 (notifications): notify the owners when a request is created.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import exists, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.modules.audit.schemas import AuditEventCreate, EventType
from app.modules.audit.writer import record
from app.modules.policies import models
from app.modules.policies.schemas import (
    AccessRequest,
    AccessRequestCreate,
    AccessRequestDecision,
    GrantCreate,
)
from app.modules.policies.service import create_grant, department_ids
from app.shared.errors import ApiError
from app.shared.types import Principal, Role

REQUEST_LIFETIME = timedelta(days=14)
DENIAL_COOLDOWN = timedelta(days=7)
GRANT_DAYS = timedelta(days=30)

Row = models.AccessRequest


def create_request(db: Session, principal: Principal, body: AccessRequestCreate) -> AccessRequest:
    """A new pending request from `principal`, and its audit event. Not committed."""
    expire_stale(db)
    if body.department not in department_ids(db):
        raise ApiError(
            422, f"There is no department {body.department!r}.", code="unknown_department"
        )
    same = (
        Row.requester_id == principal.user_id,
        Row.department == body.department,
        Row.source_type == body.source_type,
    )
    if db.scalar(select(exists().where(*same, Row.status == "pending"))):
        raise ApiError(409, "You already have an open request for this.", code="request_pending")
    recently_denied = exists().where(
        *same, Row.status == "denied", Row.decided_at > func.now() - DENIAL_COOLDOWN
    )
    if db.scalar(select(recently_denied)):
        raise ApiError(
            409,
            "Your last request for this was denied less than 7 days ago.",
            code="request_cooldown",
        )
    row = Row(
        requester_id=principal.user_id,
        requester_department=principal.department,
        requester_role=principal.role,
        department=body.department,
        source_type=body.source_type,
        justification=body.justification,
        status="pending",
    )
    try:
        with db.begin_nested():  # only the insert: a twin sent at the same moment loses here
            db.add(row)
    except IntegrityError:
        raise ApiError(
            409, "You already have an open request for this.", code="request_pending"
        ) from None
    db.refresh(row)
    _audit(db, principal, "access_request_created", row)
    return _shown(row)


def my_requests(db: Session, principal: Principal) -> list[AccessRequest]:
    """The caller's own requests, newest first."""
    expire_stale(db)
    rows = db.scalars(
        select(Row)
        .where(Row.requester_id == principal.user_id)
        .order_by(Row.created_at.desc(), Row.id)
    )
    return [_shown(row) for row in rows]


def inbox(db: Session, principal: Principal) -> list[AccessRequest]:
    """The pending requests for the caller's department, oldest first. Owners only."""
    if principal.role != Role.OWNER:
        raise ApiError(403, "Only department owners have an access request inbox.")
    expire_stale(db)
    rows = db.scalars(
        select(Row)
        .where(Row.department == principal.department, Row.status == "pending")
        .order_by(Row.created_at, Row.id)
    )
    return [_shown(row) for row in rows]


def approve(
    db: Session, principal: Principal, request_id: str, decision: AccessRequestDecision
) -> AccessRequest:
    """Approves a pending request: creates its named-user grant (audited by `create_grant`),
    marks the request approved, and writes the approval's audit event. Not committed."""
    row = _pending_for(db, principal, request_id)
    try:
        body = GrantCreate(
            grantee_user_id=row.requester_id,
            source_type=row.source_type,
            max_sensitivity=decision.max_sensitivity,
            expires_at=decision.expires_at or datetime.now(UTC) + GRANT_DAYS,
        )
    except ValidationError as exc:
        reason = exc.errors()[0]["msg"].removeprefix("Value error, ")
        raise ApiError(422, f"This approval can't become a grant: {reason}.") from None
    grant = create_grant(db, principal, body)
    _decide(db, principal, row, "approved", decision.note, grant.id)
    _audit(db, principal, "access_request_approved", row)
    return _shown(row)


def deny(
    db: Session, principal: Principal, request_id: str, decision: AccessRequestDecision
) -> AccessRequest:
    """Denies a pending request, with the owner's optional note. Not committed."""
    row = _pending_for(db, principal, request_id)
    _decide(db, principal, row, "denied", decision.note, None)
    _audit(db, principal, "access_request_denied", row)
    return _shown(row)


def expire_stale(db: Session) -> None:
    """Marks every pending request older than REQUEST_LIFETIME expired, and audits each one."""
    expired = db.scalars(
        update(Row)
        .where(Row.status == "pending", Row.created_at < func.now() - REQUEST_LIFETIME)
        .values(status="expired", decided_at=func.now())
        .returning(Row)
        .execution_options(synchronize_session=False)
    ).all()
    for row in expired:
        # Nobody acted: the event is the requester's, like the request it closes.
        requester = Principal(
            user_id=row.requester_id,
            username=row.requester_id,
            display_name=row.requester_id,
            department=row.requester_department,
            role=row.requester_role,
        )
        _audit(db, requester, "access_request_expired", row)


def _pending_for(db: Session, principal: Principal, request_id: str) -> Row:
    """The request, if `principal` may decide it and it is still pending."""
    expire_stale(db)
    try:
        row = db.get(Row, UUID(request_id))
    except ValueError:
        row = None
    if row is None:
        raise ApiError(404, "No access request with that ID.")
    if principal.role != Role.OWNER or principal.department != row.department:
        raise ApiError(403, f"Only an owner of {row.department!r} can decide this request.")
    if principal.user_id == row.requester_id:
        raise ApiError(403, "You can't decide your own request.")
    if row.status != "pending":
        raise ApiError(409, f"This request is already {row.status}.", code="request_decided")
    return row


def _decide(
    db: Session, principal: Principal, row: Row, status: str, note: str | None, grant_id
) -> None:
    # Guarded: of two owners deciding at once, the second matches no row and gets a 409; the
    # caller doesn't commit, so a grant created for the losing approval is rolled back.
    decided = db.execute(
        update(Row)
        .where(Row.id == row.id, Row.status == "pending")
        .values(
            status=status,
            decided_by=principal.user_id,
            decided_at=func.now(),
            note=note,
            grant_id=grant_id,
        )
        .execution_options(synchronize_session=False)
    )
    if decided.rowcount == 0:
        raise ApiError(
            409, "This request was just decided by someone else.", code="request_decided"
        )
    db.refresh(row)


def _audit(db: Session, principal: Principal, event_type: EventType, row: Row) -> None:
    detail = {"request_id": row.id, "source_type": row.source_type}
    if row.grant_id is not None:
        detail["grant_id"] = row.grant_id
    record(
        db,
        AuditEventCreate.by(
            principal,
            event_type,
            departments=sorted({row.department, row.requester_department}),
            detail=detail,
        ),
    )


def _shown(row: Row) -> AccessRequest:
    return AccessRequest(
        id=str(row.id),
        requester_id=row.requester_id,
        requester_department=row.requester_department,
        requester_role=row.requester_role,
        department=row.department,
        source_type=row.source_type,
        justification=row.justification,
        status=row.status,
        created_at=row.created_at,
        decided_by=row.decided_by,
        decided_at=row.decided_at,
        note=row.note,
        grant_id=row.grant_id,
    )
