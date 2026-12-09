import uuid
from datetime import datetime
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.enums import EmailStatus

from .common import reject_null_fields


class EmailCreate(BaseModel):
    gmail_message_id: str = Field(min_length=1, max_length=255)
    thread_id: str | None = Field(default=None, max_length=255)
    sender: str = Field(min_length=1, max_length=320)
    subject: str = Field(default="", max_length=998)
    body_preview: str | None = None
    received_at: datetime
    status: EmailStatus = EmailStatus.UNREAD


class EmailUpdate(BaseModel):
    thread_id: str | None = Field(default=None, max_length=255)
    subject: str | None = Field(default=None, max_length=998)
    body_preview: str | None = None
    status: EmailStatus | None = None

    @model_validator(mode="after")
    def _no_nulls(self) -> Self:
        reject_null_fields(self, ("subject", "status"))
        return self


class EmailRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    gmail_message_id: str
    thread_id: str | None
    sender: str
    subject: str
    body_preview: str | None
    received_at: datetime
    status: EmailStatus
    created_at: datetime
