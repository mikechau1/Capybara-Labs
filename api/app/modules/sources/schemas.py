from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from app.shared.types import Sensitivity, SourceType


class SourceStatus(BaseModel):
    id: str
    name: str
    department: str
    source_type: SourceType
    default_sensitivity: Sensitivity | None
    item_count: int  # documents currently searchable (deleted ones aren't counted)
    last_sync_at: datetime | None  # when the last run finished, whether it worked or not
    # "running" only while a run actually holds the source's lock.
    last_sync_status: Literal["never", "ok", "running", "failed"]
    last_error: str | None = None  # only with "failed"; never holds document text


class SyncStarted(BaseModel):
    source: str
    status: Literal["started"] = "started"
