import time
from typing import Annotated

from fastapi import APIRouter, Depends

from app.config import Settings, get_settings
from app.db import DbSession
from app.modules.auth.dependencies import CurrentUser
from app.modules.chat import pipeline
from app.modules.chat.schemas import ChatRequest, ChatResponse, Conversation, ConversationSummary
from app.modules.llm import LLM, get_llm
from app.shared.errors import ApiError, not_implemented

router = APIRouter(tags=["chat"])

# ---- Ask a question: card M3-05 ------------------------------------------------------------


# The whole request must finish before the UI gives up (API_TIMEOUT_SECONDS, 60 s). Each model
# call is skipped, not started, if it couldn't finish in time (llm.RetryingLLM).
CHAT_DEADLINE_SECONDS = 50


def get_chat_llm(settings: Annotated[Settings, Depends(get_settings)]) -> LLM:
    """The model for /chat. Tests override this with RetryingLLM(StubLLM())."""
    return get_llm(settings)


# A plain `def`, not `async def`: the model calls block (see app/modules/llm/__init__.py).
@router.post("/chat", response_model=ChatResponse)
def chat(
    body: ChatRequest,
    user: CurrentUser,
    db: DbSession,
    llm: Annotated[LLM, Depends(get_chat_llm)],
) -> ChatResponse:
    deadline = time.monotonic() + CHAT_DEADLINE_SECONDS
    try:
        return pipeline.answer_question(db, llm, user, body, deadline=deadline)
    except pipeline.ChatFailed:
        raise ApiError(
            503, "The assistant couldn't answer right now. Please try again in a minute."
        ) from None


# ---- Conversations: card M3-06 -------------------------------------------------------------


@router.get("/conversations", response_model=list[ConversationSummary])
def list_conversations(user: CurrentUser) -> list[ConversationSummary]:
    raise not_implemented("M3-06")


@router.get("/conversations/{conversation_id}", response_model=Conversation)
def get_conversation(conversation_id: str, user: CurrentUser) -> Conversation:
    raise not_implemented("M3-06")
