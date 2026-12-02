"""Card M2-07: the retrieval gateway. Every test runs real SQL on the test database, with the
fake embedder (tests/conftest.py), so ranking is predictable: texts that share words are close.
"""

import random
from itertools import product

import pytest
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app.modules.policies.scope import Scope
from app.modules.retrieval import gateway
from app.modules.retrieval.gateway import MAX_K, RetrievedChunk, search
from app.modules.sources.models import Document, Source
from app.shared.embeddings import FakeEmbedder
from app.shared.types import Pool, Sensitivity, SourceType
from tests import factories as make

EMBEDDER = FakeEmbedder()
DEPARTMENTS = ("engineering", "finance", "people")
ALL_POOLS = [
    Pool(department=d, source_type=t, sensitivity=s)
    for d, t, s in product(DEPARTMENTS, SourceType, Sensitivity)
]


def pool(department: str, source_type: SourceType, sensitivity: Sensitivity) -> Pool:
    return Pool(department=department, source_type=source_type, sensitivity=sensitivity)


ENG_DOCS_PUBLIC = pool("engineering", SourceType.DOCS, Sensitivity.PUBLIC)
ENG_DOCS_INTERNAL = pool("engineering", SourceType.DOCS, Sensitivity.INTERNAL)
FIN_DOCS_INTERNAL = pool("finance", SourceType.DOCS, Sensitivity.INTERNAL)
FIN_DOCS_RESTRICTED = pool("finance", SourceType.DOCS, Sensitivity.RESTRICTED)


class Corpus:
    """Documents with one chunk each, in whichever pools a test needs."""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.sources: dict[tuple[str, SourceType], Source] = {}

    def add(
        self,
        where: Pool,
        text: str,
        *,
        title: str | None = None,
        model: str = EMBEDDER.model_id,
        embedding: list[float] | None = None,
    ) -> Document:
        key = (where.department, where.source_type)
        if key not in self.sources:
            self.sources[key] = make.source(self.db, where.department, where.source_type)
        doc = make.document(
            self.db,
            self.sources[key],
            sensitivity=where.sensitivity,
            title=title or f"{where.department} {where.source_type} {where.sensitivity}",
            text=text,
        )
        chunk = make.chunk(self.db, doc, text, embedding=embedding or EMBEDDER.embed([text])[0])
        chunk.embedding_model = model
        self.db.flush()
        return doc


def scope_of(*pools: Pool) -> Scope:
    return Scope(pools=frozenset(pools))


def find(db: Session, scope: Scope, query: str, **kwargs) -> list[RetrievedChunk]:
    return search(db, scope, query, embedder=EMBEDDER, **kwargs)


# What comes back


def test_a_result_carries_its_text_document_and_labels(db: Session):
    doc = Corpus(db).add(
        FIN_DOCS_INTERNAL, "Q4 vendor payments are on hold.", title="Q4 vendor payments hold"
    )
    [hit] = find(db, scope_of(FIN_DOCS_INTERNAL), "vendor payments")
    assert hit.text == "Q4 vendor payments are on hold."
    assert hit.document_id == str(doc.id)
    assert hit.document_title == "Q4 vendor payments hold"
    assert hit.link == doc.link
    assert hit.pool == FIN_DOCS_INTERNAL


def test_both_lists_count_so_a_chunk_found_by_both_comes_first(db: Session):
    corpus = Corpus(db)
    query = "vendor payments hold"
    # Nearest by vector (the query's own vector) but sharing no words with it.
    corpus.add(FIN_DOCS_INTERNAL, "quarterly close calendar", embedding=EMBEDDER.embed([query])[0])
    both = corpus.add(FIN_DOCS_INTERNAL, "The vendor payments hold continues.")
    hits = find(db, scope_of(FIN_DOCS_INTERNAL), query)
    assert [h.document_id for h in hits][0] == str(both.id)
    assert len(hits) == 2


def test_full_text_finds_a_chunk_from_another_embedder_and_vectors_do_not(db: Session):
    corpus = Corpus(db)
    old = corpus.add(ENG_DOCS_INTERNAL, "Bank accepts pain.001 version 03 only.", model="old")
    corpus.add(ENG_DOCS_INTERNAL, "Holiday deploy freeze dates.", model="old")
    hits = find(db, scope_of(ENG_DOCS_INTERNAL), "pain.001 version")
    assert [h.document_id for h in hits] == [str(old.id)]  # by full text only
    assert find(db, scope_of(ENG_DOCS_INTERNAL), "zebra") == []  # nothing current to compare


def test_k_limits_the_results_and_the_order_is_stable(db: Session):
    corpus = Corpus(db)
    for n in range(12):
        corpus.add(ENG_DOCS_PUBLIC, f"Runbook step {n} for the payments export.")
    first = find(db, scope_of(ENG_DOCS_PUBLIC), "payments export runbook", k=5)
    assert len(first) == 5
    assert first == find(db, scope_of(ENG_DOCS_PUBLIC), "payments export runbook", k=5)


def test_a_deleted_document_is_never_returned(db: Session):
    doc = Corpus(db).add(FIN_DOCS_INTERNAL, "Vendor payments hold, day two.")
    doc.deleted = True  # the database trigger deletes its chunks (card M2-01)
    db.flush()
    assert find(db, scope_of(FIN_DOCS_INTERNAL), "vendor payments") == []


# The access filter


def test_an_empty_scope_returns_nothing_without_asking_the_database(db: Session):
    Corpus(db).add(ENG_DOCS_PUBLIC, "Public API rate limit is 600 requests per minute.")
    statements: list[str] = []
    listen = lambda *args: statements.append(args[2])  # noqa: E731
    event.listen(db.connection(), "before_cursor_execute", listen)
    try:
        assert find(db, Scope(pools=frozenset()), "rate limit") == []
        assert find(db, scope_of(ENG_DOCS_PUBLIC), "rate limit", target_pools=set()) == []
    finally:
        event.remove(db.connection(), "before_cursor_execute", listen)
    assert statements == []


@pytest.mark.parametrize("not_a_scope", [None, frozenset({ENG_DOCS_PUBLIC}), {"pools": []}, "*"])
def test_search_needs_a_resolved_scope(db: Session, not_a_scope):
    with pytest.raises(TypeError, match="resolved Scope"):
        search(db, not_a_scope, "anything", embedder=EMBEDDER)


def test_target_pools_narrow_the_scope_and_never_widen_it(db: Session):
    corpus = Corpus(db)
    eng = corpus.add(ENG_DOCS_INTERNAL, "Payments export runbook.")
    corpus.add(FIN_DOCS_RESTRICTED, "Payments fraud case notes.")
    scope = scope_of(ENG_DOCS_INTERNAL, ENG_DOCS_PUBLIC)

    narrowed = find(db, scope, "payments", target_pools={ENG_DOCS_INTERNAL})
    assert [h.document_id for h in narrowed] == [str(eng.id)]
    assert find(db, scope, "payments", target_pools={FIN_DOCS_RESTRICTED}) == []
    widened = find(db, scope, "payments", target_pools={ENG_DOCS_INTERNAL, FIN_DOCS_RESTRICTED})
    assert [h.pool for h in widened] == [ENG_DOCS_INTERNAL]


def test_the_scope_filters_in_sql_so_forbidden_matches_cannot_crowd_out_allowed_ones(
    db: Session,
):
    corpus = Corpus(db)
    for n in range(gateway.CANDIDATES + 10):  # more perfect matches than either list keeps
        corpus.add(FIN_DOCS_RESTRICTED, f"Vendor payments hold status {n}.")
    allowed = corpus.add(ENG_DOCS_INTERNAL, "Unrelated deploy notes.")
    hits = find(db, scope_of(ENG_DOCS_INTERNAL), "vendor payments hold status", k=3)
    assert [h.document_id for h in hits] == [str(allowed.id)]


def test_every_part_of_the_query_filters_on_the_pools():
    pools = frozenset({ENG_DOCS_INTERNAL, FIN_DOCS_INTERNAL})
    statement = gateway._statement(pools, "payments", EMBEDDER.embed(["x"])[0], "fake-v2", 5)
    sql = str(statement.compile(dialect=postgresql.dialect()))
    condition = "(chunks.department_id, chunks.source_type, chunks.sensitivity) IN"
    assert sql.count(condition) == 3  # vector list, full-text list, and the rows returned


@pytest.mark.parametrize("k", [0, -1, MAX_K + 1])
def test_k_must_be_sensible(db: Session, k: int):
    with pytest.raises(ValueError, match="k must be"):
        search(db, scope_of(ENG_DOCS_PUBLIC), "anything", k=k, embedder=EMBEDDER)


def test_a_blank_query_returns_nothing(db: Session):
    Corpus(db).add(ENG_DOCS_PUBLIC, "Something public.")
    assert find(db, scope_of(ENG_DOCS_PUBLIC), "   ") == []


# Property: whatever the scope, target and query, nothing comes back from outside them


WORDS = ["vendor", "payments", "hold", "export", "runbook", "salary", "incident", "key", "rate"]


def test_results_are_never_outside_the_scope_over_random_scopes(db: Session):
    corpus = Corpus(db)
    for where in ALL_POOLS:  # every pool holds chunks that match every query word
        for n in range(2):
            corpus.add(where, f"{' '.join(WORDS)} note {n} for {where.department}")
    rng = random.Random(2026_12_01)  # fixed seed: a failure can be replayed
    non_empty_runs = 0
    for _ in range(300):
        scope = Scope(pools=frozenset(rng.sample(ALL_POOLS, rng.randint(0, len(ALL_POOLS)))))
        target = None
        if rng.random() < 0.5:  # a target that may name pools outside the scope
            target = set(rng.sample(ALL_POOLS, rng.randint(0, len(ALL_POOLS))))
        allowed = scope.pools if target is None else scope.pools & target
        query = " ".join(rng.sample(WORDS, rng.randint(1, 3)))
        k = rng.randint(1, 20)

        hits = find(db, scope, query, target_pools=target, k=k)

        assert {h.pool for h in hits} <= allowed, (scope.pools, target, query)
        assert len(hits) == min(k, 2 * len(allowed))  # never short-changed, either
        non_empty_runs += bool(hits)
    assert non_empty_runs > 200  # the property was actually exercised
