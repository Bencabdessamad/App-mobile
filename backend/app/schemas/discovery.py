import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import CollectionRunStatus

from .common import UTCDatetime


class SourceRead(BaseModel):
    name: str
    display_name: str
    available: bool
    configured: bool
    reason: str | None
    capabilities: list[str]


class CollectionRunCreate(BaseModel):
    sources: list[str] | None = Field(
        default=None, description="Provider names; omit to use every active provider."
    )
    query: str | None = Field(default=None, max_length=100, description="Keyword search.")
    limit: int | None = Field(default=None, ge=1, le=5000, description="Max jobs per provider.")


class CollectionRunRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    source: str
    status: CollectionRunStatus
    started_at: UTCDatetime | None
    finished_at: UTCDatetime | None
    jobs_found: int
    jobs_created: int
    jobs_updated: int
    jobs_skipped: int
    error_message: str | None
    details: dict[str, Any] | None
    created_at: UTCDatetime
