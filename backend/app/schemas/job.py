import uuid
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

from app.models.enums import EmploymentType, JobStatus

from .common import UTCDatetime, blank_to_none, reject_null_fields


def _strip_required(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("must not be blank")
    return value


class JobCreate(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    company: str = Field(min_length=1, max_length=255)
    location: str | None = Field(default=None, max_length=255)
    description: str | None = None
    source: str = Field(default="manual", min_length=1, max_length=50)
    source_url: HttpUrl | None = None
    employment_type: EmploymentType | None = None
    salary: str | None = Field(default=None, max_length=100)
    score: int | None = Field(default=None, ge=0, le=100)
    score_reason: str | None = None
    status: JobStatus = JobStatus.NEW
    is_favorite: bool = False

    _strip = field_validator("title", "company", "source")(_strip_required)
    _blank_url = field_validator("source_url", mode="before")(blank_to_none)


class JobUpdate(BaseModel):
    """All fields optional (PATCH). Omitted fields are left untouched."""

    title: str | None = Field(default=None, min_length=1, max_length=255)
    company: str | None = Field(default=None, min_length=1, max_length=255)
    location: str | None = Field(default=None, max_length=255)
    description: str | None = None
    source: str | None = Field(default=None, min_length=1, max_length=50)
    source_url: HttpUrl | None = None  # explicit null clears the URL
    employment_type: EmploymentType | None = None
    salary: str | None = Field(default=None, max_length=100)
    score: int | None = Field(default=None, ge=0, le=100)
    score_reason: str | None = None
    status: JobStatus | None = None
    is_favorite: bool | None = None

    _blank_url = field_validator("source_url", mode="before")(blank_to_none)

    @model_validator(mode="after")
    def _no_nulls(self) -> Self:
        reject_null_fields(self, ("title", "company", "source", "status", "is_favorite"))
        for name in ("title", "company", "source"):
            value = getattr(self, name)
            if value is not None:
                setattr(self, name, _strip_required(value))
        return self


class JobRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    company: str
    location: str | None
    description: str | None
    source: str
    external_id: str | None
    source_url: str | None
    employment_type: EmploymentType | None
    salary: str | None
    score: int | None
    score_reason: str | None
    published_at: UTCDatetime | None
    scoring_provider: str | None
    scored_at: UTCDatetime | None
    status: JobStatus
    is_favorite: bool
    created_at: UTCDatetime
    updated_at: UTCDatetime
