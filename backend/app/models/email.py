from datetime import datetime

from sqlalchemy import CheckConstraint, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, CreatedAtMixin, UUIDPrimaryKey, values_in
from .enums import EmailStatus
from .types import UTCDateTime


class Email(UUIDPrimaryKey, CreatedAtMixin, Base):
    __tablename__ = "emails"
    __table_args__ = (CheckConstraint(values_in("status", EmailStatus), name="status_valid"),)

    gmail_message_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    thread_id: Mapped[str | None] = mapped_column(String(255), index=True)
    sender: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    subject: Mapped[str] = mapped_column(String(998), nullable=False, default="")
    body_preview: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=EmailStatus.UNREAD.value, index=True
    )
