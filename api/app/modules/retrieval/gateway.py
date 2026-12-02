"""Hybrid search with the access filter. Card M2-07 owns this file.

The only code that reads chunks (tests/test_boundaries.py fails if anything else does), and so
the place where access is enforced:

    from app.modules.retrieval.gateway import search

    chunks = search(db, scope, "why are vendor payments failing?", target_pools, k=8)

- `scope` is required and must be a resolved `Scope` (card M2-02): there is no default, and
  None, a bare set of pools or anything else is a TypeError. An empty scope returns nothing.
- `target_pools` (the planner's choice, card M3-03) can only narrow the scope: the pools
  searched are scope ∩ target. Pools outside the scope are ignored, never searched.
- The pools go into the SQL WHERE clause of every part of the query, as
  `(department_id, source_type, sensitivity) IN (...)`. Nothing is fetched and filtered
  afterwards, so a limit can never hide an allowed chunk behind forbidden ones, and a forbidden
  chunk never leaves the database.
- Underneath, the database enforces the same pools itself (card ST-01, migration 0008): the
  gateway declares them for the transaction, and row-level security hides every other chunk
  from the API's role, even if the WHERE clause above were wrong.

Ranking is hybrid, by reciprocal rank fusion (RRF):
- vector: cosine distance (`<=>`) between the query's embedding and each chunk's, over chunks
  made by the current embedder (`embedding_model`, card M2-03). Exact: no index at demo scale.
- full text: `plainto_tsquery('english', query)` against the chunk's `search` column, ranked
  by `ts_rank_cd`.
Each list keeps its best CANDIDATES; a chunk's score is the sum of 1 / (RRF_K + rank) over the
lists it appears in, so one found by both outranks one found by either alone.

The vector list always has candidates when the pools hold chunks, so any non-blank query in a
non-empty scope returns up to k chunks, the most relevant first. Ties break on chunk id, so the
same data gives the same order.
"""

from collections.abc import Iterable

import psycopg
from pydantic import BaseModel
from sqlalchemy import Select, func, literal_column, select, tuple_, union_all
from sqlalchemy.orm import Session

from app.modules.policies.scope import Scope
from app.modules.sources.models import Chunk, Document
from app.shared.embeddings import Embedder, get_embedder
from app.shared.types import Pool, Sensitivity, SourceType

CANDIDATES = 50  # per list, before fusion
RRF_K = 60  # the usual constant: damps the difference between the top few ranks
MAX_K = 50


class RetrievedChunk(BaseModel):
    chunk_id: str
    document_id: str  # for the audit log's chunk references (card M3-07)
    text: str
    document_title: str
    department: str
    source_type: SourceType
    sensitivity: Sensitivity
    link: str

    @property
    def pool(self) -> Pool:
        return Pool(
            department=self.department, source_type=self.source_type, sensitivity=self.sensitivity
        )


def search(
    db: Session,
    scope: Scope,
    query: str,
    target_pools: Iterable[Pool] | None = None,
    k: int = 10,
    *,
    embedder: Embedder | None = None,
) -> list[RetrievedChunk]:
    """Up to `k` chunks the scope allows, best first (see the module docstring)."""
    if not isinstance(scope, Scope):
        raise TypeError(f"search needs a resolved Scope, not {type(scope).__name__}")
    if not 1 <= k <= MAX_K:
        raise ValueError(f"k must be between 1 and {MAX_K}, not {k}")
    pools = searchable_pools(scope, target_pools)
    if not pools or not query.strip():
        return []
    embedder = embedder or get_embedder()
    [vector] = embedder.embed([query])
    # The second layer (card ST-01, migration 0008): the database shows the API's role only
    # chunks in the pools named here, for this transaction, whatever the query's WHERE says.
    _declare_pools(db, pools)
    try:
        rows = db.execute(_statement(pools, query, vector, embedder.model_id, k)).all()
    finally:
        # Nothing visible to whatever runs next in the transaction. (After a database error
        # the transaction is aborted and the setting goes with it, so this isn't attempted.)
        if db.in_transaction() and not _aborted(db):
            _declare_pools(db, frozenset())
    return [
        RetrievedChunk(
            chunk_id=str(row.id),
            document_id=str(row.document_id),
            text=row.text,
            document_title=row.title,
            department=row.department_id,
            source_type=row.source_type,
            sensitivity=row.sensitivity,
            link=row.link,
        )
        for row in rows
    ]


def searchable_pools(scope: Scope, target_pools: Iterable[Pool] | None) -> frozenset[Pool]:
    """scope ∩ target: the target narrows the scope and can never widen it."""
    if target_pools is None:
        return scope.pools
    return scope.pools & frozenset(target_pools)


def _declare_pools(db: Session, pools: frozenset[Pool]) -> None:
    """Sets the transaction's `app.scope_pools`, which the chunks table's row-level security
    policy reads (migration 0008), and switches chunk maintenance off for the transaction, so
    a search never sees more than its pools even where maintenance was on (also set for a
    whole pooled connection). Transaction-local: both end with the transaction.

    Department ids are slugs (departments.id_is_slug); one with "," or "/" could name other
    pools in the setting's format, so it is refused."""
    for p in pools:
        if "," in p.department or "/" in p.department:
            raise ValueError(f"not a department id: {p.department!r}")
    value = ",".join(
        f"{p.department}/{p.source_type.value}/{p.sensitivity.value}"
        for p in sorted(pools, key=_order)
    )
    db.execute(
        select(
            func.set_config("app.scope_pools", value, True),
            func.set_config("app.chunk_maintenance", "", True),
        )
    )


def _aborted(db: Session) -> bool:
    """Whether the session's transaction failed in the database and can only be rolled back."""
    status = db.connection().connection.driver_connection.info.transaction_status
    return status == psycopg.pq.TransactionStatus.INERROR


def _allowed(pools: frozenset[Pool]):
    """The access filter, as a WHERE condition on the chunk's own labels (card M2-01 keeps them
    equal to the document's)."""
    return tuple_(Chunk.department_id, Chunk.source_type, Chunk.sensitivity).in_(
        [(p.department, p.source_type, p.sensitivity) for p in sorted(pools, key=_order)]
    )


def _order(pool: Pool) -> tuple[str, str, str]:
    return (pool.department, pool.source_type.value, pool.sensitivity.value)


def _statement(
    pools: frozenset[Pool], query: str, vector: list[float], model_id: str, k: int
) -> Select:
    distance = Chunk.embedding.cosine_distance(vector)
    by_vector = (
        select(
            Chunk.id.label("chunk_id"),
            func.row_number().over(order_by=(distance, Chunk.id)).label("rank"),
        )
        .where(_allowed(pools), Chunk.embedding_model == model_id)
        .order_by(distance, Chunk.id)
        .limit(CANDIDATES)
    )
    # The same configuration as the column (to_tsvector('english', text), card M2-01).
    terms = func.plainto_tsquery(literal_column("'english'::regconfig"), query)
    relevance = func.ts_rank_cd(Chunk.search, terms)
    by_text = (
        select(
            Chunk.id.label("chunk_id"),
            func.row_number().over(order_by=(relevance.desc(), Chunk.id)).label("rank"),
        )
        .where(_allowed(pools), Chunk.search.op("@@")(terms))
        .order_by(relevance.desc(), Chunk.id)
        .limit(CANDIDATES)
    )
    ranked = union_all(by_vector, by_text).subquery("ranked")
    fused = (
        select(
            ranked.c.chunk_id,
            func.sum(1.0 / (RRF_K + ranked.c.rank)).label("score"),
        )
        .group_by(ranked.c.chunk_id)
        .subquery("fused")
    )
    return (
        select(
            Chunk.id,
            Chunk.document_id,
            Chunk.text,
            Chunk.department_id,
            Chunk.source_type,
            Chunk.sensitivity,
            Document.title,
            Document.link,
        )
        .join(fused, fused.c.chunk_id == Chunk.id)
        .join(Document, Document.id == Chunk.document_id)
        # Again here, so the rows returned are filtered by the same rule as the candidates.
        .where(_allowed(pools), Document.deleted.is_(False))
        .order_by(fused.c.score.desc(), Chunk.id)
        .limit(k)
    )
