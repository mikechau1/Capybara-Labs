"""Quick questions: a user's saved questions, plus suggestions for their kind of user. Card M3-06.

    GET    /quick-questions        the caller's saved questions, newest first, then suggestions
    POST   /quick-questions        save one ({"text": ...}); saving one again returns it
    DELETE /quick-questions/{id}   delete one of the caller's own; anyone else's is "not found"

People ask the same things again (a weekly status, a runbook step), so the Ask page shows these
as one-click buttons. Suggestions are fixed here per department and role, and per admin: each
is written against the demo company's data (seed/) so that it gets a useful answer for that
kind of user, and the set shows what that user can and can't read. Asking one goes through
POST /chat like any question: the scope check is the same, so a suggestion never shows anyone
more than typing it would.

A suggestion the user has saved is listed once, as saved. Saved questions are the user's own:
only they can list or delete them.
"""

import uuid

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.modules.chat import models
from app.modules.chat.schemas import QuickQuestion
from app.shared.errors import ApiError
from app.shared.types import Principal

MAX_SAVED = 20  # per user: enough for routines, few enough to stay one-click

# Cross-department questions show the "only the public items were searched" notice: Finance's
# vendor payments for Engineering, Engineering's work for Finance.
_ENG_RUNBOOK = "How do I re-run a failed payments export batch?"
_VENDOR_PAYMENTS = "What's blocking the Q4 vendor payments?"
_ENG_WORK = "What is the Engineering team working on?"
_PAYMENTS_HOLD = "What's the status of the Q4 vendor payments hold?"

SUGGESTED: dict[tuple[str, str], list[str]] = {
    ("engineering", "member"): [
        _ENG_RUNBOOK,
        "When is the holiday deploy freeze, and what's allowed during it?",
        "How many open Engineering tickets are there?",
        _VENDOR_PAYMENTS,
        "What does Engineering plan to ship in Q1 2027?",
        "How fast must on-call respond to a SEV1 incident?",
        "What's the public API rate limit?",
        "What does the purchasing policy require over 5,000 dollars?",
    ],
    ("engineering", "manager"): [
        "What happened in the November staging API key incident?",
        "Which accounts did Engineering's Q4 production access review flag?",
        _ENG_RUNBOOK,
        _VENDOR_PAYMENTS,
        "What did the 2026 penetration test find?",
        "Which Q1 2027 roadmap items does Maya Chen lead?",
        "Which Engineering tickets are urgent right now?",
    ],
    ("engineering", "owner"): [
        "What happened in the November staging API key incident?",
        "Which accounts did Engineering's Q4 production access review flag?",
        "How many open Engineering tickets are there?",
        _VENDOR_PAYMENTS,
        "When will the penetration test's high finding be retested?",
        "What's planned for Q1 2027, and what moved to Q2?",
        "What happens after a SEV1 incident is resolved?",
        "What does Finance's purchasing policy say about software subscriptions?",
    ],
    ("finance", "member"): [
        _PAYMENTS_HOLD,
        "What are the key dates for the Q4 close?",
        "How much can I expense for meals and hotels when travelling?",
        _ENG_WORK,
        "When are department budget requests due for 2027?",
        "What does the purchasing policy require for orders over 25,000 dollars?",
        "By when must an invoice be approved to make Friday's payment run?",
        "What does Engineering's incident process say about the status page?",
    ],
    ("finance", "manager"): [
        "What are the 2027 compensation bands?",
        "What happened with the vendor bank change fraud attempt?",
        _PAYMENTS_HOLD,
        _ENG_WORK,
        "What did the 2026 external audit find?",
        "Who approves the 2027 budget, and when?",
        "What happens to late department budget requests?",
        "What's Engineering's release schedule?",
    ],
    ("finance", "owner"): [
        "What happened with the vendor bank change fraud attempt?",
        "What are the 2027 compensation bands?",
        _PAYMENTS_HOLD,
        "How many open Finance tickets are there?",
        "What's the fix for the audit's segregation of duties finding?",
        "When is the first draft of the 2027 budget due?",
        "What are the purchasing approval thresholds?",
        "How does Engineering rank incident severity?",
    ],
}
# The admin runs the system and reads only what their own role allows (an Engineering member in
# the demo), which these show.
SUGGESTED_FOR_ADMIN = [
    "What does the engineering handbook say about on-call?",
    "What's the vendor payment policy?",
    _ENG_RUNBOOK,
    _VENDOR_PAYMENTS,
    "What severity levels does the incident response process define?",
    "Which payments export work is on the Q1 2027 roadmap?",
    "How long do employees have to submit expenses?",
    "What happens when an API key goes over its rate limit?",
]


def suggested_for(principal: Principal) -> list[str]:
    if principal.is_admin:
        return SUGGESTED_FOR_ADMIN
    return SUGGESTED.get((principal.department, principal.role), [])


def list_for(db: Session, principal: Principal) -> list[QuickQuestion]:
    rows = db.scalars(
        select(models.QuickQuestion)
        .where(models.QuickQuestion.user_id == principal.user_id)
        .order_by(models.QuickQuestion.created_at.desc(), models.QuickQuestion.id)
    ).all()
    saved = [QuickQuestion(id=str(r.id), text=r.text, suggested=False) for r in rows]
    texts = {q.text for q in saved}
    suggestions = [
        QuickQuestion(id=None, text=text, suggested=True)
        for text in suggested_for(principal)
        if text not in texts
    ]
    return saved + suggestions


def save(db: Session, principal: Principal, text: str) -> QuickQuestion:
    """Saves `text` for the caller, or returns it if already saved. 409 past MAX_SAVED. Not
    committed."""
    text = " ".join(text.split())
    existing = _find(db, principal, text)
    if existing is None:
        count = db.scalar(
            select(func.count())
            .select_from(models.QuickQuestion)
            .where(models.QuickQuestion.user_id == principal.user_id)
        )
        if count >= MAX_SAVED:
            raise ApiError(
                409, f"You have {MAX_SAVED} saved questions. Delete one to save another."
            )
        # Two saves at once (two tabs) keep one row: the unique key decides, not the read above.
        db.execute(
            insert(models.QuickQuestion)
            .values(user_id=principal.user_id, text=text)
            .on_conflict_do_nothing(constraint="uq_quick_questions_user_text")
        )
        existing = _find(db, principal, text)
    return QuickQuestion(id=str(existing.id), text=existing.text, suggested=False)


def delete_own(db: Session, principal: Principal, quick_question_id: str) -> bool:
    """Deletes the caller's saved question; False if it isn't theirs. Not committed."""
    try:
        key = uuid.UUID(quick_question_id)
    except ValueError:
        return False
    deleted = db.execute(
        delete(models.QuickQuestion).where(
            models.QuickQuestion.id == key,
            models.QuickQuestion.user_id == principal.user_id,
        )
    )
    return deleted.rowcount > 0


def _find(db: Session, principal: Principal, text: str) -> models.QuickQuestion | None:
    return db.scalars(
        select(models.QuickQuestion).where(
            models.QuickQuestion.user_id == principal.user_id,
            models.QuickQuestion.text == text,
        )
    ).first()
