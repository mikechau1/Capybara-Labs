"""Row-level security on chunks (card ST-01): a second layer under the retrieval gateway.

For the API's database role (capybara_app), PostgreSQL itself hides every chunk outside the
pools the current transaction declared:

- Reading: a chunk is visible only if its pool ("department/source_type/sensitivity") is in
  the transaction's `app.scope_pools` setting, which the gateway sets (transaction-local) right
  before it searches. No setting, or an empty one, shows nothing: it fails closed.
- Chunk maintenance: a transaction that sets `app.chunk_maintenance` to "on"
  (`sources.models.allow_chunk_maintenance`) sees every chunk. The ingestion pipeline (card
  M2-04) needs it, because PostgreSQL applies the read rule to the WHERE clause of an UPDATE or
  DELETE too: without it, re-chunking would delete nothing.
- Writing (INSERT, UPDATE, DELETE) is allowed as before; only which rows a statement can see
  is limited. Row security protects reads: a write whose WHERE reads no chunk column
  (`DELETE FROM chunks`) still reaches every row.
- The gateway switches maintenance off for its own query, so a search never sees more than its
  pools, even in a maintenance transaction or on a connection where it was set for the session.
- The tombstone trigger (documents_delete_chunks, migration 0002) now runs as its owner, so
  marking a document deleted still removes all its chunks, whatever the caller's scope. Key
  cascades (ON UPDATE / ON DELETE CASCADE) are not subject to row security.

The table owner (the migration login) is not limited: RLS is enabled, not forced. Only
migrations and the test suite connect as the owner; the API's login is checked to be the
limited one at startup (`check_app_login`, app/db.py).

What it guards against: our own code getting a scope wrong (a missing filter, a bug in the
gateway). `app.scope_pools` and `app.chunk_maintenance` are ordinary settings, which any session
can set, the API's own login included, so it doesn't protect against someone holding the API's
database password.

Revision ID: 0008
Revises: 0007
Created: 2026-12-02 (written as 0007 on 0004; renumbered after 0005 to 0007 merged)
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# The chunk's pool as the gateway writes it; department ids are slugs and the other two are
# fixed words, so neither "/" nor "," can appear inside one.
_IN_SCOPE = (
    "(department_id || '/' || source_type || '/' || sensitivity)"
    " = ANY (string_to_array(nullif(current_setting('app.scope_pools', true), ''), ','))"
)
_MAINTENANCE = "current_setting('app.chunk_maintenance', true) = 'on'"


def upgrade() -> None:
    op.execute("ALTER TABLE chunks ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY chunks_read ON chunks FOR SELECT TO capybara_app "
        f"USING ({_MAINTENANCE} OR {_IN_SCOPE})"
    )
    op.execute("CREATE POLICY chunks_insert ON chunks FOR INSERT TO capybara_app WITH CHECK (true)")
    op.execute(
        "CREATE POLICY chunks_update ON chunks FOR UPDATE TO capybara_app "
        "USING (true) WITH CHECK (true)"
    )
    op.execute("CREATE POLICY chunks_delete ON chunks FOR DELETE TO capybara_app USING (true)")
    # Runs as its owner, who is not limited by row security, so a tombstone removes every chunk
    # of the document. Its search_path is already pinned (migration 0002).
    op.execute("ALTER FUNCTION documents_delete_chunks() SECURITY DEFINER")


def downgrade() -> None:
    op.execute("ALTER FUNCTION documents_delete_chunks() SECURITY INVOKER")
    for name in ("chunks_delete", "chunks_update", "chunks_insert", "chunks_read"):
        op.execute(f"DROP POLICY {name} ON chunks")
    op.execute("ALTER TABLE chunks DISABLE ROW LEVEL SECURITY")
