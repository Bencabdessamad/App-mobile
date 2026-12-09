import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, CheckConstraint, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, CreatedAtMixin, UUIDPrimaryKey, values_in
from .enums import CollectionRunStatus
from .types import UTCDateTime


class CollectionRun(UUIDPrimaryKey, CreatedAtMixin, Base):
    """One execution of the job collection engine (manual or scheduled)."""

    __tablename__ = "collection_runs"
    __table_args__ = (
        CheckConstraint(values_in("status", CollectionRunStatus), name="status_valid"),
        CheckConstraint(
            "jobs_found >= 0 AND jobs_created >= 0 AND jobs_updated >= 0 AND jobs_skipped >= 0",
            name="counters_non_negative",
        ),
    )

    # Comma-separated provider names covered by this run (e.g. "remotive").
    source: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=CollectionRunStatus.PENDING.value, index=True
    )
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    jobs_found: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    jobs_created: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    jobs_updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    jobs_skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_message: Mapped[str | None] = mapped_column(Text)
    # Per-provider breakdown: {"remotive": {"status": ..., "found": ..., ...}}
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON)
