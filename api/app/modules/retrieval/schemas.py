"""What the document viewer receives (issue #56). Shared contract with the UI: change both
sides in one PR."""

from datetime import datetime

from pydantic import BaseModel

from app.shared.types import Sensitivity, SourceType


class DocumentView(BaseModel):
    id: str
    title: str
    department: str
    source_type: SourceType
    sensitivity: Sensitivity
    # The item's own link: a web page for Discord, a repo path for docs, a placeholder for the
    # mock tickets (M4-07). The UI links only to real https addresses.
    link: str
    updated_at: datetime | None
    # The document's words, as ingested. Untrusted: the UI shows it as plain text, never markdown.
    text: str
