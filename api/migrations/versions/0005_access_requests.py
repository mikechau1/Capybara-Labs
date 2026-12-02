"""The access_requests table (card M4-04): a user asking a department's owners for access.

CHECK constraints keep a request's shape: a known status; a grant exactly when approved; a
decision time exactly when no longer pending; a decider named when approved or denied; a
justification of 1 to 1000 characters; a requester id that isn't blank. A partial unique index
allows one open (pending) request per user per department and source type.

The API login gets its privileges on this table from the default privileges migration 0004 set.

Revision ID: 0005
Revises: 0004
Created: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=20)


def upgrade() -> None:
    op.create_table(
        "access_requests",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("requester_id", sa.String(length=255), nullable=False),
        sa.Column("requester_department", sa.String(length=50), nullable=False),
        sa.Column(
            "requester_role", _enum("requester_role", "member", "manager", "owner"), nullable=False
        ),
        sa.Column("department", sa.String(length=50), nullable=False),
        sa.Column(
            "source_type", _enum("source_type", "docs", "tickets", "discord"), nullable=False
        ),
        sa.Column("justification", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("decided_by", sa.String(length=255), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("grant_id", sa.Uuid(), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'denied', 'expired', 'cancelled')",
            name=op.f("ck_access_requests_known_status"),
        ),
        sa.CheckConstraint(
            "(status = 'approved') = (grant_id IS NOT NULL)",
            name=op.f("ck_access_requests_grant_if_approved"),
        ),
        sa.CheckConstraint(
            "(status = 'pending') = (decided_at IS NULL)",
            name=op.f("ck_access_requests_decided_unless_pending"),
        ),
        sa.CheckConstraint(
            "status NOT IN ('approved', 'denied') OR decided_by IS NOT NULL",
            name=op.f("ck_access_requests_decider_named"),
        ),
        sa.CheckConstraint(
            "char_length(justification) BETWEEN 1 AND 1000",
            name=op.f("ck_access_requests_justification_length"),
        ),
        sa.CheckConstraint(
            "requester_id ~ '^[^ \\t\\n\\r\\f\\v](.*[^ \\t\\n\\r\\f\\v])?$'",
            name=op.f("ck_access_requests_requester_id_not_empty"),
        ),
        sa.ForeignKeyConstraint(
            ["department"],
            ["departments.id"],
            name=op.f("fk_access_requests_department_departments"),
        ),
        sa.ForeignKeyConstraint(
            ["grant_id"], ["grants.id"], name=op.f("fk_access_requests_grant_id_grants")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_access_requests")),
    )
    op.create_index(
        op.f("ix_access_requests_requester_id"), "access_requests", ["requester_id"], unique=False
    )
    op.create_index(
        "ix_access_requests_department_status",
        "access_requests",
        ["department", "status"],
        unique=False,
    )
    op.create_index(
        "ix_access_requests_one_open",
        "access_requests",
        ["requester_id", "department", "source_type"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("ix_access_requests_one_open", table_name="access_requests")
    op.drop_index("ix_access_requests_department_status", table_name="access_requests")
    op.drop_index(op.f("ix_access_requests_requester_id"), table_name="access_requests")
    op.drop_table("access_requests")
