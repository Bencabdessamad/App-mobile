import uuid
from datetime import datetime
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.enums import ApplicationStatus

from .common import reject_null_fields


def _check_pdf_path(value: str | None) -> str | None:
    if value is None:
        return value
    if not value.lower().endswith(".pdf") or ".." in value.replace("\\", "/").split("/"):
        raise ValueError("cv_pdf_path must be a .pdf path without '..' segments")
    return value


class ApplicationCreate(BaseModel):
    job_id: uuid.UUID
    cv_pdf_path: str | None = Field(default=None, max_length=1024)
    linkedin_message: str | None = None
    cover_letter: str | None = None
    status: ApplicationStatus = ApplicationStatus.DRAFT
    applied_at: datetime | None = None

    _pdf = field_validator("cv_pdf_path")(_check_pdf_path)


class ApplicationUpdate(BaseModel):
    cv_pdf_path: str | None = Field(default=None, max_length=1024)
    linkedin_message: str | None = None
    cover_letter: str | None = None
    status: ApplicationStatus | None = None
    applied_at: datetime | None = None

    _pdf = field_validator("cv_pdf_path")(_check_pdf_path)

    @model_validator(mode="after")
    def _no_nulls(self) -> Self:
        reject_null_fields(self, ("status",))
        return self


class ApplicationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    job_id: uuid.UUID
    cv_pdf_path: str | None
    linkedin_message: str | None
    cover_letter: str | None
    status: ApplicationStatus
    applied_at: datetime | None
    created_at: datetime
