"""Card M4-01: the grants API. Who may list, create and revoke grants, what each change records
in the audit log, and that a change counts on the very next question."""

import threading
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select, text
from sqlalchemy.orm import Session

from app.modules.audit import models as audit_models
from app.modules.auth.dev_users import DEV_USERS
from app.modules.policies import models, service
from app.modules.policies.service import scope_for
from app.shared.errors import ApiError
from app.shared.types import Sensitivity, SourceType
from tests import factories as make
from tests.conftest import as_user
from tests.test_conventions import assert_error_shape

GRANTS = "/api/v1/grants"
IN_30_DAYS = (datetime.now(UTC) + timedelta(days=30)).isoformat()

# G1 from the design: Finance lets managers from any department read Finance tickets up to
# internal. Sent by a Finance owner, so nothing in it names Finance.
G1 = {
    "grantee_department": "any",
    "grantee_min_role": "manager",
    "source_type": "tickets",
    "max_sensitivity": "internal",
}

NOT_OWNERS = ["eng.member", "eng.manager", "fin.member", "fin.manager"]
EVERYONE = [*NOT_OWNERS, "eng.owner", "fin.owner", "app.admin"]


@pytest.fixture
def api(db: Session, db_client: TestClient) -> TestClient:
    """The API on a database that has the demo company's two departments, committed as they
    would be on a real stack."""
    make.department(db, "engineering")
    make.department(db, "finance")
    db.commit()
    return db_client


def _revoke(grant_id: object) -> str:
    return f"{GRANTS}/{grant_id}/revoke"


def _grant_count(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(models.Grant))


def _events(db: Session) -> list[audit_models.AuditEvent]:
    """In the order they were recorded. Without ORDER BY, Postgres may return rows in any order."""
    event = audit_models.AuditEvent
    return list(db.scalars(select(event).order_by(event.at, event.id)))


def _request_ends(db: Session) -> None:
    """What the API's own session does when a request ends: anything not committed is gone.
    The tests share one session with the API, so they have to say so themselves."""
    db.rollback()


# Who may list


@pytest.mark.parametrize("username", NOT_OWNERS)
def test_members_and_managers_cannot_list_grants(api: TestClient, db: Session, username: str):
    make.grant(db, DEV_USERS[username].department)

    assert_error_shape(api.get(GRANTS, headers=as_user(username)), 403, "forbidden")


def test_an_owner_lists_only_their_own_departments_grants(api: TestClient, db: Session):
    finance = make.grant(db, "finance")
    engineering = make.grant(db, "engineering")

    for username, own in [("fin.owner", finance), ("eng.owner", engineering)]:
        response = api.get(GRANTS, headers=as_user(username))
        assert response.status_code == 200
        assert [g["id"] for g in response.json()] == [str(own.id)]


def test_an_admin_lists_every_departments_grants(api: TestClient, db: Session):
    grants = {str(make.grant(db, "finance").id), str(make.grant(db, "engineering").id)}

    response = api.get(GRANTS, headers=as_user("app.admin"))

    assert response.status_code == 200
    assert {g["id"] for g in response.json()} == grants


def test_a_revoked_grant_stays_in_the_list(api: TestClient, db: Session):
    active, revoked = make.grant(db, "finance"), make.grant(db, "finance")
    assert api.post(_revoke(revoked.id), headers=as_user("fin.owner")).status_code == 200

    listed = {g["id"]: g for g in api.get(GRANTS, headers=as_user("fin.owner")).json()}

    assert listed.keys() == {str(active.id), str(revoked.id)}
    assert listed[str(active.id)]["revoked_at"] is None
    assert listed[str(revoked.id)]["revoked_at"] is not None


# Who may create


@pytest.mark.parametrize("username", [*NOT_OWNERS, "app.admin"])
def test_only_owners_create_grants(api: TestClient, db: Session, username: str):
    """Members and managers never; an app admin neither, or the admin flag would be a way to
    hand out data."""
    response = api.post(GRANTS, json=G1, headers=as_user(username))

    assert_error_shape(response, 403, "forbidden")
    assert _grant_count(db) == 0
    assert _events(db) == []


@pytest.mark.parametrize(
    ("username", "department", "user_id"),
    [
        ("fin.owner", "finance", DEV_USERS["fin.owner"].user_id),
        ("eng.owner", "engineering", DEV_USERS["eng.owner"].user_id),
    ],
)
def test_an_owner_creates_a_grant_for_their_own_department(
    api: TestClient, db: Session, username: str, department: str, user_id: str
):
    response = api.post(GRANTS, json=G1, headers=as_user(username))
    _request_ends(db)  # the grant was committed, so it is still there

    assert response.status_code == 201
    body = response.json()
    assert body["owning_department"] == department
    assert body["created_by"] == user_id
    assert body["grantee_department"] is None  # "any"
    assert body["grantee_min_role"] == "manager"
    assert body["source_type"] == "tickets"
    assert body["max_sensitivity"] == "internal"
    assert body["revoked_at"] is None
    row = db.get(models.Grant, UUID(body["id"]))
    assert (row.owning_department, row.created_by) == (department, user_id)


def test_the_owning_department_and_creator_cannot_be_chosen(api: TestClient, db: Session):
    """An owner can't create a grant over another department's data by naming it."""
    body = G1 | {"owning_department": "engineering", "created_by": DEV_USERS["eng.owner"].user_id}

    response = api.post(GRANTS, json=body, headers=as_user("fin.owner"))

    assert response.status_code == 201
    [row] = db.scalars(select(models.Grant))
    assert (row.owning_department, row.created_by) == ("finance", DEV_USERS["fin.owner"].user_id)


def test_a_grant_to_one_named_user_and_a_restricted_one_that_expires(api: TestClient):
    named = {"grantee_user_id": DEV_USERS["eng.member"].user_id, "source_type": "docs"}
    restricted = G1 | {"max_sensitivity": "restricted", "expires_at": IN_30_DAYS}

    for body in [named | {"max_sensitivity": "internal"}, restricted]:
        response = api.post(GRANTS, json=body, headers=as_user("fin.owner"))
        assert response.status_code == 201, response.json()
    assert response.json()["expires_at"] is not None


@pytest.mark.parametrize(
    "body",
    [
        G1 | {"max_sensitivity": "restricted"},  # restricted must expire
        G1 | {"max_sensitivity": "public"},  # public needs no grant
        {k: v for k, v in G1.items() if k != "source_type"},  # breadth not stated
        {k: v for k, v in G1.items() if k != "grantee_department"},
        G1 | {"grantee_user_id": DEV_USERS["eng.member"].user_id},  # a role and a named user
        G1 | {"expires_at": "2020-01-01T00:00:00+00:00"},  # already over
        G1 | {"expires_at": "2099-01-01T00:00:00"},  # no time zone
        G1 | {"grantee_min_role": "ceo"},
        [G1],  # not an object
    ],
)
def test_a_malformed_grant_is_refused_and_nothing_is_saved(api: TestClient, db: Session, body):
    response = api.post(GRANTS, json=body, headers=as_user("fin.owner"))

    assert_error_shape(response, 422, "validation_error")
    assert _grant_count(db) == 0
    assert _events(db) == []


def test_a_grant_to_a_department_that_does_not_exist_is_refused(api: TestClient, db: Session):
    body = G1 | {"grantee_department": "marketing"}

    response = api.post(GRANTS, json=body, headers=as_user("fin.owner"))

    assert "marketing" in assert_error_shape(response, 422, "unknown_department")["detail"]
    assert _grant_count(db) == 0
    assert _events(db) == []


def test_an_owner_of_an_unregistered_department_is_told_so(db: Session, db_client: TestClient):
    """Before the seed has run there are no departments. A clear refusal, not a 500 from the
    foreign key."""
    response = db_client.post(GRANTS, json=G1, headers=as_user("fin.owner"))

    assert "finance" in assert_error_shape(response, 409, "unknown_department")["detail"]
    assert _grant_count(db) == 0


# Who may revoke


@pytest.mark.parametrize("username", NOT_OWNERS)
def test_members_and_managers_cannot_revoke(api: TestClient, db: Session, username: str):
    grant = make.grant(db, DEV_USERS[username].department)

    assert_error_shape(api.post(_revoke(grant.id), headers=as_user(username)), 403, "forbidden")
    assert db.get(models.Grant, grant.id).revoked_at is None
    assert _events(db) == []


def test_an_owner_cannot_revoke_another_departments_grant(api: TestClient, db: Session):
    grant = make.grant(db, "finance")

    response = api.post(_revoke(grant.id), headers=as_user("eng.owner"))

    assert_error_shape(response, 403, "forbidden")
    assert db.get(models.Grant, grant.id).revoked_at is None
    assert _events(db) == []


@pytest.mark.parametrize("username", ["fin.owner", "app.admin"])
def test_the_owner_and_any_admin_revoke_a_grant(api: TestClient, db: Session, username: str):
    """The admin here works in Engineering: revoking is their off switch for every department."""
    grant = make.grant(db, "finance")

    response = api.post(_revoke(grant.id), headers=as_user(username))
    _request_ends(db)  # the revoke was committed, so it is still there

    assert response.status_code == 200
    assert response.json()["id"] == str(grant.id)
    assert response.json()["revoked_at"] is not None
    row = db.get(models.Grant, grant.id)  # a soft delete: the row stays
    assert row.revoked_at is not None and row.revoked_at >= row.created_at


def test_revoking_twice_is_a_conflict(api: TestClient, db: Session):
    grant = make.grant(db, "finance")
    first = api.post(_revoke(grant.id), headers=as_user("fin.owner"))

    second = api.post(_revoke(grant.id), headers=as_user("app.admin"))

    assert_error_shape(second, 409, "grant_revoked")
    # The first revoke's time stands.
    first_time = datetime.fromisoformat(first.json()["revoked_at"])
    assert db.get(models.Grant, grant.id).revoked_at == first_time
    assert [e.type for e in _events(db)] == ["grant_revoked"]  # the refused one isn't recorded


def test_revoking_a_grant_that_does_not_exist_is_not_found(api: TestClient, db: Session):
    make.grant(db, "finance")

    response = api.post(_revoke(uuid4()), headers=as_user("fin.owner"))

    assert_error_shape(response, 404, "not_found")
    assert _events(db) == []


@pytest.mark.parametrize("username", NOT_OWNERS)
def test_someone_who_may_not_revoke_cannot_probe_for_grant_ids(api: TestClient, username: str):
    """Refused before the grant is looked up, so the answer is the same for any id."""
    assert api.post(_revoke(uuid4()), headers=as_user(username)).status_code == 403


@pytest.mark.parametrize("headers", [{}, as_user("nobody")])
def test_every_grants_endpoint_needs_a_known_user(api: TestClient, db: Session, headers: dict):
    grant = make.grant(db, "finance")

    assert api.get(GRANTS, headers=headers).status_code == 401
    assert api.post(GRANTS, json=G1, headers=headers).status_code == 401
    assert api.post(_revoke(grant.id), headers=headers).status_code == 401
    assert _grant_count(db) == 1
    assert db.get(models.Grant, grant.id).revoked_at is None


# The audit log


def test_creating_and_revoking_each_write_one_audit_event(api: TestClient, db: Session):
    grant_id = api.post(GRANTS, json=G1, headers=as_user("fin.owner")).json()["id"]
    [created] = _events(db)

    assert api.post(_revoke(grant_id), headers=as_user("app.admin")).status_code == 200
    [revoked] = [e for e in _events(db) if e.id != created.id]

    assert (created.type, created.user_id) == ("grant_created", DEV_USERS["fin.owner"].user_id)
    assert (created.user_department, created.user_role) == ("finance", "owner")
    assert created.user_is_admin is False
    assert (revoked.type, revoked.user_id) == ("grant_revoked", DEV_USERS["app.admin"].user_id)
    assert (revoked.user_department, revoked.user_is_admin) == ("engineering", True)
    for event in (created, revoked):
        # The owning department, so Finance's owner sees both on the audit page (M4-03), the
        # admin's revoke included.
        assert event.departments == ["finance"]
        assert event.detail == {"grant_id": grant_id}


def _audit_log_is_down(*args: object, **kwargs: object) -> None:
    raise RuntimeError("the audit log is down")


def test_a_grant_is_not_created_without_its_audit_event(api: TestClient, db: Session, monkeypatch):
    monkeypatch.setattr(service, "record", _audit_log_is_down)

    response = api.post(GRANTS, json=G1, headers=as_user("fin.owner"))
    _request_ends(db)

    assert_error_shape(response, 500, "internal_error")
    assert _grant_count(db) == 0


def test_a_grant_is_not_revoked_without_its_audit_event(api: TestClient, db: Session, monkeypatch):
    grant = make.grant(db, "finance")
    db.commit()
    monkeypatch.setattr(service, "record", _audit_log_is_down)

    response = api.post(_revoke(grant.id), headers=as_user("fin.owner"))
    _request_ends(db)

    assert_error_shape(response, 500, "internal_error")
    assert db.get(models.Grant, grant.id).revoked_at is None


# A change counts on the very next question


def _reads_finance_tickets(db: Session, username: str, level: Sensitivity) -> bool:
    return scope_for(db, DEV_USERS[username]).allows("finance", SourceType.TICKETS, level)


def test_a_new_or_revoked_grant_affects_the_very_next_question(api: TestClient, db: Session):
    """The design's worked example, through the API: an Engineering manager gains Finance
    internal tickets and an Engineering member does not."""
    assert not _reads_finance_tickets(db, "eng.manager", Sensitivity.INTERNAL)

    grant_id = api.post(GRANTS, json=G1, headers=as_user("fin.owner")).json()["id"]

    manager = scope_for(db, DEV_USERS["eng.manager"])
    assert manager.allows("finance", SourceType.TICKETS, Sensitivity.INTERNAL)
    assert manager.grant_ids == {grant_id}
    assert not manager.allows("finance", SourceType.TICKETS, Sensitivity.RESTRICTED)
    assert not manager.allows("finance", SourceType.DOCS, Sensitivity.INTERNAL)
    assert not _reads_finance_tickets(db, "eng.member", Sensitivity.INTERNAL)

    assert api.post(_revoke(grant_id), headers=as_user("fin.owner")).status_code == 200

    assert not _reads_finance_tickets(db, "eng.manager", Sensitivity.INTERNAL)


def test_a_grant_to_a_named_user_reaches_only_that_user(api: TestClient, db: Session):
    body = {
        "grantee_user_id": DEV_USERS["eng.member"].user_id,
        "source_type": "tickets",
        "max_sensitivity": "internal",
    }

    assert api.post(GRANTS, json=body, headers=as_user("fin.owner")).status_code == 201

    assert _reads_finance_tickets(db, "eng.member", Sensitivity.INTERNAL)
    assert not _reads_finance_tickets(db, "eng.manager", Sensitivity.INTERNAL)


# The database


def test_the_apis_limited_database_role_can_do_all_of_it(api: TestClient, db: Session):
    """The API connects as a member of `capybara_app` (card M3-07), not as the owner the other
    tests run as."""
    db.execute(text("SET LOCAL ROLE capybara_app"))

    created = api.post(GRANTS, json=G1, headers=as_user("fin.owner"))
    revoked = api.post(_revoke(created.json()["id"]), headers=as_user("fin.owner"))
    listed = api.get(GRANTS, headers=as_user("fin.owner"))

    assert db.scalar(text("SELECT current_user")) == "capybara_app"
    assert (created.status_code, revoked.status_code, listed.status_code) == (201, 200, 200)
    # Both events, in any order: they share one timestamp and the query has no ORDER BY.
    assert sorted(e.type for e in _events(db)) == ["grant_created", "grant_revoked"]


def test_two_revokes_at_once_give_one_success_and_one_conflict(db_engine: Engine, monkeypatch):
    """Two real connections, so this commits and cleans up after itself. The second revoke waits
    for the first, then finds nothing left to revoke: a 409, not the trigger's error."""
    # Audit events can never be deleted, so this test would leave them behind for every later
    # test. They are covered above; here only the revoke itself runs.
    monkeypatch.setattr(service, "record", lambda *args, **kwargs: None)
    admin = DEV_USERS["app.admin"]
    with db_engine.begin() as c:
        c.execute(text("INSERT INTO departments (id, name) VALUES ('race-dept', 'Race')"))
        grant_id = c.scalar(
            text(
                "INSERT INTO grants (owning_department, grantee_min_role, max_sensitivity,"
                " created_by) VALUES ('race-dept', 'member', 'internal', 'owner') RETURNING id"
            )
        )
    outcome: list[object] = []
    finished = threading.Event()

    def second_revoke() -> None:
        try:
            with Session(db_engine) as other:
                outcome.append(service.revoke_grant(other, admin, grant_id))
                other.commit()
        except Exception as exc:  # checked below
            outcome.append(exc)
        finished.set()

    try:
        with Session(db_engine) as first:
            service.revoke_grant(first, admin, grant_id)  # holds the row until it commits
            thread = threading.Thread(target=second_revoke)
            thread.start()
            waited = not finished.wait(1.0)
            first.commit()
        thread.join(10)

        assert waited, "the second revoke did not wait for the first"
        [refused] = outcome
        assert isinstance(refused, ApiError), refused
        assert (refused.status_code, refused.code) == (409, "grant_revoked")
    finally:
        with db_engine.begin() as c:  # grants can't be deleted, except by the owner on purpose
            c.execute(text("ALTER TABLE grants DISABLE TRIGGER grants_only_revoke"))
            c.execute(text("DELETE FROM grants WHERE owning_department = 'race-dept'"))
            c.execute(text("ALTER TABLE grants ENABLE TRIGGER grants_only_revoke"))
            c.execute(text("DELETE FROM departments WHERE id = 'race-dept'"))
