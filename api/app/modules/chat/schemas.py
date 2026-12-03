"""What the chat page receives. Shared contract with the UI: change both sides in one PR."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.shared.answer_text import visible
from app.shared.types import Sensitivity, SourceType

MAX_QUESTION_CHARS = 4000  # the planner's limit too (chat.planner.MAX_QUESTION_CHARS)


class ChatRequest(BaseModel):
    question: str = Field(max_length=MAX_QUESTION_CHARS)
    conversation_id: str | None = None  # None starts a new conversation

    @field_validator("question")
    @classmethod
    def _has_visible_text(cls, question: str) -> str:
        if not visible(question):
            raise ValueError("the question is empty")
        return question


class Source(BaseModel):
    number: int  # matches [n] in the answer text
    title: str
    department: str
    source_type: SourceType
    link: str
    snippet: str
    # For the document viewer (GET /documents/{id}, issue #56). None for a ticket count (card
    # M4-08), which has no document, and for answers stored before the viewer existed.
    document_id: str | None = None
    # How widely the item may be read, shown next to it: a public item of a department the
    # asker can't otherwise read is labelled as such, so it doesn't look like a leak. None for
    # answers stored before it was kept. A ticket count has the highest level it counted.
    sensitivity: Sensitivity | None = None


class DeniedPool(BaseModel):
    department: str
    source_type: SourceType


class ChatResponse(BaseModel):
    conversation_id: str
    # Markdown, safe to render as it is with st.markdown (chat/answering.py, card M3-04). It is
    # full of escapes and word joiners: anything else that needs the words uses
    # app.shared.answer_text.plain_text.
    answer: str
    sources: list[Source]
    denied: list[DeniedPool]  # drives "You don't have access to ..." and Request access
    status: Literal["answered", "no_access", "nothing_found"]


class ConversationSummary(BaseModel):
    id: str
    title: str
    updated_at: datetime


class Message(BaseModel):
    role: Literal["user", "assistant"]
    text: str
    sources: list[Source] = []
    denied: list[DeniedPool] = []
    # An answer's ChatResponse.status. None on questions, and on answers stored before it was
    # kept (migration 0009), which the page shows as "answered".
    status: Literal["answered", "no_access", "nothing_found"] | None = None


class Conversation(ConversationSummary):
    messages: list[Message]


MAX_QUICK_QUESTION_CHARS = 500  # the quick_questions.text check (migration 0011)


class QuickQuestion(BaseModel):
    id: str | None  # None for a suggestion, which can't be deleted
    text: str
    suggested: bool


class QuickQuestionCreate(BaseModel):
    text: str = Field(max_length=MAX_QUICK_QUESTION_CHARS)

    @field_validator("text")
    @classmethod
    def _has_visible_text(cls, text: str) -> str:
        if not visible(text):
            raise ValueError("the question is empty")
        return text
