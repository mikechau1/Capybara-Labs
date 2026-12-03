import math
import time
from functools import lru_cache
from typing import Annotated

from fastapi import APIRouter, Depends, Response

from app.config import Settings, get_settings
from app.db import DbSession
from app.modules.auth.dependencies import CurrentUser
from app.modules.chat import conversations, pipeline, quick_questions
from app.modules.chat.rate_limit import RateLimiter
from app.modules.chat.schemas import (
    ChatRequest,
    ChatResponse,
    Conversation,
    ConversationSummary,
    QuickQuestion,
    QuickQuestionCreate,
)
from app.modules.llm import LLM, get_llm
from app.modules.policies.service import scope_for
from app.shared.errors import ApiError

router = APIRouter(tags=["chat"])

# ---- Ask a question: card M3-05 ------------------------------------------------------------


# The whole request must finish before the UI gives up (API_TIMEOUT_SECONDS, 60 s). Each model
# call is skipped, not started, if it couldn't finish in time (llm.RetryingLLM).
CHAT_DEADLINE_SECONDS = 50


def get_chat_llm(settings: Annotated[Settings, Depends(get_settings)]) -> LLM:
    """The model for /chat. Tests override this with RetryingLLM(StubLLM())."""
    return get_llm(settings)


@lru_cache
def _limiter(per_minute: int) -> RateLimiter:
    return RateLimiter(per_minute)


def get_rate_limiter(settings: Annotated[Settings, Depends(get_settings)]) -> RateLimiter:
    """This process's limit on questions per user (card M5-03). Tests override it."""
    return _limiter(settings.chat_rate_limit_per_minute)


# A plain `def`, not `async def`: the model calls block (see app/modules/llm/__init__.py).
@router.post("/chat", response_model=ChatResponse)
def chat(
    body: ChatRequest,
    user: CurrentUser,
    db: DbSession,
    llm: Annotated[LLM, Depends(get_chat_llm)],
    limiter: Annotated[RateLimiter, Depends(get_rate_limiter)],
) -> ChatResponse:
    wait = limiter.wait_for(user.user_id)
    if wait is not None:  # before anything is planned or searched: no model call is spent
        seconds = max(1, math.ceil(wait))
        raise ApiError(
            429,
            f"You're asking questions faster than the limit allows. Try again in {seconds} "
            "seconds.",
            headers={"Retry-After": str(seconds)},
        )
    deadline = time.monotonic() + CHAT_DEADLINE_SECONDS
    try:
        return pipeline.answer_question(db, llm, user, body, deadline=deadline)
    except pipeline.ChatFailed:
        raise ApiError(
            503, "The assistant couldn't answer right now. Please try again in a minute."
        ) from None


# ---- Conversations: card M3-06 -------------------------------------------------------------


# Listing and opening close the caller's conversations whose scope has changed (see
# chat/conversations.py), so both commit. Anyone else's conversation is "not found".
@router.get("/conversations", response_model=list[ConversationSummary])
def list_conversations(user: CurrentUser, db: DbSession) -> list[ConversationSummary]:
    found = conversations.list_open(db, user, scope_for(db, user))
    db.commit()
    return found


@router.get("/conversations/{conversation_id}", response_model=Conversation)
def get_conversation(conversation_id: str, user: CurrentUser, db: DbSession) -> Conversation:
    found = conversations.get_open(db, user, scope_for(db, user), conversation_id)
    db.commit()
    if found is None:
        raise ApiError(404, "No conversation with that ID.")
    return found


@router.delete("/conversations/{conversation_id}", status_code=204)
def delete_conversation(conversation_id: str, user: CurrentUser, db: DbSession) -> Response:
    if not conversations.delete_own(db, user, conversation_id):
        raise ApiError(404, "No conversation with that ID.")
    db.commit()
    return Response(status_code=204)


# ---- Quick questions: saved and suggested (chat/quick_questions.py) --------------------------


@router.get("/quick-questions", response_model=list[QuickQuestion])
def list_quick_questions(user: CurrentUser, db: DbSession) -> list[QuickQuestion]:
    return quick_questions.list_for(db, user)


@router.post("/quick-questions", response_model=QuickQuestion, status_code=201)
def save_quick_question(
    body: QuickQuestionCreate, user: CurrentUser, db: DbSession
) -> QuickQuestion:
    saved = quick_questions.save(db, user, body.text)
    db.commit()
    return saved


@router.delete("/quick-questions/{quick_question_id}", status_code=204)
def delete_quick_question(quick_question_id: str, user: CurrentUser, db: DbSession) -> Response:
    if not quick_questions.delete_own(db, user, quick_question_id):
        raise ApiError(404, "No saved question with that ID.")
    db.commit()
    return Response(status_code=204)
