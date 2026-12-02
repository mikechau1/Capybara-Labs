"""Card M4-04: the access request workflow, through the API against the test database.

The demo company: Engineering and Finance. An Engineering member asks Finance for its docs; a
Finance owner decides. "Takes effect on the next question" is checked through `scope_for`, the
function the chat pipeline (M3-05) resolves the scope with on every question.
"""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.modules.audit import models as audit_models
from app.modules.auth.dev_users import DEV_USERS
from app.modules.policies import access_requests, models
from app.modules.policies.schemas import AccessRequestCreate
from app.modules.policies.service import scope_for
from app.shared.types import Role, Sensitivity, SourceType
from tests import factories as make
from tests.conftest import as_user

REQUESTS = "/api/v1/access-requests"
ASK = {
    "department": "finance",
    "source_type": "docs",
    "justification": "I'm fixing the vendor payment export and need Finance's notes.",
}
IN_3_DAYS = (datetime.now(UTC) + timedelta(days=3)).isoformat()


@pytest.fixture
def api(db: Session, db_client: TestClient) -> TestClient:
    make.department(db, "engineering")
    make.department(db, "finance")
    db.commit()
    return db_client


def ask(api: TestClient, user: str = "eng.member", **fields) -> dict:
    response = api.post(REQUESTS, json=ASK | fields, headers=as_user(user))
    assert response.status_code == 201, response.json()
    return response.json()


def decide(api: TestClient, request_id: str, action: str, user: str = "fin.owner", **body):
    return api.post(f"{REQUESTS}/{request_id}/{action}", json=body, headers=as_user(user))


def events(db: Session, kind: str) -> list[audit_models.AuditEvent]:
    return list(
        db.scalars(
            select(audit_models.AuditEvent)
            .where(audit_models.AuditEvent.type == kind)
            .execution_options(populate_existing=True)
        )
    )


def age(db: Session, request_id: str, *, created=None, decided=None) -> None:
    """Move a request back in time, as if `created`/`decided` days had passed."""
    values = {}
    if created is not None:
        values["created_at"] = func.now() - timedelta(days=created)
    if decided is not None:
        values["decided_at"] = func.now() - timedelta(days=decided)
    db.execute(
        update(models.AccessRequest).where(models.AccessRequest.id == request_id).values(**values)
    )
    db.commit()


# Creating


def test_a_request_is_created_pending_with_the_requester_as_they_were(api, db):
    body = ask(api)

    assert body["status"] == "pending"
    member = DEV_USERS["eng.member"]
    assert (body["requester_id"], body["requester_department"], body["requester_role"]) == (
        member.user_id,
        "engineering",
        "member",
    )
    assert (body["department"], body["source_type"]) == ("finance", "docs")
    assert body["decided_by"] is body["grant_id"] is None
    [event] = events(db, "access_request_created")
    assert set(event.departments) == {"engineering", "finance"}
    assert event.detail["request_id"] == body["id"]


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({"justification": ""}, 422),
        ({"justification": "   "}, 422),
        ({"justification": " padded"}, 422),
        ({"justification": "x" * 1001}, 422),
        ({"department": "legal"}, 422),  # no such department
        ({"department": "any"}, 422),
        ({"source_type": "any"}, 422),
        ({"max_sensitivity": "restricted"}, 201),  # ignored: the requester never picks it
    ],
)
def test_what_a_request_may_contain(api, fields, status):
    response = api.post(REQUESTS, json=ASK | fields, headers=as_user("eng.member"))
    assert response.status_code == status, response.json()


def test_asking_needs_a_login(api):
    assert api.post(REQUESTS, json=ASK).status_code == 401


# Done when: duplicate and cooldown rules are enforced


def test_one_open_request_per_department_and_source_type(api):
    ask(api)
    again = api.post(REQUESTS, json=ASK, headers=as_user("eng.member"))
    assert again.status_code == 409 and again.json()["code"] == "request_pending"
    # Another source type, or another user, is a different request.
    ask(api, source_type="tickets")
    ask(api, "eng.manager")


def test_the_database_refuses_a_second_open_request_too(api, db):
    first = ask(api)
    row = db.get(models.AccessRequest, first["id"])
    twin = models.AccessRequest(
        requester_id=row.requester_id,
        requester_department=row.requester_department,
        requester_role=Role.MEMBER,
        department="finance",
        source_type=SourceType.DOCS,
        justification="twin",
        status="pending",
    )
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.add(twin)


def test_after_a_denial_the_same_request_waits_seven_days(api, db):
    first = ask(api)
    assert decide(api, first["id"], "deny", note="Ask your manager first.").status_code == 200

    blocked = api.post(REQUESTS, json=ASK, headers=as_user("eng.member"))
    assert blocked.status_code == 409 and blocked.json()["code"] == "request_cooldown"
    ask(api, source_type="tickets")  # other source types aren't blocked

    age(db, first["id"], decided=7.1)
    ask(api)


def test_an_unanswered_request_expires_after_fourteen_days(api, db):
    first = ask(api)
    age(db, first["id"], created=14.1)

    [mine] = api.get(f"{REQUESTS}/mine", headers=as_user("eng.member")).json()
    assert mine["status"] == "expired" and mine["decided_at"] is not None
    [event] = events(db, "access_request_expired")
    assert event.user_id == DEV_USERS["eng.member"].user_id
    assert api.get(f"{REQUESTS}/inbox", headers=as_user("fin.owner")).json() == []
    ask(api)  # an expired request doesn't block a new one
    expired = decide(api, first["id"], "approve")
    assert expired.status_code == 409 and expired.json()["code"] == "request_decided"


def test_a_reader_never_expires_other_peoples_requests(api, db):
    # Loading your own list expires only your own requests (#33 review): an unrelated reader
    # neither changes someone else's rows nor writes events for them.
    stale = ask(api)  # eng.member asks Finance
    age(db, stale["id"], created=14.1)

    assert api.get(f"{REQUESTS}/mine", headers=as_user("fin.member")).json() == []
    db.expire_all()
    assert db.get(models.AccessRequest, stale["id"]).status == "pending"
    assert events(db, "access_request_expired") == []

    # The requester's own list, or the owner's inbox, does expire it.
    assert api.get(f"{REQUESTS}/inbox", headers=as_user("fin.owner")).json() == []
    db.expire_all()
    assert db.get(models.AccessRequest, stale["id"]).status == "expired"
    assert len(events(db, "access_request_expired")) == 1


def test_an_owners_inbox_expires_only_their_own_departments_requests(api, db):
    stale = ask(api, "fin.member", department="engineering")  # Finance asks Engineering
    age(db, stale["id"], created=14.1)

    assert api.get(f"{REQUESTS}/inbox", headers=as_user("fin.owner")).json() == []
    db.expire_all()
    assert db.get(models.AccessRequest, stale["id"]).status == "pending"

    assert api.get(f"{REQUESTS}/inbox", headers=as_user("eng.owner")).json() == []
    db.expire_all()
    assert db.get(models.AccessRequest, stale["id"]).status == "expired"


@pytest.mark.parametrize("action", ["approve", "deny"])
def test_an_expiry_found_by_a_refused_decision_is_kept(api, db, action):
    # The decision is refused (409, already expired), and the request ends with a rollback. The
    # expiry it found was committed first, so the table agrees with the 409 (#33 review).
    stale = ask(api)
    age(db, stale["id"], created=14.1)

    refused = decide(api, stale["id"], action)
    assert refused.status_code == 409 and refused.json()["code"] == "request_decided"
    db.rollback()  # what the API's own session does when a request ends without a commit
    assert db.get(models.AccessRequest, stale["id"]).status == "expired"
    assert len(events(db, "access_request_expired")) == 1


def test_an_owners_own_request_is_not_in_their_inbox(api):
    # They can't decide it ("You can't decide your own request"), so it isn't offered to them.
    ask(api, "fin.owner", source_type="tickets")
    other = ask(api)
    inbox = api.get(f"{REQUESTS}/inbox", headers=as_user("fin.owner")).json()
    assert [r["id"] for r in inbox] == [other["id"]]


def test_a_failure_that_isnt_the_open_request_rule_is_not_reported_as_one(api, db, monkeypatch):
    # A department removed between the check and the insert fails the foreign key. That must not
    # come back as "You already have an open request for this" (#33 review).
    monkeypatch.setattr(
        access_requests, "department_ids", lambda db: ["engineering", "finance", "legal"]
    )
    body = AccessRequestCreate(**(ASK | {"department": "legal"}))
    with pytest.raises(IntegrityError) as error:
        access_requests.create_request(db, DEV_USERS["eng.member"], body)
    assert "fk_access_requests_department" in str(error.value)


def test_a_request_just_under_fourteen_days_is_still_open(api, db):
    first = ask(api)
    age(db, first["id"], created=13.9)
    [inbox] = api.get(f"{REQUESTS}/inbox", headers=as_user("fin.owner")).json()
    assert inbox["id"] == first["id"] and inbox["status"] == "pending"


# Done when: only an owner of the requested department can decide


@pytest.mark.parametrize(
    "user", ["eng.member", "eng.manager", "eng.owner", "fin.member", "fin.manager", "app.admin"]
)
@pytest.mark.parametrize("action", ["approve", "deny"])
def test_only_an_owner_of_the_requested_department_decides(api, db, user, action):
    request = ask(api)
    response = decide(api, request["id"], action, user=user)
    assert response.status_code == 403
    assert db.get(models.AccessRequest, request["id"]).status == "pending"
    assert db.scalar(select(func.count()).select_from(models.Grant)) == 0


def test_an_owner_cannot_decide_their_own_request(api):
    own = ask(api, "fin.owner", source_type="tickets")
    assert decide(api, own["id"], "approve").status_code == 403


def test_an_unknown_request_is_not_found(api):
    for request_id in ["00000000-0000-0000-0000-000000000000", "not-a-uuid"]:
        assert decide(api, request_id, "approve").status_code == 404


# Done when: an approval produces a grant that takes effect on the next question


def test_approval_creates_a_named_user_grant_that_takes_effect_on_the_next_question(api, db):
    member = DEV_USERS["eng.member"]
    assert not scope_for(db, member).allows("finance", SourceType.DOCS, Sensitivity.INTERNAL)
    request = ask(api)

    response = decide(api, request["id"], "approve", note="Until the export is fixed.")

    assert response.status_code == 200, response.json()
    body = response.json()
    assert body["status"] == "approved" and body["note"] == "Until the export is fixed."
    assert body["decided_by"] == DEV_USERS["fin.owner"].user_id and body["grant_id"]
    grant = db.get(models.Grant, body["grant_id"])
    assert grant.grantee_user_id == member.user_id and grant.grantee_department is None
    assert (grant.owning_department, grant.source_type) == ("finance", SourceType.DOCS)
    assert grant.max_sensitivity == Sensitivity.INTERNAL  # the default
    assert timedelta(days=29) < grant.expires_at - datetime.now(UTC) <= timedelta(days=30)
    # The next question resolves a fresh scope, which now holds the pool, and only that one.
    scope = scope_for(db, member)
    assert scope.allows("finance", SourceType.DOCS, Sensitivity.INTERNAL)
    assert not scope.allows("finance", SourceType.DOCS, Sensitivity.RESTRICTED)
    assert not scope.allows("finance", SourceType.TICKETS, Sensitivity.INTERNAL)
    assert not scope_for(db, DEV_USERS["eng.manager"]).allows(
        "finance", SourceType.DOCS, Sensitivity.INTERNAL
    )
    # Audited twice: the grant (M4-01) and the approval.
    assert len(events(db, "grant_created")) == 1
    [approved] = events(db, "access_request_approved")
    assert approved.detail["grant_id"] == body["grant_id"]


def test_the_owner_chooses_the_level_and_expiry(api, db):
    request = ask(api)
    body = decide(
        api, request["id"], "approve", max_sensitivity="restricted", expires_at=IN_3_DAYS
    ).json()
    grant = db.get(models.Grant, body["grant_id"])
    assert grant.max_sensitivity == Sensitivity.RESTRICTED
    assert grant.expires_at < datetime.now(UTC) + timedelta(days=4)


@pytest.mark.parametrize(
    "decision",
    [
        {"max_sensitivity": "public"},  # public needs no grant
        {"expires_at": "2020-01-01T00:00:00+00:00"},  # already over
        {"expires_at": "2099-01-01T00:00:00"},  # no time zone
        {"note": "x" * 1001},
    ],
)
def test_an_approval_that_cant_become_a_grant_changes_nothing(api, db, decision):
    request = ask(api)
    response = decide(api, request["id"], "approve", **decision)
    assert response.status_code == 422
    db.rollback()  # what the API's session does with uncommitted work when the request ends
    assert db.get(models.AccessRequest, request["id"]).status == "pending"
    assert db.scalar(select(func.count()).select_from(models.Grant)) == 0


def test_a_decided_request_cannot_be_decided_again(api):
    request = ask(api)
    assert decide(api, request["id"], "approve").status_code == 200
    for action in ("approve", "deny"):
        again = decide(api, request["id"], action)
        assert again.status_code == 409 and again.json()["code"] == "request_decided"


def test_denying_records_the_owner_and_the_reason(api, db):
    request = ask(api)
    body = decide(api, request["id"], "deny", note="Not needed for your role.").json()
    assert (body["status"], body["note"], body["grant_id"]) == (
        "denied",
        "Not needed for your role.",
        None,
    )
    assert body["decided_by"] == DEV_USERS["fin.owner"].user_id
    [event] = events(db, "access_request_denied")
    assert set(event.departments) == {"engineering", "finance"}


# Lists


def test_the_inbox_holds_the_departments_pending_requests_oldest_first(api, db):
    # One test is one transaction, where now() never moves: age the first so the order shows.
    first = ask(api)
    age(db, first["id"], created=0.1)
    second = ask(api, "eng.manager")
    ask(api, "fin.member", department="engineering")  # for Engineering's owners, not Finance's
    decided = ask(api, source_type="tickets")
    decide(api, decided["id"], "deny")

    inbox = api.get(f"{REQUESTS}/inbox", headers=as_user("fin.owner")).json()
    assert [r["id"] for r in inbox] == [first["id"], second["id"]]
    assert inbox[0]["justification"] == ASK["justification"]


@pytest.mark.parametrize("user", ["eng.member", "fin.manager", "app.admin"])
def test_only_owners_have_an_inbox(api, user):
    assert api.get(f"{REQUESTS}/inbox", headers=as_user(user)).status_code == 403


def test_mine_lists_only_my_own_requests_newest_first(api, db):
    older = ask(api)
    age(db, older["id"], created=1)
    newer = ask(api, source_type="tickets")
    ask(api, "eng.manager")

    mine = api.get(f"{REQUESTS}/mine", headers=as_user("eng.member")).json()
    assert [r["id"] for r in mine] == [newer["id"], older["id"]]


# The database keeps a request's shape


@pytest.mark.parametrize(
    "change",
    [
        {"status": "approved"},  # approved without a grant
        {"status": "denied"},  # decided without a time or a decider
        {"status": "unknown"},
        {"justification": ""},
    ],
)
def test_the_table_refuses_a_malformed_request(api, db, change):
    request = ask(api)
    with pytest.raises(IntegrityError):
        with db.begin_nested():
            db.execute(
                update(models.AccessRequest)
                .where(models.AccessRequest.id == request["id"])
                .values(**change)
            )


def test_the_api_login_can_use_the_table(db):
    """Migration 0004's default privileges cover tables added later, like this one."""
    granted = db.scalar(
        text("SELECT has_table_privilege('capybara_app', 'access_requests', 'INSERT, UPDATE')")
    )
    assert granted
