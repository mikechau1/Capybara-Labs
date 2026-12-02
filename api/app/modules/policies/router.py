from uuid import UUID

from fastapi import APIRouter, BackgroundTasks

from app.db import DbSession
from app.modules.auth.dependencies import CurrentUser
from app.modules.notify.access_requests import notify_owners_of_request
from app.modules.policies import access_requests, service
from app.modules.policies.schemas import (
    AccessRequest,
    AccessRequestCreate,
    AccessRequestDecision,
    Grant,
    GrantCreate,
)

router = APIRouter(tags=["policies"])

# ---- Grants: card M4-01 -------------------------------------------------------------------
# Who may do what is decided in service.py. A change and its audit event are committed here,
# together.


@router.get("/grants", response_model=list[Grant])
def list_grants(user: CurrentUser, db: DbSession) -> list[Grant]:
    return service.list_grants(db, user)


@router.post("/grants", response_model=Grant, status_code=201)
def create_grant(body: GrantCreate, user: CurrentUser, db: DbSession) -> Grant:
    grant = service.create_grant(db, user, body)
    db.commit()
    return grant


@router.post("/grants/{grant_id}/revoke", response_model=Grant)
def revoke_grant(grant_id: UUID, user: CurrentUser, db: DbSession) -> Grant:
    grant = service.revoke_grant(db, user, grant_id)
    db.commit()
    return grant


# ---- Access requests: card M4-04 ----------------------------------------------------------


@router.post("/access-requests", response_model=AccessRequest, status_code=201)
def create_access_request(
    body: AccessRequestCreate, user: CurrentUser, db: DbSession, background: BackgroundTasks
) -> AccessRequest:
    _expire_first(db, requester_id=user.user_id)
    request = access_requests.create_request(db, user, body)
    db.commit()
    # Only once it's saved, and sent after the response: best effort, never blocks (M4-06).
    notify_owners_of_request(db, background, user, request)
    return request


# The two lists also commit: reading expires stale requests first (see access_requests.py).
@router.get("/access-requests/mine", response_model=list[AccessRequest])
def my_access_requests(user: CurrentUser, db: DbSession) -> list[AccessRequest]:
    requests = access_requests.my_requests(db, user)
    db.commit()
    return requests


@router.get("/access-requests/inbox", response_model=list[AccessRequest])
def owner_inbox(user: CurrentUser, db: DbSession) -> list[AccessRequest]:
    requests = access_requests.inbox(db, user)
    db.commit()
    return requests


@router.post("/access-requests/{request_id}/approve", response_model=AccessRequest)
def approve_request(
    request_id: str, body: AccessRequestDecision, user: CurrentUser, db: DbSession
) -> AccessRequest:
    _expire_first(db, request_id=request_id)
    request = access_requests.approve(db, user, request_id, body)
    db.commit()
    return request


@router.post("/access-requests/{request_id}/deny", response_model=AccessRequest)
def deny_request(
    request_id: str, body: AccessRequestDecision, user: CurrentUser, db: DbSession
) -> AccessRequest:
    _expire_first(db, request_id=request_id)
    request = access_requests.deny(db, user, request_id, body)
    db.commit()
    return request


def _expire_first(db: DbSession, **which: str) -> None:
    """Expire the stale requests a call is about, and commit that on its own, so a refusal
    that follows (409 "already expired", 403) can't roll the expiry back."""
    access_requests.expire_stale(db, **which)
    db.commit()
