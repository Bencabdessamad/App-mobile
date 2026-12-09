import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, ForeignKey, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, CreatedAtMixin, UUIDPrimaryKey, values_in
from .enums import ApplicationStatus
from .job import Job
from .types import UTCDateTime

if TYPE_CHECKING:
    from .email import Email


class Application(UUIDPrimaryKey, CreatedAtMixin, Base):
    __tablename__ = "applications"
    __table_args__ = (CheckConstraint(values_in("status", ApplicationStatus), name="status_valid"),)

    job_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    cv_pdf_path: Mapped[str | None] = mapped_column(String(1024))
    linkedin_message: Mapped[str | None] = mapped_column(Text)
    cover_letter: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ApplicationStatus.DRAFT.value, index=True
    )
    applied_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    job: Mapped[Job] = relationship(back_populates="applications")
    # Mails keep existing when an application disappears: the database sets their link to NULL.
    emails: Mapped[list["Email"]] = relationship(back_populates="application", passive_deletes=True)
