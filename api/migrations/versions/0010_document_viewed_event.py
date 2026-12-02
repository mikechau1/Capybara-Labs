"""The document_viewed audit event (issue #56: the document viewer).

Opening a cited doc or ticket in the app reads its whole text, so each view is recorded like a
question is: who read which document, and from which pool. The audit log's type check
(migration 0004) lists every event type, so it is replaced with one that also allows
document_viewed.

Revision ID: 0010
Revises: 0009 (each answer's status on its message, card M3-06)
Created: 2026-12-02
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BEFORE = (
    "'chat', 'grant_created', 'grant_revoked', 'access_request_created', "
    "'access_request_approved', 'access_request_denied', 'access_request_expired'"
)
_AFTER = f"{_BEFORE}, 'document_viewed'"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_audit_events_type"), "audit_events", type_="check")
    op.create_check_constraint(op.f("ck_audit_events_type"), "audit_events", f"type IN ({_AFTER})")


def downgrade() -> None:
    # Refused while any document_viewed event exists: the audit log is append-only, so those
    # rows can't be removed to make the old check hold.
    op.drop_constraint(op.f("ck_audit_events_type"), "audit_events", type_="check")
    op.create_check_constraint(op.f("ck_audit_events_type"), "audit_events", f"type IN ({_BEFORE})")
