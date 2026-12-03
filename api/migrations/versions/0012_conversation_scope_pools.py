"""Each conversation keeps the pools of the scope it started under (card M3-06).

With them, a grant given mid-conversation keeps the conversation (the new scope holds every
pool it had), and only a lost pool (a grant revoked or expired, a new role) closes it. Existing
rows get NULL and close on any scope change, as before.

Revision ID: 0012
Revises: 0011 (the quick_questions table)
Created: 2026-12-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column("scope_pools", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("conversations", "scope_pools")
