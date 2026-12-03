"""Conversations: follow-up questions, and no old answers after access changes. Card M3-06.

The chat pipeline (M3-05) calls these around each question:

    conversation = open_conversation(db, user, scope, request.conversation_id, question)
    history = earlier_turns(db, conversation)        # sent to the model as `history`
    ...
    add_turn(db, conversation, question, response)   # committed with the audit event

Rules:
- A conversation belongs to one user. Anyone else's ID is "not found", never "forbidden", so an
  ID can't be probed.
- Each conversation keeps the scope it started under: its fingerprint and its pools. When the
  user's scope changes:
  - if it still holds every pool the conversation had (a grant given), the conversation is kept
    and moved to the new scope: nothing in it came from data the user can no longer read, and
    the demo's request, approve, re-ask loop stays in one conversation;
  - otherwise (a grant revoked or expired, a new role) it is closed: hidden from the list, not
    returned, and not continued. Asking in it again starts a new conversation, whose id the
    response carries.
  This happens whenever conversations are listed, opened or continued, before anything is
  read. Before a question it is committed at once, so its row locks aren't held through the
  model calls.
- Two questions at once in one conversation (two tabs) both keep their turns: positions come
  from bumping `message_count` in the database, which makes the second wait for the first.
- A question whose conversation was closed while it was being answered isn't added to it: its
  turn starts a new conversation, whose id the response carries (`add_turn`).
- Earlier turns are sent to the model only within the same conversation, at most
  MAX_HISTORY_MESSAGES of them, newest kept.
- Nothing is cached: every question is planned, searched and answered again.
- A user can delete their own conversation (`delete_own`): it goes, with its messages. The
  audit log keeps its own record of every question and what it read, so nothing leaves the
  audit trail. Anyone else's ID is "not found", as above. A question still being answered in it
  when it goes starts a new conversation, as for a closed one (`add_turn`).

Known and accepted (#35 review): a conversation closes when the user's scope changes, not when
one document's sensitivity does. If a document they read is raised from internal to restricted,
their earlier answers quoting it stay visible and go to the model as history. They were allowed
to read it when they asked, and nothing new reaches them: new questions search only what the
scope allows now.
"""

import uuid

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.modules.chat import models
from app.modules.chat.schemas import (
    ChatResponse,
    Conversation,
    ConversationSummary,
    DeniedPool,
    Message,
    Source,
)
from app.modules.llm.base import Turn
from app.modules.policies.scope import Scope
from app.shared.errors import ApiError
from app.shared.types import Principal

MAX_HISTORY_MESSAGES = 10  # five earlier questions and their answers
TITLE_CHARS = 200


def open_conversation(
    db: Session, principal: Principal, scope: Scope, conversation_id: str | None, question: str
) -> models.Conversation:
    """The conversation to continue, or a new one. 404 for an ID that isn't the caller's.

    If that closed any conversation, the closing is committed here: the model calls come next,
    and the closed rows would stay locked through them, so the sidebar's list (which closes the
    same rows) would wait for the whole answer."""
    if close_stale(db, principal, scope):  # closed or moved some
        db.commit()
    if conversation_id is not None:
        row = _own(db, principal, conversation_id)
        if row is None:
            raise ApiError(404, "No conversation with that ID.")
        if row.closed_at is None:
            return row
        # Closed (the user's access changed since): start afresh rather than continue.
    row = models.Conversation(
        user_id=principal.user_id,
        title=_title(question),
        scope_fingerprint=scope.fingerprint,
        scope_pools=pool_keys(scope),
    )
    db.add(row)
    db.flush()
    return row


def earlier_turns(db: Session, conversation: models.Conversation) -> list[Turn]:
    rows = db.scalars(
        select(models.Message)
        .where(models.Message.conversation_id == conversation.id)
        .order_by(models.Message.position.desc())
        .limit(MAX_HISTORY_MESSAGES)
    ).all()
    return [Turn(role=row.role, text=row.text) for row in reversed(rows)]


def add_turn(
    db: Session, conversation: models.Conversation, question: str, response: ChatResponse
) -> models.Conversation:
    """Stores the question and the answer shown, as the next two messages, and returns the
    conversation they went into. Not committed.

    The positions come from bumping the count in the database, not from the count read when the
    conversation was opened: the UPDATE locks the row until the commit, so a second question in
    the same conversation waits here and then takes the next two positions. The caller commits
    straight after.

    If the conversation was closed while the answer was being made (the user's access changed,
    and another request closed it), nothing is added to it: the turn starts a new conversation
    instead, with the fingerprint the question was answered under, so the next list closes that
    one too if the access really changed. The caller must use the returned conversation's id."""
    # Also bumps updated_at (the set_updated_at trigger), which orders the list.
    count = db.execute(
        update(models.Conversation)
        .where(
            models.Conversation.id == conversation.id,
            models.Conversation.closed_at.is_(None),
        )
        .values(message_count=models.Conversation.message_count + 2)
        .returning(models.Conversation.message_count)
        .execution_options(synchronize_session=False)
    ).scalar_one_or_none()
    db.expire(conversation, ["message_count", "updated_at", "closed_at"])
    if count is None:  # closed meanwhile
        conversation = models.Conversation(
            user_id=conversation.user_id,
            title=_title(question),
            scope_fingerprint=conversation.scope_fingerprint,
            scope_pools=conversation.scope_pools,
            message_count=2,
        )
        db.add(conversation)
        db.flush()
        count = 2
    start = count - 2
    db.add_all(
        [
            models.Message(
                conversation_id=conversation.id, position=start, role="user", text=question
            ),
            models.Message(
                conversation_id=conversation.id,
                position=start + 1,
                role="assistant",
                text=response.answer,
                sources=[s.model_dump(mode="json") for s in response.sources],
                denied=[d.model_dump(mode="json") for d in response.denied],
                status=response.status,
            ),
        ]
    )
    db.flush()
    return conversation


def list_open(db: Session, principal: Principal, scope: Scope) -> list[ConversationSummary]:
    """The caller's open conversations, most recently used first."""
    close_stale(db, principal, scope)
    rows = db.scalars(
        select(models.Conversation)
        .where(
            models.Conversation.user_id == principal.user_id,
            models.Conversation.closed_at.is_(None),
        )
        .order_by(models.Conversation.updated_at.desc(), models.Conversation.id)
    )
    return [
        ConversationSummary(id=str(row.id), title=row.title, updated_at=row.updated_at)
        for row in rows
    ]


def get_open(
    db: Session, principal: Principal, scope: Scope, conversation_id: str
) -> Conversation | None:
    """The caller's open conversation with its messages, or None (not theirs, or closed)."""
    close_stale(db, principal, scope)
    row = _own(db, principal, conversation_id)
    if row is None or row.closed_at is not None:
        return None
    messages = db.scalars(
        select(models.Message)
        .where(models.Message.conversation_id == row.id)
        .order_by(models.Message.position)
    )
    return Conversation(
        id=str(row.id),
        title=row.title,
        updated_at=row.updated_at,
        messages=[
            Message(
                role=m.role,
                text=m.text,
                sources=[Source.model_validate(s) for s in m.sources],
                denied=[DeniedPool.model_validate(d) for d in m.denied],
                status=m.status,
            )
            for m in messages
        ],
    )


def pool_keys(scope: Scope) -> list[str]:
    """The scope's pools as stored on a conversation: sorted "department/type/sensitivity"."""
    return sorted(
        f"{p.department}/{p.source_type.value}/{p.sensitivity.value}" for p in scope.pools
    )


def close_stale(db: Session, principal: Principal, scope: Scope) -> int:
    """For the caller's open conversations that started under a different scope: keeps and
    moves to `scope` those whose pools it still holds, and closes the rest. Returns how many
    rows it changed, either way."""
    current = pool_keys(scope)
    have = set(current)
    rows = db.scalars(
        select(models.Conversation)
        .where(
            models.Conversation.user_id == principal.user_id,
            models.Conversation.closed_at.is_(None),
            models.Conversation.scope_fingerprint != scope.fingerprint,
        )
        .with_for_update()
    ).all()
    for row in rows:
        if row.scope_pools is not None and set(row.scope_pools) <= have:
            row.scope_fingerprint = scope.fingerprint
            row.scope_pools = current
        else:
            row.closed_at = func.now()
    db.flush()
    return len(rows)


def delete_own(db: Session, principal: Principal, conversation_id: str) -> bool:
    """Deletes the caller's conversation and its messages; False if it isn't theirs (or doesn't
    exist). Not committed.

    The row is locked first, so a question being stored in it (`add_turn` holds the same lock
    until its commit) finishes before its messages are deleted, and none is left pointing at a
    conversation that is gone."""
    try:
        key = uuid.UUID(conversation_id)
    except ValueError:
        return False
    row = db.scalars(
        select(models.Conversation)
        .where(
            models.Conversation.id == key,
            models.Conversation.user_id == principal.user_id,
        )
        .with_for_update()
    ).first()
    if row is None:
        return False
    db.execute(delete(models.Message).where(models.Message.conversation_id == row.id))
    db.execute(delete(models.Conversation).where(models.Conversation.id == row.id))
    db.expunge(row)
    return True


def _own(db: Session, principal: Principal, conversation_id: str) -> models.Conversation | None:
    try:
        key = uuid.UUID(conversation_id)
    except ValueError:
        return None
    row = db.get(models.Conversation, key, populate_existing=True)
    return row if row is not None and row.user_id == principal.user_id else None


def _title(question: str) -> str:
    words = " ".join(question.split())
    if len(words) <= TITLE_CHARS:
        return words
    cut = words[: TITLE_CHARS - 1]
    return (cut[: cut.rfind(" ")] if " " in cut else cut) + "…"
