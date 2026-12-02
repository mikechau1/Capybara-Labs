"""What the notify module sends, and the one operation every notifier has. Card M4-06.

A notifier tells a department's owners about something that needs them, outside the app. It
never decides anything: approval happens only in the app. Delivery is best effort:
`notify_department_owners` never raises; a failure is logged and dropped.
"""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class AccessRequestNotice:
    """A new access request, for the owners of the department it asks. The requester's text
    (name, justification) is untrusted: each notifier makes it safe for its own medium."""

    requester_name: str
    requester_department: str
    requester_role: str
    department: str  # the id: which owners to tell
    department_name: str  # for people: "Finance"
    source_type: str
    justification: str
    inbox_url: str  # the app's Access requests inbox, where the owners decide


class Notifier(Protocol):
    def notify_department_owners(self, department: str, notice: AccessRequestNotice) -> None:
        """Best effort: never raises."""
        ...
