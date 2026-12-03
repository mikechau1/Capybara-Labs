"""The quick_questions table: a user's saved questions (chat/quick_questions.py).

One row per saved question, unique per user and text. The API login's rights come from 0004's
default privileges, like every table since.

Revision ID: 0011
Revises: 0010 (the document_viewed audit event, issue #56)
Created: 2026-12-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "quick_questions",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("user_id", sa.String(length=255), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "char_length(text) BETWEEN 1 AND 500", name=op.f("ck_quick_questions_text_length")
        ),
        sa.CheckConstraint(
            "user_id ~ '^[^ \\t\\n\\r\\f\\v](.*[^ \\t\\n\\r\\f\\v])?$'",
            name=op.f("ck_quick_questions_user_id_not_empty"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_quick_questions")),
        sa.UniqueConstraint("user_id", "text", name="uq_quick_questions_user_text"),
    )


def downgrade() -> None:
    op.drop_table("quick_questions")
