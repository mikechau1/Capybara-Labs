"""Grants in the database: resolving a user's scope (card M2-02) and the operations behind the
grants API (card M4-01).

    from app.modules.policies.service import scope_for

    scope = scope_for(db, user)   # fresh on every question; never cache it

The grants API's operations are `list_grants`, `create_grant` and `revoke_grant`. Each one checks
who is asking, and the two that change something write their audit event in the same
transaction. They never commit: the caller commits, so a grant change and its audit event are
saved together or not at all.

    grant = create_grant(db, user, body)
    db.commit()

Who may do what:
- A department owner lists, creates and revokes the grants their own department owns. The
  owning department is always the creator's; nobody can set it.
- An app admin lists and revokes any grant, and creates none: an off switch that can't be used
  to hand out data.
- Everyone else is refused.

Approving an access request (card M4-04) creates its named-user grant with `create_grant`, as
the approving owner, and commits it together with the request.
"""

import logging
from collections.abc import Iterable
from datetime import UTC, datetime
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

from app.modules.audit.schemas import AuditEventCreate, EventType
from app.modules.audit.writer import record
from app.modules.policies import models
from app.modules.policies.schemas import Grant, GrantCreate
from app.modules.policies.scope import Scope, resolve_scope
from app.modules.sources.models import Department
from app.shared.errors import ApiError
from app.shared.types import Principal, Role

log = logging.getLogger(__name__)


def active_grants(db: Session, now: datetime, principal: Principal | None = None) -> list[Grant]:
    """Grants that are neither revoked nor expired at `now`. With a principal, only those that
    could match them (named for them, or for their department or any department); the pure
    function still checks every rule, so this is only a filter for speed."""
    query = select(models.Grant).where(
        models.Grant.revoked_at.is_(None),
        or_(models.Grant.expires_at.is_(None), models.Grant.expires_at > now),
    )
    if principal is not None:
        query = query.where(
            or_(
                models.Grant.grantee_user_id == principal.user_id,
                and_(
                    models.Grant.grantee_user_id.is_(None),
                    or_(
                        models.Grant.grantee_department.is_(None),
                        models.Grant.grantee_department == principal.department,
                    ),
                ),
            )
        )
    return _well_formed(db.scalars(query))


def _well_formed(rows: Iterable[models.Grant]) -> list[Grant]:
    grants = []
    for row in rows:
        # One row the schema rejects is skipped and logged; it must never stop everyone else's
        # scope from resolving (resolve_scope re-checks the rest), or hide the other grants
        # from an owner.
        try:
            grants.append(Grant.model_validate(row, from_attributes=True))
        except ValidationError:
            log.warning("ignoring a malformed grant", extra={"grant_id": str(row.id)})
    return grants


def department_ids(db: Session) -> list[str]:
    return list(db.scalars(select(Department.id).order_by(Department.id)))


class UnknownDepartment(ValueError):
    """The user's department isn't in the departments table: usually a token-mapping bug
    (card M1-06). Refused rather than silently giving an empty or odd scope."""


def scope_for(db: Session, principal: Principal, now: datetime | None = None) -> Scope:
    now = now or datetime.now(UTC)
    departments = department_ids(db)
    if principal.department not in departments:
        raise UnknownDepartment(f"unknown department {principal.department!r}")
    return resolve_scope(principal, active_grants(db, now, principal), departments, now)


# ---- The grants API: card M4-01 ------------------------------------------------------------


def list_grants(db: Session, principal: Principal) -> list[Grant]:
    """Every grant the caller may manage, newest first: active, expired and revoked alike."""
    if not (principal.is_admin or principal.role == Role.OWNER):
        raise ApiError(403, "Only department owners and app admins can see grants.")
    query = select(models.Grant).order_by(models.Grant.created_at.desc(), models.Grant.id)
    if not principal.is_admin:
        query = query.where(models.Grant.owning_department == principal.department)
    return _well_formed(db.scalars(query))


def create_grant(db: Session, principal: Principal, body: GrantCreate) -> Grant:
    """A new grant owned by the caller's department, and its audit event. Not committed."""
    if principal.role != Role.OWNER:
        raise ApiError(403, "Only a department owner can create a grant.")
    departments = department_ids(db)
    if principal.department not in departments:
        # Without this the insert fails on its foreign key and the caller gets a bare 500.
        raise ApiError(
            409,
            f"Your department {principal.department!r} is not registered, so it can't own"
            " grants yet.",
            code="unknown_department",
        )
    if body.grantee_department is not None and body.grantee_department not in departments:
        raise ApiError(
            422, f"There is no department {body.grantee_department!r}.", code="unknown_department"
        )
    row = models.Grant(
        owning_department=principal.department, created_by=principal.user_id, **body.model_dump()
    )
    db.add(row)
    db.flush()
    _audit(db, principal, "grant_created", row)
    return Grant.model_validate(row, from_attributes=True)


def revoke_grant(db: Session, principal: Principal, grant_id: UUID) -> Grant:
    """Revokes a grant (the row stays, with its revoke time) and writes its audit event. Not
    committed. Revoking twice is refused with 409, also when two requests race."""
    if not (principal.is_admin or principal.role == Role.OWNER):
        raise ApiError(403, "Only department owners and app admins can revoke grants.")
    row = db.get(models.Grant, grant_id)
    if row is None:
        raise ApiError(404, "No grant with that ID.")
    if not principal.is_admin and row.owning_department != principal.department:
        raise ApiError(403, "You can only revoke grants your own department owns.")
    # Guarded, as policies/models.py describes: of two revokes at once, the second matches no
    # row and gets a clean 409 instead of the trigger's "already revoked" error. The database
    # stamps the time itself.
    revoked = db.execute(
        update(models.Grant)
        .where(models.Grant.id == grant_id, models.Grant.revoked_at.is_(None))
        .values(revoked_at=func.now())
        .execution_options(synchronize_session=False)
    )
    if revoked.rowcount == 0:
        raise ApiError(409, "That grant is already revoked.", code="grant_revoked")
    db.refresh(row)
    _audit(db, principal, "grant_revoked", row)
    return Grant.model_validate(row, from_attributes=True)


def _audit(db: Session, principal: Principal, event_type: EventType, row: models.Grant) -> None:
    # The owning department is named so its owner sees the event on the audit page (M4-03),
    # also when an app admin from another department did the revoking.
    record(
        db,
        AuditEventCreate.by(
            principal, event_type, departments=[row.owning_department], detail={"grant_id": row.id}
        ),
    )
