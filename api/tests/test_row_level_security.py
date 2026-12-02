"""Card ST-01: row-level security on chunks, a second layer under the retrieval gateway.

The test database login is the table owner, which row security doesn't limit, so each test
switches to the API's role (`SET LOCAL ROLE capybara_app`) once its data is in place. The role
change ends with the test's transaction. The ingestion test, which needs real commits, uses
`SET ROLE` on a connection of its own instead, closed at the end. (Under the `db` fixture the
pipeline's commits are savepoints, so maintenance it switched on stays on for the rest of the
test: don't check what the API role sees after ingesting there.)
"""

import random
import uuid
from itertools import combinations

import pytest
from sqlalchemy import create_engine, delete, select, text, true, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.modules.retrieval import gateway
from app.modules.sources import pipeline
from app.modules.sources.models import (
    Chunk,
    Department,
    Document,
    Source,
    allow_chunk_maintenance,
    keep_chunk_maintenance,
    stop_chunk_maintenance,
)
from app.shared.types import Sensitivity
from tests import factories as make
from tests.test_ingestion import FakeConnector, item
from tests.test_retrieval_gateway import (
    ALL_POOLS,
    ENG_DOCS_INTERNAL,
    ENG_DOCS_PUBLIC,
    FIN_DOCS_INTERNAL,
    FIN_DOCS_RESTRICTED,
    Corpus,
    find,
    scope_of,
)

QUERY = "vendor payments hold"


def as_api(db: Session) -> None:
    db.execute(text("SET LOCAL ROLE capybara_app"))


def as_owner(db: Session) -> None:
    db.execute(text("RESET ROLE"))


def visible_chunks(db: Session) -> int:
    return db.scalar(text("SELECT count(*) FROM chunks"))


@pytest.fixture
def no_gateway_filter(monkeypatch):
    """The gateway's own WHERE filter removed: every pool passes it."""
    monkeypatch.setattr(gateway, "_allowed", lambda pools: true())


@pytest.fixture
def company(db: Session) -> Corpus:
    corpus = Corpus(db)
    for where in (ENG_DOCS_PUBLIC, ENG_DOCS_INTERNAL, FIN_DOCS_INTERNAL, FIN_DOCS_RESTRICTED):
        corpus.add(where, f"Vendor payments hold note for {where.department} {where.sensitivity}")
    return corpus


# Done when: with the gateway filter removed, the database still returns nothing outside scope


def test_with_the_gateway_filter_removed_the_database_still_keeps_to_the_scope(
    db: Session, company, no_gateway_filter
):
    as_api(db)
    hits = find(db, scope_of(ENG_DOCS_PUBLIC), QUERY)
    assert {h.pool for h in hits} == {ENG_DOCS_PUBLIC}


def test_the_filter_removal_is_real_the_owner_sees_everything(
    db: Session, company, no_gateway_filter
):
    # The control: without row security (the owner login) the sabotaged gateway leaks.
    hits = find(db, scope_of(ENG_DOCS_PUBLIC), QUERY)
    assert FIN_DOCS_RESTRICTED in {h.pool for h in hits}


def test_over_random_scopes_the_database_alone_keeps_every_result_in_scope(
    db: Session, no_gateway_filter
):
    corpus = Corpus(db)
    for where in ALL_POOLS:
        corpus.add(where, f"Vendor payments hold in {where.department} {where.source_type}")
    as_api(db)
    rng = random.Random(1)
    for _ in range(60):
        pools = rng.sample(ALL_POOLS, rng.randint(1, 6))
        hits = find(db, scope_of(*pools), QUERY, k=50)
        assert {h.pool for h in hits} <= set(pools)
        assert len(hits) == len(pools)  # one chunk per pool, all of them reachable


# Fails closed


def test_without_declared_pools_the_api_role_sees_no_chunks(db: Session, company):
    assert visible_chunks(db) == 4  # the owner
    as_api(db)
    assert visible_chunks(db) == 0


def test_the_declared_pools_are_cleared_after_each_search(db: Session, company):
    as_api(db)
    assert find(db, scope_of(ENG_DOCS_PUBLIC, FIN_DOCS_INTERNAL), QUERY)
    assert visible_chunks(db) == 0


def test_declared_pools_last_only_until_the_transaction_ends(db_engine):
    # A connection of its own, so the transaction can really commit.
    with db_engine.connect() as connection, Session(bind=connection) as session:
        gateway._declare_pools(session, frozenset({ENG_DOCS_PUBLIC}))
        assert session.scalar(text("SELECT current_setting('app.scope_pools', true)"))
        session.commit()
        assert not session.scalar(text("SELECT current_setting('app.scope_pools', true)"))


@pytest.mark.parametrize("for_the_session", [False, True])
def test_chunk_maintenance_never_widens_a_search(
    db: Session, company, no_gateway_filter, for_the_session: bool
):
    as_api(db)
    if for_the_session:  # e.g. a non-local SET left on a pooled connection
        db.execute(text("SELECT set_config('app.chunk_maintenance', 'on', false)"))
    else:
        allow_chunk_maintenance(db)
    hits = find(db, scope_of(ENG_DOCS_PUBLIC), QUERY)
    assert {h.pool for h in hits} == {ENG_DOCS_PUBLIC}
    db.execute(text("RESET app.chunk_maintenance"))


def test_keep_chunk_maintenance_lasts_across_commits(db_engine):
    with db_engine.connect() as connection, Session(bind=connection) as session:
        keep_chunk_maintenance(session)
        setting = text("SELECT current_setting('app.chunk_maintenance', true)")
        for _ in range(3):
            assert session.scalar(setting) == "on"
            session.commit()
    with db_engine.connect() as connection, Session(bind=connection) as other:
        assert other.scalar(setting) != "on"  # only the session it was kept for


def test_keeping_chunk_maintenance_twice_adds_one_listener(db: Session):
    keep_chunk_maintenance(db)
    keep_chunk_maintenance(db)
    names = [getattr(fn, "__name__", "") for fn in db.dispatch.after_begin]
    assert names.count("_switch_on") == 1


def test_stopping_chunk_maintenance_ends_it_from_the_next_transaction(db_engine):
    with db_engine.connect() as connection, Session(bind=connection) as session:
        keep_chunk_maintenance(session)
        session.commit()
        stop_chunk_maintenance(session)
        stop_chunk_maintenance(session)  # twice is harmless
        session.commit()
        assert session.scalar(text("SELECT current_setting('app.chunk_maintenance', true)")) != "on"


@pytest.mark.parametrize("department", ["x,finance/docs/restricted,y", "a/b"])
def test_a_department_that_could_name_other_pools_is_refused(db: Session, department: str):
    sneaky = ENG_DOCS_PUBLIC.model_copy(update={"department": department})
    with pytest.raises(ValueError, match="not a department id"):
        gateway._declare_pools(db, frozenset({sneaky}))


def test_the_api_login_itself_is_limited(db: Session, company):
    if not db.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = 'capybara_api'")):
        pytest.skip("no capybara_api login on this database server (made by infra/postgres)")
    db.execute(text("SET LOCAL ROLE capybara_api"))
    assert visible_chunks(db) == 0
    assert find(db, scope_of(ENG_DOCS_PUBLIC), QUERY)


def test_a_target_narrows_what_the_database_shows_too(db: Session, company, no_gateway_filter):
    as_api(db)
    scope = scope_of(ENG_DOCS_PUBLIC, FIN_DOCS_INTERNAL)
    hits = find(db, scope, QUERY, target_pools=[FIN_DOCS_INTERNAL])
    assert {h.pool for h in hits} == {FIN_DOCS_INTERNAL}


@pytest.mark.parametrize(
    "value",
    ["", ",", "engineering/docs", "engineering/docs/public/x", "ENGINEERING/DOCS/PUBLIC"],
)
def test_a_malformed_declaration_shows_nothing(db: Session, company, value: str):
    as_api(db)
    db.execute(select(text(f"set_config('app.scope_pools', '{value}', true)")))
    assert visible_chunks(db) == 0


def test_the_api_role_cannot_turn_row_security_off(db: Session, company):
    as_api(db)
    for statement in (
        "ALTER TABLE chunks DISABLE ROW LEVEL SECURITY",
        "DROP POLICY chunks_read ON chunks",
        "ALTER FUNCTION documents_delete_chunks() SECURITY INVOKER",
    ):
        with pytest.raises(DBAPIError), db.begin_nested():
            db.execute(text(statement))


# Writing chunks still works


def test_writes_without_maintenance_see_no_rows(db: Session, company):
    as_api(db)
    removed = db.execute(delete(Chunk).where(Chunk.department_id == "finance"))
    assert removed.rowcount == 0


def test_chunk_maintenance_lets_ingestion_see_and_rewrite_chunks(db: Session, company):
    as_api(db)
    allow_chunk_maintenance(db)
    assert visible_chunks(db) == 4
    assert db.scalars(select(Chunk.embedding_model).distinct()).all()  # bookkeeping read
    removed = db.execute(delete(Chunk).where(Chunk.department_id == "finance"))
    assert removed.rowcount == 2


def test_new_chunks_are_inserted_with_maintenance_and_refused_loudly_without(db: Session):
    doc = Corpus(db).add(ENG_DOCS_PUBLIC, "Written by the owner.")
    as_api(db)
    # The ORM reads back the computed `search` column (INSERT ... RETURNING), which needs the
    # row to be visible: without maintenance the insert fails outright, never silently.
    with pytest.raises(DBAPIError, match="row-level security"), db.begin_nested():
        make.chunk(db, doc, "Inserted as the API role, no maintenance.", position=1)
    allow_chunk_maintenance(db)
    make.chunk(db, doc, "Inserted as the API role.", position=1)
    as_owner(db)
    assert visible_chunks(db) == 2


def test_ingestion_as_the_api_role_replaces_and_removes_chunks_across_real_commits(db_engine):
    # Real commits on a connection of its own: the `db` fixture turns commits into savepoints,
    # which would keep a transaction-local setting alive and hide a missing renewal.
    department = f"rls-{uuid.uuid4().hex[:8]}"
    with Session(db_engine) as owner:
        src_id = make.source(owner, department).id
        owner.commit()
    # Its own engine without a pool: the session-wide SET ROLE ends with the connection, never
    # reaching another test even if this one fails halfway.
    api_engine = create_engine(db_engine.url, poolclass=NullPool)
    try:
        with api_engine.connect() as connection, Session(bind=connection) as session:
            session.execute(text("SET ROLE capybara_app"))
            src = session.get(Source, src_id)
            connector = FakeConnector(item("a", text="Old text about payments."), item("b"))
            pipeline.ingest_source(session, src, connector)
            connector.put(item("a", text="New text about the bank format."))
            connector.remove("b")
            report = pipeline.ingest_source(session, src, connector)
            assert (report.rechunked, report.removed) == (1, 1)
            # Maintenance ends with the run: the same session sees no chunks afterwards.
            assert visible_chunks(session) == 0
        with Session(db_engine) as owner:
            rows = owner.execute(
                select(Document.external_id, Chunk.text)
                .join(Chunk, Chunk.document_id == Document.id)
                .where(Document.source_id == src_id)
            ).all()
        assert [tuple(r) for r in rows] == [("a", "New text about the bank format.")]
    finally:
        api_engine.dispose()
        with Session(db_engine) as owner:
            owner.execute(delete(Source).where(Source.id == src_id))
            owner.execute(delete(Department).where(Department.id == department))
            owner.commit()


def test_a_tombstone_removes_every_chunk_whatever_the_callers_scope(db: Session, company):
    doc = db.scalars(select(Document).where(Document.sensitivity == Sensitivity.RESTRICTED)).one()
    as_api(db)  # no pools declared, no maintenance: the trigger must not depend on either
    db.execute(update(Document).where(Document.id == doc.id).values(deleted=True))
    as_owner(db)
    assert db.scalar(select(Chunk.id).where(Chunk.document_id == doc.id)) is None


def test_a_relabel_still_reaches_the_chunks(db: Session, company):
    doc = db.scalars(select(Document).where(Document.sensitivity == Sensitivity.RESTRICTED)).one()
    as_api(db)
    db.execute(
        update(Document).where(Document.id == doc.id).values(sensitivity=Sensitivity.INTERNAL)
    )
    as_owner(db)
    labels = db.scalars(select(Chunk.sensitivity).where(Chunk.document_id == doc.id)).all()
    assert labels == [Sensitivity.INTERNAL]


# The setup itself


def test_row_security_is_on_for_chunks_and_not_forced(db: Session):
    enabled, forced = db.execute(
        text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'chunks'")
    ).one()
    assert (enabled, forced) == (True, False)
    policies = dict(
        db.execute(text("SELECT policyname, cmd FROM pg_policies WHERE tablename = 'chunks'"))
        .tuples()
        .all()
    )
    assert policies == {
        "chunks_read": "SELECT",
        "chunks_insert": "INSERT",
        "chunks_update": "UPDATE",
        "chunks_delete": "DELETE",
    }


def test_every_pair_of_pools_shows_exactly_those_two(db: Session):
    corpus = Corpus(db)
    pools = [ENG_DOCS_PUBLIC, ENG_DOCS_INTERNAL, FIN_DOCS_INTERNAL, FIN_DOCS_RESTRICTED]
    for where in pools:
        corpus.add(where, f"note {where.department} {where.sensitivity}")
    as_api(db)
    for pair in combinations(pools, 2):
        gateway._declare_pools(db, frozenset(pair))
        shown = db.execute(select(Chunk.department_id, Chunk.source_type, Chunk.sensitivity)).all()
        assert {(d, t, s) for d, t, s in shown} == {
            (p.department, p.source_type, p.sensitivity) for p in pair
        }
