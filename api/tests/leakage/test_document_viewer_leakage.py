"""Issue #56: the document viewer reads whole documents, so it gets the same proof as search.

For every demo user and every canary in seed/INVENTORY.md, the canary's document is readable
through the viewer exactly when the inventory's rule (test_leakage.baseline_may_read, written
out by hand) says the user may read its pool: through `read_document` and through
`GET /documents/{id}`, where a refusal is a 404 like a missing id.
"""

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.auth.dev_users import DEV_USERS
from app.modules.policies.service import scope_for
from app.modules.retrieval.documents import read_document
from app.modules.sources.models import Chunk
from tests.conftest import as_user
from tests.leakage.test_leakage import CANARIES, baseline_may_read, pool_of

USERS = sorted(DEV_USERS)


def canary_documents(db: Session) -> dict[str, str]:
    """Canary -> the id of the one document whose text holds it."""
    found = {}
    for canary in CANARIES:
        [doc_id] = db.scalars(
            select(Chunk.document_id).where(Chunk.text.contains(canary.canary)).distinct()
        ).all()
        found[canary.canary] = str(doc_id)
    return found


@pytest.mark.parametrize("username", USERS)
def test_the_viewer_reads_a_document_exactly_when_its_pool_is_allowed(company, username):
    user = DEV_USERS[username]
    scope = scope_for(company, user)
    documents = canary_documents(company)
    problems = []
    for canary in CANARIES:
        allowed = baseline_may_read(user, pool_of(canary))
        document = read_document(company, scope, documents[canary.canary])
        shown = document is not None and canary.canary in document.text
        if shown and not allowed:
            problems.append(f"LEAK  {username} / {canary.canary}")
        elif allowed and not shown:
            problems.append(f"MISS  {username} / {canary.canary}")
    assert problems == [], "\n".join(problems)


@pytest.mark.parametrize("username", USERS)
def test_the_endpoint_agrees_and_refuses_with_a_404(company, db_client, username):
    user = DEV_USERS[username]
    documents = canary_documents(company)
    problems = []
    for canary in CANARIES:
        allowed = baseline_may_read(user, pool_of(canary))
        response = db_client.get(
            f"/api/v1/documents/{documents[canary.canary]}", headers=as_user(username)
        )
        if allowed and (response.status_code != 200 or canary.canary not in response.text):
            problems.append(f"MISS  {username} / {canary.canary} ({response.status_code})")
        if not allowed and (response.status_code != 404 or canary.canary in response.text):
            problems.append(f"LEAK  {username} / {canary.canary} ({response.status_code})")
    assert problems == [], "\n".join(problems)
