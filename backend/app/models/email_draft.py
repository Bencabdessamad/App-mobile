import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, ForeignKey, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, CreatedAtMixin, UUIDPrimaryKey, utcnow, values_in
from .enums import DraftOrigin, DraftStatus
from .types import UTCDateTime

if TYPE_CHECKING:
    from .email import Email


class EmailDraft(UUIDPrimaryKey, CreatedAtMixin, Base):
    """A reply draft prepared for a received e-mail.

    JobHunter never sends mail: there is no "sent" status. A draft can at most be created in the
    user's Gmail drafts after an explicit confirmation; the user reviews and sends it from Gmail.
    Deleting the local e-mail removes this *local* row only: drafts already created in Gmail are
    never deleted from here (no Google call is made).
    """

    __tablename__ = "email_drafts"
    __table_args__ = (
        CheckConstraint(values_in("origin", DraftOrigin), name="origin_valid"),
        CheckConstraint(values_in("status", DraftStatus), name="status_valid"),
        CheckConstraint(
            f"status != '{DraftStatus.CREATED_IN_GMAIL.value}' "
            "OR (confirmed_at IS NOT NULL AND gmail_draft_id IS NOT NULL)",
            name="created_requires_confirmation",
        ),
    )

    email_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("emails.id", ondelete="CASCADE"), nullable=False, index=True
    )
    to_address: Mapped[str] = mapped_column(String(320), nullable=False)
    subject: Mapped[str] = mapped_column(String(998), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    origin: Mapped[str] = mapped_column(
        String(10), nullable=False, default=DraftOrigin.TEMPLATE.value,
        server_default=DraftOrigin.TEMPLATE.value,
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=DraftStatus.PROPOSED.value,
        server_default=DraftStatus.PROPOSED.value,
    )
    gmail_draft_id: Mapped[str | None] = mapped_column(String(255), unique=True)
    gmail_draft_message_id: Mapped[str | None] = mapped_column(String(255))
    confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, onupdate=utcnow, nullable=False
    )

    email: Mapped["Email"] = relationship(back_populates="drafts")
