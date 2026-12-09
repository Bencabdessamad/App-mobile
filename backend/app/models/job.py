import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, CreatedAtMixin, UUIDPrimaryKey, utcnow, values_in
from .enums import EmploymentType, JobStatus
from .types import UTCDateTime

if TYPE_CHECKING:
    from .application import Application


class Job(UUIDPrimaryKey, CreatedAtMixin, Base):
    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint("score IS NULL OR (score >= 0 AND score <= 100)", name="score_range"),
        CheckConstraint(values_in("status", JobStatus), name="status_valid"),
        CheckConstraint(
            "employment_type IS NULL OR " + values_in("employment_type", EmploymentType),
            name="employment_type_valid",
        ),
    )

    title: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    company: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    location: Mapped[str | None] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(50), nullable=False, index=True, default="manual")
    # Optional (manual jobs); unique when provided (NULLs never collide).
    source_url: Mapped[str | None] = mapped_column(String(2048), unique=True)
    employment_type: Mapped[str | None] = mapped_column(String(20))
    salary: Mapped[str | None] = mapped_column(String(100))
    score: Mapped[int | None] = mapped_column(Integer, index=True)
    score_reason: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=JobStatus.NEW.value, index=True
    )
    is_favorite: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, onupdate=utcnow, nullable=False
    )

    applications: Mapped[list["Application"]] = relationship(
        back_populates="job", cascade="all, delete-orphan", passive_deletes=True
    )
