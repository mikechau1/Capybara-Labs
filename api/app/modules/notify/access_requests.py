"""Telling a department's owners about a new access request. Card M4-06 owns this file.

    notify_owners_of_request(db, background, requester, request)   # after the request commits

The router (card M4-04) calls it once the request is saved, and the message goes out after the
response, so a slow or broken webhook never delays or fails the request.
"""

import logging

from fastapi import BackgroundTasks
from sqlalchemy.orm import Session

from app.config import get_settings
from app.modules.notify.base import AccessRequestNotice
from app.modules.notify.discord_webhook import DiscordWebhookNotifier
from app.modules.policies.schemas import AccessRequest
from app.modules.sources.models import Department
from app.shared.types import Principal

log = logging.getLogger(__name__)

INBOX_PAGE = "access_inbox"  # the UI page's url_path (ui/core/navigation.py)


def notify_owners_of_request(
    db: Session, background: BackgroundTasks, requester: Principal, request: AccessRequest
) -> None:
    """Queue the message to the requested department's owners. Never raises: the request is
    already saved, and nothing here may turn that into an error for the requester."""
    try:
        department = db.get(Department, request.department)
        notice = AccessRequestNotice(
            requester_name=requester.display_name,
            requester_department=request.requester_department,
            requester_role=request.requester_role.value,
            department=request.department,
            department_name=department.name if department else request.department,
            source_type=request.source_type.value,
            justification=request.justification,
            inbox_url=f"{get_settings().ui_base_url.rstrip('/')}/{INBOX_PAGE}",
        )
        notifier = DiscordWebhookNotifier.from_db(db, request.department)
        background.add_task(notifier.notify_department_owners, request.department, notice)
    except Exception as exc:
        log.warning(
            "couldn't queue the owner notification",
            extra={"department": request.department, "error_type": type(exc).__name__},
        )
