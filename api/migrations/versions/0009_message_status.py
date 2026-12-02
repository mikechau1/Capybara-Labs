"""Each answer's status on its message (card M3-06).

A reopened conversation showed every answer as "answered", so a "no access" or "nothing found"
answer lost its notice. messages.status keeps ChatResponse.status for assistant turns. It stays
NULL on questions, and on answers stored before this migration: their status was never kept,
and the page shows them as "answered", as before.

Revision ID: 0009
Revises: 0008 (row-level security on chunks, card ST-01)
Created: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("messages", sa.Column("status", sa.String(length=20), nullable=True))
    op.create_check_constraint(
        op.f("ck_messages_known_status"),
        "messages",
        "status IN ('answered', 'no_access', 'nothing_found')",
    )
    op.create_check_constraint(
        op.f("ck_messages_status_only_on_answers"),
        "messages",
        "role = 'assistant' OR status IS NULL",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_messages_status_only_on_answers"), "messages", type_="check")
    op.drop_constraint(op.f("ck_messages_known_status"), "messages", type_="check")
    op.drop_column("messages", "status")
