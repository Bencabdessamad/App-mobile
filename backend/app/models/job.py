from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import JSON, Boolean, CheckConstraint, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, CreatedAtMixin, UUIDPrimaryKey, utcnow, values_in
from .enums import EmploymentType, JobStatus
from .types import UTCDateTime

if TYPE_CHECKING:
    from .application import Application


class Job(UUIDPrimaryKey, CreatedAtMixin, Base):
    __tablename__ = "jobs"
    __table_args__ = (
        # Provider identity; NULL external_id (manual jobs) never collides.
        UniqueConstraint("source", "external_id", name="uq_jobs_source_external_id"),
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
    external_id: Mapped[str | None] = mapped_column(String(255))
    source_url: Mapped[str | None] = mapped_column(String(2048), unique=True)
    employment_type: Mapped[str | None] = mapped_column(String(20))
    salary: Mapped[str | None] = mapped_column(String(100))
    score: Mapped[int | None] = mapped_column(Integer, index=True)
    score_reason: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # --- AI / deterministic scoring (see services/scoring_service.py) ---
    scoring_details: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    scoring_provider: Mapped[str | None] = mapped_column(String(50))  # None = never scored by the engine
    scored_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), index=True)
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
