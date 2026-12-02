"""The document viewer's endpoint (issue #56).

    GET /api/v1/documents/{document_id}

Returns a whole document to a user whose scope allows its pool, worked out fresh for the
request (scope_for), as for a question. Anyone else gets 404, the same as for an id that
doesn't exist or a deleted document, so an id can't be probed. Each view writes a
`document_viewed` audit event: who read which document, from which pool, and the grants that
allowed it, so its department's owners see it on the audit page (card M4-03).
"""

from fastapi import APIRouter

from app.db import DbSession
from app.modules.audit.schemas import AuditEventCreate, ChunkRef
from app.modules.audit.writer import record
from app.modules.auth.dependencies import CurrentUser
from app.modules.policies.service import scope_for
from app.modules.retrieval.documents import read_document
from app.modules.retrieval.schemas import DocumentView
from app.shared.errors import ApiError

router = APIRouter(tags=["documents"])

NOT_FOUND = "No document with that ID."


@router.get("/documents/{document_id}", response_model=DocumentView)
def view_document(document_id: str, db: DbSession, user: CurrentUser) -> DocumentView:
    scope = scope_for(db, user)
    document = read_document(db, scope, document_id)
    if document is None:
        raise ApiError(404, NOT_FOUND)
    pool = document.pool
    record(
        db,
        AuditEventCreate.by(
            user,
            "document_viewed",
            pools_used=[pool],
            chunks_retrieved=[
                ChunkRef(
                    chunk_id=chunk_id,
                    document_id=document.id,
                    department=pool.department,
                    source_type=pool.source_type,
                    sensitivity=pool.sensitivity,
                )
                for chunk_id in document.chunk_ids
            ],
            grant_ids=sorted(scope.grants_for([pool])),
            # The reader's own department too, as for a question: their owner sees what their
            # members read; `record` adds the document's department from pools_used.
            departments=[user.department],
            detail={"document_id": document.id},
        ),
    )
    db.commit()
    return DocumentView(
        id=document.id,
        title=document.title,
        department=pool.department,
        source_type=pool.source_type,
        sensitivity=pool.sensitivity,
        link=document.link,
        updated_at=document.updated_at,
        text=document.text,
    )
