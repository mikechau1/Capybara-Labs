"""Reading one whole document, for the viewer (issue #56).

    document = read_document(db, scope, document_id)   # DocumentText, or None

A cited source shows only a snippet; the viewer shows the whole document. This is the second
way company text leaves the database, so it follows the same rules as search (gateway.py):

- `scope` must be a resolved `Scope`, as for `search`.
- The document must be live (not deleted) and in a pool the scope allows: department, source
  type and sensitivity, from its own labels. Anything else, including an id that doesn't exist
  or isn't a UUID, is None, so the caller can't tell "not yours" from "no such document".
- Its text is read from its chunks (documents keep no text of their own; chunks don't overlap,
  card M2-04), with that one pool declared for row-level security (card ST-01) and in the
  WHERE clause, exactly as search reads them.

The text is the chunks joined by blank lines: the document as ingested, give or take the exact
whitespace between two chunks.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session

from app.modules.policies.scope import Scope
from app.modules.retrieval.gateway import _aborted, _allowed, _declare_pools
from app.modules.sources.models import Chunk, Document
from app.shared.types import Pool


@dataclass(frozen=True)
class DocumentText:
    id: str
    title: str
    pool: Pool
    link: str
    updated_at: datetime | None
    text: str
    chunk_ids: tuple[str, ...]  # for the audit event's chunk references


def read_document(db: Session, scope: Scope, document_id: str) -> DocumentText | None:
    """The document, if the scope may read it; None otherwise (see the module docstring)."""
    if not isinstance(scope, Scope):
        raise TypeError(f"read_document needs a resolved Scope, not {type(scope).__name__}")
    try:
        doc_id = uuid.UUID(str(document_id))
    except ValueError:
        return None
    if not scope.pools:
        return None
    allowed = [(p.department, p.source_type, p.sensitivity) for p in scope.pools]
    doc = db.execute(
        select(Document).where(
            Document.id == doc_id,
            Document.deleted.is_(False),
            tuple_(Document.department_id, Document.source_type, Document.sensitivity).in_(allowed),
        )
    ).scalar_one_or_none()
    if doc is None:
        return None
    pool = Pool(
        department=doc.department_id, source_type=doc.source_type, sensitivity=doc.sensitivity
    )
    pools = frozenset({pool})
    _declare_pools(db, pools)
    try:
        rows = db.execute(
            select(Chunk.id, Chunk.text)
            .where(Chunk.document_id == doc.id, _allowed(pools))
            .order_by(Chunk.position)
        ).all()
    finally:
        if db.in_transaction() and not _aborted(db):
            _declare_pools(db, frozenset())
    return DocumentText(
        id=str(doc.id),
        title=doc.title,
        pool=pool,
        link=doc.link,
        updated_at=doc.source_updated_at,
        text="\n\n".join(row.text for row in rows),
        chunk_ids=tuple(str(row.id) for row in rows),
    )
