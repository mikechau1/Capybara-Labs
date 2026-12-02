"""Issue #56: the document viewer. A whole document, only for users whose scope allows its pool.

Every refusal looks the same as an id that doesn't exist (404), so an id can't be probed. Each
view is an audit event.
"""

import uuid

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from app.modules.audit.models import AuditEvent
from app.modules.auth.dev_users import DEV_USERS
from app.modules.policies.scope import Scope
from app.modules.policies.service import scope_for
from app.modules.retrieval.documents import read_document
from app.modules.retrieval.router import NOT_FOUND
from app.modules.sources.models import Document
from app.shared.types import Pool, Sensitivity, SourceType
from tests import factories as make
from tests.conftest import as_user

PARTS = ["Q4 vendor payments are on hold.", "Held: 37 invoices, 412,800 dollars."]


def _doc(db: Session, department: str, sensitivity: Sensitivity, title: str = "Hold note"):
    for known in ("engineering", "finance"):  # every demo user's department exists
        make.department(db, known)
    src = make.source(db, department, SourceType.DOCS)
    doc = make.document(db, src, sensitivity=sensitivity, title=title)
    doc.link = f"seed/docs/{department}/{sensitivity.value}/hold.md"
    for position, part in enumerate(PARTS):
        make.chunk(db, doc, part, position=position)
    db.flush()
    return doc


@pytest.fixture
def finance_internal(db: Session):
    return _doc(db, "finance", Sensitivity.INTERNAL)


def view(client, doc_id, user: str):
    return client.get(f"/api/v1/documents/{doc_id}", headers=as_user(user))


def events(db: Session) -> list[AuditEvent]:
    return list(
        db.scalars(
            select(AuditEvent)
            .where(AuditEvent.type == "document_viewed")
            .execution_options(populate_existing=True)
        )
    )


# Who may read it


def test_a_reader_of_its_pool_gets_the_whole_document(db, db_client, finance_internal):
    response = view(db_client, finance_internal.id, "fin.member")
    assert response.status_code == 200
    body = response.json()
    assert body["text"] == "\n\n".join(PARTS)  # every chunk, in order
    assert (body["title"], body["department"], body["source_type"], body["sensitivity"]) == (
        "Hold note",
        "finance",
        "docs",
        "internal",
    )
    assert body["link"] == "seed/docs/finance/internal/hold.md"


@pytest.mark.parametrize("user", ["eng.member", "eng.owner", "app.admin"])
def test_anyone_outside_its_pool_gets_the_same_404_as_a_missing_id(
    db, db_client, finance_internal, user
):
    refused = view(db_client, finance_internal.id, user)
    missing = view(db_client, uuid.uuid4(), user)
    assert refused.status_code == missing.status_code == 404
    assert refused.json()["detail"] == missing.json()["detail"] == NOT_FOUND
    assert events(db) == []  # nothing was read


@pytest.mark.parametrize("user", ["fin.member", "eng.member"])
def test_restricted_is_for_its_own_managers_and_owners(db, db_client, user):
    doc = _doc(db, "finance", Sensitivity.RESTRICTED)
    assert view(db_client, doc.id, user).status_code == 404
    assert view(db_client, doc.id, "fin.manager").status_code == 200


def test_public_is_for_everyone(db, db_client):
    doc = _doc(db, "finance", Sensitivity.PUBLIC)
    for user in DEV_USERS:
        assert view(db_client, doc.id, user).status_code == 200, user


def test_a_grant_opens_it_and_is_named_in_the_audit(db, db_client, finance_internal):
    grant = make.grant(
        db, owning_department="finance", grantee_department="engineering",
        source_type=SourceType.DOCS,
    )  # fmt: skip
    db.flush()
    assert view(db_client, finance_internal.id, "eng.member").status_code == 200
    [event] = events(db)
    assert event.grant_ids == [str(grant.id)]


def test_a_deleted_document_is_gone(db, db_client, finance_internal):
    db.execute(update(Document).where(Document.id == finance_internal.id).values(deleted=True))
    db.flush()
    assert view(db_client, finance_internal.id, "fin.member").status_code == 404


@pytest.mark.parametrize("doc_id", ["not-a-uuid", "metric:ticket_count_by_status:finance", "1"])
def test_an_id_that_isnt_a_document_id_is_a_404(db, db_client, finance_internal, doc_id):
    assert view(db_client, doc_id, "fin.member").status_code == 404


def test_the_viewer_needs_a_login(db_client):
    assert db_client.get(f"/api/v1/documents/{uuid.uuid4()}").status_code == 401


# The audit event


def test_each_view_is_audited_with_its_pool_and_chunks(db, db_client, finance_internal):
    view(db_client, finance_internal.id, "fin.member")
    view(db_client, finance_internal.id, "fin.member")
    first, second = events(db)
    assert first.user_id == DEV_USERS["fin.member"].user_id
    assert first.pools_used == [
        {"department": "finance", "source_type": "docs", "sensitivity": "internal"}
    ]
    assert first.detail == {"document_id": str(finance_internal.id)}
    assert len(first.chunks_retrieved) == len(PARTS)
    assert first.departments == ["finance"]  # reader and document both Finance
    assert first.question is None
    assert second.id != first.id  # every view, not only the first


def test_another_departments_view_is_seen_by_the_owning_departments_owner(
    db, db_client, finance_internal
):
    make.grant(
        db, owning_department="finance", grantee_department="engineering",
        source_type=SourceType.DOCS,
    )  # fmt: skip
    db.flush()
    view(db_client, finance_internal.id, "eng.member")
    [event] = events(db)
    assert set(event.departments) == {"engineering", "finance"}  # both owners see it


# read_document itself


def test_only_a_resolved_scope_is_accepted(db, finance_internal):
    with pytest.raises(TypeError):
        read_document(db, frozenset(), str(finance_internal.id))


def test_an_empty_scope_reads_nothing(db, finance_internal):
    assert read_document(db, Scope(pools=frozenset()), str(finance_internal.id)) is None


def test_no_chunk_stays_visible_after_reading(db, finance_internal):
    # The pool declared for row-level security (card ST-01) is cleared again, so nothing that
    # runs later in the transaction sees the document's chunks through it.
    scope = scope_for(db, DEV_USERS["fin.member"])
    assert read_document(db, scope, str(finance_internal.id)) is not None
    assert db.scalar(text("SELECT current_setting('app.scope_pools', true)")) == ""


def test_the_document_is_read_only_through_its_own_pool(db, finance_internal):
    # A scope with another pool of the same department can't read it.
    other = Scope(
        pools=frozenset(
            {Pool(department="finance", source_type=SourceType.TICKETS, sensitivity="internal")}
        )
    )
    assert read_document(db, other, str(finance_internal.id)) is None


# Chat sources carry what the viewer opens


def test_cited_sources_carry_the_id_of_their_document(db):
    from tests.test_chat_pipeline import ask, build_company

    company = build_company(db)
    response = ask(company, "eng.member")
    assert response.sources
    for source in response.sources:
        doc = company.get(Document, uuid.UUID(source.document_id))
        assert doc is not None and doc.title == source.title


def test_a_ticket_count_has_no_document_to_open():
    from app.modules.chat.answering import _viewable

    assert _viewable("metric:ticket_count_by_status:finance") is None
    assert _viewable(str(uuid.UUID(int=1))) == str(uuid.UUID(int=1))


def test_answers_stored_before_the_viewer_still_load():
    from app.modules.chat.schemas import Source

    old = {"number": 1, "title": "T", "department": "finance", "source_type": "docs",
           "link": "seed/docs/x.md", "snippet": "s"}  # fmt: skip
    assert Source.model_validate(old).document_id is None
