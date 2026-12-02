"""Each department's owner webhook (card M4-06): the Discord channel where its owners hear about
new access requests. Nullable: a department without one is simply not notified.

The API login can already read and update it (default privileges, migration 0004).

Revision ID: 0006
Revises: 0005
Created: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("departments", sa.Column("owner_webhook_url", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("departments", "owner_webhook_url")
