"""Card M4-03: GET /audit. Who may read the audit log, and how much of each event they see.

One Engineering question that used a Finance grant (CROSS) is the event that matters most:
Finance's owner sees only its Finance part, Engineering's owner only its Engineering part, and
an app admin all of it.
"""

from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.modules.audit import models
from app.modules.audit.schemas import AuditEvent, AuditEventCreate, ChunkRef
from app.modules.audit.writer import record
from app.modules.auth.dev_users import DEV_USERS
from app.shared.types import Pool, Sensitivity, SourceType
from tests import factories as make
from tests.conftest import as_user

AUDIT = "/api/v1/audit"
QUESTION = "What's blocking the Q4 vendor payments?"
ENG_ONLY_QUESTION = "Where is the payments export runbook?"
DENIED_ONLY_QUESTION = "What are the 2027 compensation bands?"
# Chunk text that must never reach the audit page.
FIN_TEXT = "CANARY-FIN-7731 vendor payments are on hold until the bank change is verified"
ENG_TEXT = "CANARY-ENG-5512 run the export job with the dry-run flag first"

ENG_DOCS = Pool(
    department="engineering", source_type=SourceType.DOCS, sensitivity=Sensitivity.INTERNAL
)
FIN_TICKETS = Pool(
    department="finance", source_type=SourceType.TICKETS, sensitivity=Sensitivity.INTERNAL
)
FIN_RESTRICTED = Pool(
    department="finance", source_type=SourceType.DOCS, sensitivity=Sensitivity.RESTRICTED
)
MARKETING_DOCS = Pool(
    department="marketing", source_type=SourceType.DOCS, sensitivity=Sensitivity.INTERNAL
)

NOT_OWNERS = ["eng.member", "eng.manager", "fin.member", "fin.manager"]


@dataclass
class Log:
    cross: AuditEvent  # Engineering question answered from Engineering docs and Finance tickets
    eng_only: AuditEvent  # Engineering question, Engineering docs only
    grant_created: AuditEvent  # Finance's owner gives Engineering its tickets
    denied_only: AuditEvent  # Finance was only suggested and denied: not Finance's business
    fin_doc: object
    eng_doc: object
    fin_grant: object
    eng_grant: object


def _ref(chunk) -> ChunkRef:
    return ChunkRef(
        chunk_id=chunk.id,
        document_id=chunk.document_id,
        department=chunk.department_id,
        source_type=chunk.source_type,
        sensitivity=chunk.sensitivity,
    )


@pytest.fixture
def log(db: Session) -> Log:
    """Four events, recorded in this order (so `at` increases), on the demo company."""
    fin_doc = make.document(
        db, make.source(db, "finance", SourceType.TICKETS), title="Q4 vendor payments hold"
    )
    eng_doc = make.document(db, make.source(db, "engineering"), title="Payments export runbook")
    fin_chunk, eng_chunk = make.chunk(db, fin_doc, FIN_TEXT), make.chunk(db, eng_doc, ENG_TEXT)
    fin_grant = make.grant(
        db, "finance", grantee_department="engineering", source_type=SourceType.TICKETS
    )
    eng_grant = make.grant(
        db, "engineering", grantee_department="finance", source_type=SourceType.DOCS
    )
    member = DEV_USERS["eng.member"]

    cross = record(
        db,
        AuditEventCreate.by(
            member,
            "chat",
            question=QUESTION,
            pools_searched=[ENG_DOCS, FIN_TICKETS],
            pools_denied=[FIN_RESTRICTED, MARKETING_DOCS],
            pools_used=[ENG_DOCS, FIN_TICKETS],
            chunks_retrieved=[_ref(fin_chunk), _ref(eng_chunk)],
            chunks_cited=[_ref(fin_chunk)],
            grant_ids=[fin_grant.id, eng_grant.id],
        ),
    )
    eng_only = record(
        db,
        AuditEventCreate.by(
            member,
            "chat",
            question=ENG_ONLY_QUESTION,
            pools_searched=[ENG_DOCS],
            pools_used=[ENG_DOCS],
            chunks_retrieved=[_ref(eng_chunk)],
            chunks_cited=[_ref(eng_chunk)],
        ),
    )
    grant_created = record(
        db,
        AuditEventCreate.by(
            DEV_USERS["fin.owner"],
            "grant_created",
            departments=["finance"],
            detail={"grant_id": str(fin_grant.id)},
        ),
    )
    denied_only = record(
        db,
        AuditEventCreate.by(
            member,
            "chat",
            question=DENIED_ONLY_QUESTION,
            pools_searched=[ENG_DOCS],
            pools_denied=[FIN_RESTRICTED],
        ),
    )
    db.commit()
    return Log(cross, eng_only, grant_created, denied_only, fin_doc, eng_doc, fin_grant, eng_grant)


def _get(api: TestClient, user: str, **params) -> list[dict]:
    response = api.get(AUDIT, params=params, headers=as_user(user))
    assert response.status_code == 200, response.text
    return response.json()


def _ids(events: list[dict]) -> list[str]:
    return [e["id"] for e in events]


def _pool(pool: Pool) -> dict:
    return pool.model_dump(mode="json")


def _one(events: list[dict], event: AuditEvent) -> dict:
    [found] = [e for e in events if e["id"] == str(event.id)]
    return found


# Done when: authorization tests for each role


def test_an_app_admin_sees_every_event_whole_newest_first(log: Log, db_client: TestClient):
    events = _get(db_client, "app.admin")
    assert _ids(events) == [
        str(e.id) for e in (log.denied_only, log.grant_created, log.eng_only, log.cross)
    ]
    cross = _one(events, log.cross)
    assert cross["departments"] == ["engineering", "finance"]
    assert cross["pools_searched"] == [_pool(ENG_DOCS), _pool(FIN_TICKETS)]
    assert cross["pools_denied"] == [_pool(FIN_RESTRICTED), _pool(MARKETING_DOCS)]
    assert len(cross["chunks_retrieved"]) == 2
    assert sorted(cross["grant_ids"]) == sorted([str(log.fin_grant.id), str(log.eng_grant.id)])
    assert cross["document_titles"] == {
        str(log.fin_doc.id): "Q4 vendor payments hold",
        str(log.eng_doc.id): "Payments export runbook",
    }


@pytest.mark.parametrize(
    ("owner", "expected"),
    [
        ("eng.owner", ["denied_only", "eng_only", "cross"]),
        # Not denied_only: a pool the planner only suggested never shows Finance the question.
        ("fin.owner", ["grant_created", "cross"]),
    ],
)
def test_an_owner_sees_the_events_that_touched_their_department(
    log: Log, db_client: TestClient, owner: str, expected: list[str]
):
    events = _get(db_client, owner)
    assert _ids(events) == [str(getattr(log, name).id) for name in expected]


@pytest.mark.parametrize("user", NOT_OWNERS)
def test_members_and_managers_are_refused(log: Log, db_client: TestClient, user: str):
    response = db_client.get(AUDIT, headers=as_user(user))
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"
    assert QUESTION not in response.text


def test_the_audit_log_needs_a_login(log: Log, db_client: TestClient):
    assert db_client.get(AUDIT).status_code == 401


def test_a_question_only_denied_to_finance_never_reaches_finance(log: Log, db_client: TestClient):
    for params in ({}, {"department": "finance"}, {"user_id": log.denied_only.user_id}):
        response = db_client.get(AUDIT, params=params, headers=as_user("fin.owner"))
        assert DENIED_ONLY_QUESTION not in response.text


# Done when: an owner viewing a cross-department event sees only their own department's part


def test_finance_owner_sees_only_the_finance_part_of_an_engineering_question(
    log: Log, db_client: TestClient
):
    cross = _one(_get(db_client, "fin.owner"), log.cross)

    assert cross["question"] == QUESTION  # the owners of the departments involved may read it
    assert (cross["user_id"], cross["user_department"]) == (log.cross.user_id, "engineering")
    assert cross["departments"] == ["finance"]
    assert cross["pools_searched"] == [_pool(FIN_TICKETS)]
    assert cross["pools_denied"] == [_pool(FIN_RESTRICTED)]
    assert cross["pools_used"] == [_pool(FIN_TICKETS)]
    assert [c["department"] for c in cross["chunks_retrieved"]] == ["finance"]
    assert [c["document_id"] for c in cross["chunks_cited"]] == [str(log.fin_doc.id)]
    assert cross["grant_ids"] == [str(log.fin_grant.id)]
    assert cross["document_titles"] == {str(log.fin_doc.id): "Q4 vendor payments hold"}


def test_engineering_owner_sees_only_the_engineering_part_of_the_same_question(
    log: Log, db_client: TestClient
):
    cross = _one(_get(db_client, "eng.owner"), log.cross)

    assert cross["departments"] == ["engineering"]
    assert cross["pools_searched"] == cross["pools_used"] == [_pool(ENG_DOCS)]
    assert cross["pools_denied"] == []
    assert [c["department"] for c in cross["chunks_retrieved"]] == ["engineering"]
    assert cross["chunks_cited"] == []
    assert cross["grant_ids"] == [str(log.eng_grant.id)]
    assert cross["document_titles"] == {str(log.eng_doc.id): "Payments export runbook"}
    assert "Q4 vendor payments hold" not in db_client.get(AUDIT, headers=as_user("eng.owner")).text


def test_an_owner_cannot_ask_for_another_departments_events(log: Log, db_client: TestClient):
    response = db_client.get(AUDIT, params={"department": "finance"}, headers=as_user("eng.owner"))
    assert response.status_code == 403
    assert QUESTION not in response.text
    own = _get(db_client, "eng.owner", department="engineering")
    assert _ids(own) == _ids(_get(db_client, "eng.owner"))


# Titles, never text


def test_documents_are_named_by_title_and_chunk_text_never_appears(
    log: Log, db: Session, db_client: TestClient
):
    log.fin_doc.deleted = True  # gone from its source since: the event still names it
    db.commit()
    for user in ("app.admin", "eng.owner", "fin.owner"):
        response = db_client.get(AUDIT, headers=as_user(user))
        assert FIN_TEXT not in response.text and ENG_TEXT not in response.text
        assert "CANARY" not in response.text
    cross = _one(_get(db_client, "fin.owner"), log.cross)
    assert cross["document_titles"] == {str(log.fin_doc.id): "Q4 vendor payments hold"}


def test_an_owner_sees_only_their_department_in_a_ticket_counts_detail(
    db: Session, db_client: TestClient
):
    # A ticket count (card M4-08) names every department it counted in `detail`; an owner
    # sees only their own, as with the pools.
    eng_tickets = Pool(
        department="engineering", source_type=SourceType.TICKETS, sensitivity=Sensitivity.PUBLIC
    )
    metric = {
        "name": "ticket_count_by_department",
        "params": {"status": "open"},
        "departments_counted": ["engineering", "finance"],
    }
    event = record(
        db,
        AuditEventCreate.by(
            DEV_USERS["eng.member"],
            "chat",
            question="How many open tickets does each team have?",
            pools_searched=[eng_tickets, FIN_TICKETS],
            detail={"fell_back": False, "metric": metric},
        ),
    )
    db.commit()

    finance = _one(_get(db_client, "fin.owner"), event)["detail"]
    engineering = _one(_get(db_client, "eng.owner"), event)["detail"]
    assert finance == {"fell_back": False, "metric": metric | {"departments_counted": ["finance"]}}
    assert engineering["metric"]["departments_counted"] == ["engineering"]
    assert _one(_get(db_client, "app.admin"), event)["detail"]["metric"] == metric


def test_an_owner_sees_a_grant_id_in_detail_only_when_their_department_owns_it(
    db: Session, db_client: TestClient
):
    # An approved access request names both departments; its detail names the grant it made,
    # which the requested department owns. The requester's department owner gets that id
    # trimmed from `detail`, as from `grant_ids` (#36 review).
    make.department(db, "engineering")
    make.department(db, "finance")
    fin_grant = make.grant(
        db, "finance", grantee_department="engineering", source_type=SourceType.TICKETS
    )
    detail = {"request_id": "r-1", "source_type": "tickets", "grant_id": str(fin_grant.id)}
    event = record(
        db,
        AuditEventCreate.by(
            DEV_USERS["fin.owner"],
            "access_request_approved",
            departments=["finance", "engineering"],
            detail=detail,
        ),
    )
    db.commit()

    engineering = _one(_get(db_client, "eng.owner"), event)["detail"]
    assert engineering == {"request_id": "r-1", "source_type": "tickets"}
    assert _one(_get(db_client, "fin.owner"), event)["detail"] == detail
    assert _one(_get(db_client, "app.admin"), event)["detail"] == detail


def test_events_without_chunks_have_no_titles(log: Log, db_client: TestClient):
    assert _one(_get(db_client, "app.admin"), log.grant_created)["document_titles"] == {}


# Filters


def test_filter_by_user(log: Log, db_client: TestClient):
    events = _get(db_client, "app.admin", user_id=DEV_USERS["fin.owner"].user_id)
    assert _ids(events) == [str(log.grant_created.id)]
    assert _get(db_client, "app.admin", user_id="nobody") == []


def test_filter_by_department(log: Log, db_client: TestClient):
    events = _get(db_client, "app.admin", department="finance")
    assert _ids(events) == [str(log.grant_created.id), str(log.cross.id)]
    # Admins get whole events, whatever the filter.
    assert _one(events, log.cross)["departments"] == ["engineering", "finance"]
    # Ids are matched as the writer stores them: lowercase.
    assert _ids(_get(db_client, "app.admin", department=" Finance ")) == _ids(events)


def test_filter_by_event_type(log: Log, db_client: TestClient):
    assert _ids(_get(db_client, "app.admin", event_type="grant_created")) == [
        str(log.grant_created.id)
    ]
    assert len(_get(db_client, "app.admin", event_type="chat")) == 3
    assert _get(db_client, "app.admin", event_type="access_request_denied") == []


def test_filter_by_time_range_since_inclusive_until_exclusive(log: Log, db_client: TestClient):
    start = log.eng_only.at
    since = _get(db_client, "app.admin", since=start.isoformat())
    assert _ids(since) == [str(e.id) for e in (log.denied_only, log.grant_created, log.eng_only)]
    until = _get(db_client, "app.admin", until=start.isoformat())
    assert _ids(until) == [str(log.cross.id)]
    window = _get(
        db_client, "app.admin", since=start.isoformat(), until=log.denied_only.at.isoformat()
    )
    assert _ids(window) == [str(log.grant_created.id), str(log.eng_only.id)]
    # The same instant written in another timezone is the same instant.
    other_zone = start.astimezone(ZoneInfo("America/Los_Angeles"))
    assert _ids(_get(db_client, "app.admin", since=other_zone.isoformat())) == _ids(since)


def test_filters_combine(log: Log, db_client: TestClient):
    events = _get(
        db_client, "fin.owner", event_type="chat", user_id=DEV_USERS["eng.member"].user_id
    )
    assert _ids(events) == [str(log.cross.id)]


def test_limit_keeps_the_newest(log: Log, db_client: TestClient):
    assert _ids(_get(db_client, "app.admin", limit=2)) == [
        str(log.denied_only.id),
        str(log.grant_created.id),
    ]


@pytest.mark.parametrize(
    "query",
    [
        "since=2026-12-01T10:00:00",  # no timezone
        "until=2026-12-01",
        "limit=0",
        "limit=501",
        "event_type=deleted_everything",
        "department=Fin%20ance",
        "department=",
        "user_id=",
        "user_id=" + quote("eng\x00member"),
        "user_id=" + "x" * 256,
    ],
)
def test_bad_filters_are_refused(log: Log, db_client: TestClient, query: str):
    response = db_client.get(f"{AUDIT}?{query}", headers=as_user("app.admin"))
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "validation_error"


def test_a_time_range_that_ends_before_it_starts_is_refused(log: Log, db_client: TestClient):
    later = log.denied_only.at
    response = db_client.get(
        AUDIT,
        params={"since": later.isoformat(), "until": (later - timedelta(hours=1)).isoformat()},
        headers=as_user("app.admin"),
    )
    assert response.status_code == 422
    assert "starts after it ends" in response.json()["detail"]


def test_an_empty_log_reads_as_empty(db_client: TestClient):
    assert _get(db_client, "app.admin") == []
    assert _get(db_client, "fin.owner") == []


# Reading is read-only, and works under the API's limited login


def test_reading_records_nothing(log: Log, db: Session, db_client: TestClient):
    def count() -> int:
        return db.scalar(select(func.count()).select_from(models.AuditEvent))

    before = count()
    _get(db_client, "app.admin")
    _get(db_client, "fin.owner")
    assert count() == before


def test_the_apis_limited_login_can_read_it(log: Log, db: Session, db_client: TestClient):
    db.execute(text("SET LOCAL ROLE capybara_app"))  # undone by the test's rollback
    assert db.scalar(text("SELECT current_user")) == "capybara_app"
    assert _one(_get(db_client, "fin.owner"), log.cross)["grant_ids"] == [str(log.fin_grant.id)]
    assert len(_get(db_client, "app.admin")) == 4
