"""Database tables for this module. Card M3-06 owns this file.

- conversations: one user's conversation, with the fingerprint of the scope it was held under
- messages: its turns, in order
- quick_questions: a user's saved questions, asked again with one click (chat/quick_questions.py)

A conversation belongs to exactly one user and is only ever read by them. It stores the
fingerprint of the user's scope (`Scope.fingerprint`, card M2-02) and its pools
(`scope_pools`). When the user's scope changes and still holds every one of those pools (a grant
given), the conversation is kept and moved to the new scope. When it lost any (a grant revoked
or expired, a new role), the conversation is closed (`closed_at`) and never shown or continued
again: its answers may come from data the user can no longer read. A new conversation starts
instead. Closed rows stay, for the audit trail. A conversation from before `scope_pools` was
kept (NULL) closes on any change, as all did then.

`message_count` is bumped with every turn, which also bumps `updated_at` (the set_updated_at
trigger only stamps rows that changed).
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import text as sql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base, Timestamps

_NOT_BLANK = "^[^ \\t\\n\\r\\f\\v](.*[^ \\t\\n\\r\\f\\v])?$"


class Conversation(Timestamps, Base):
    __tablename__ = "conversations"
    __table_args__ = (
        CheckConstraint("char_length(title) BETWEEN 1 AND 200", name="title_length"),
        CheckConstraint(f"user_id ~ '{_NOT_BLANK}'", name="user_id_not_empty"),
        CheckConstraint("message_count >= 0", name="message_count_not_negative"),
        # The list endpoint reads a user's open conversations, newest first.
        Index(
            "ix_conversations_open_by_user",
            "user_id",
            "updated_at",
            postgresql_where=sql("closed_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=sql("gen_random_uuid()")
    )
    user_id: Mapped[str] = mapped_column(String(255))
    title: Mapped[str] = mapped_column(String(200))  # the first question, cut to fit
    scope_fingerprint: Mapped[str] = mapped_column(String(64))
    # The pools of that scope, as "department/source_type/sensitivity" (migration 0012).
    scope_pools: Mapped[list[str] | None] = mapped_column(JSONB)
    message_count: Mapped[int] = mapped_column(Integer, server_default=sql("0"))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        CheckConstraint("role IN ('user', 'assistant')", name="known_role"),
        CheckConstraint("position >= 0", name="position_not_negative"),
        CheckConstraint(
            "status IN ('answered', 'no_access', 'nothing_found')", name="known_status"
        ),
        CheckConstraint("role = 'assistant' OR status IS NULL", name="status_only_on_answers"),
        UniqueConstraint("conversation_id", "position", name="uq_messages_conversation_position"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=sql("gen_random_uuid()")
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id"))
    position: Mapped[int] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(String(20))
    # A user turn: the question as typed. An assistant turn: the answer's markdown
    # (ChatResponse.answer), with the sources and denied pools shown under it.
    text: Mapped[str] = mapped_column(Text)
    sources: Mapped[list[Any]] = mapped_column(
        JSONB, default=list, server_default=sql("'[]'::jsonb")
    )
    denied: Mapped[list[Any]] = mapped_column(
        JSONB, default=list, server_default=sql("'[]'::jsonb")
    )
    # An assistant turn: its ChatResponse.status, so a reopened answer shows the same notice
    # ("None of the places that could answer this are open to you"). NULL on questions, and on
    # answers stored before migration 0009, which the page shows as "answered", as it did then.
    status: Mapped[str | None] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class QuickQuestion(Base):
    __tablename__ = "quick_questions"
    __table_args__ = (
        CheckConstraint("char_length(text) BETWEEN 1 AND 500", name="text_length"),
        CheckConstraint(f"user_id ~ '{_NOT_BLANK}'", name="user_id_not_empty"),
        UniqueConstraint("user_id", "text", name="uq_quick_questions_user_text"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        primary_key=True, default=uuid.uuid4, server_default=sql("gen_random_uuid()")
    )
    user_id: Mapped[str] = mapped_column(String(255))
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
