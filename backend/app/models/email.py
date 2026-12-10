import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    String,
    Text,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .base import Base, CreatedAtMixin, UUIDPrimaryKey, json_shape, values_in
from .enums import (
    ApplicationStatus,
    EmailCategory,
    EmailClassifier,
    EmailDirection,
    EmailMatchStatus,
    EmailStatus,
)
from .types import UTCDateTime

if TYPE_CHECKING:
    from .application import Application
    from .email_draft import EmailDraft

# Everything that identifies or derives from a message once it no longer exists in Gmail.
# The tombstone CHECK below forces all of it to be wiped when ``gmail_deleted_at`` is set.
TOMBSTONE_WIPED_NULL = (
    "body_preview", "sender_name", "reply_to", "recipients", "label_ids", "attachments",
    "rfc_message_id", "in_reply_to", "references_header", "category", "category_confidence",
    "classifier", "interview_at", "extracted", "suggested_application_status", "security_flags",
    "match_reason", "history_id", "category_explanation", "category_indicators", "classified_at",
)
_TOMBSTONE_SQL = (
    "gmail_deleted_at IS NULL OR (sender = '' AND subject = '' AND has_attachments = 0 AND "
    + " AND ".join(f"{c} IS NULL" for c in TOMBSTONE_WIPED_NULL)
    + ")"
)


class Email(UUIDPrimaryKey, CreatedAtMixin, Base):
    """A synchronised Gmail message.

    Identity / dedupe key: ``gmail_message_id`` (UNIQUE) - the upsert key of every sync.
    The link with an application is effective only when ``application_id IS NOT NULL``
    (``ON DELETE SET NULL`` cannot touch ``match_status``).
    """

    __tablename__ = "emails"
    __table_args__ = (
        CheckConstraint(values_in("status", EmailStatus), name="status_valid"),
        CheckConstraint(values_in("direction", EmailDirection), name="direction_valid"),
        CheckConstraint(
            "category IS NULL OR " + values_in("category", EmailCategory), name="category_valid"
        ),
        CheckConstraint(
            "classifier IS NULL OR " + values_in("classifier", EmailClassifier), name="classifier_valid"
        ),
        CheckConstraint(
            "suggested_application_status IS NULL OR "
            + values_in("suggested_application_status", ApplicationStatus),
            name="suggested_status_valid",
        ),
        CheckConstraint(values_in("match_status", EmailMatchStatus), name="match_status_valid"),
        CheckConstraint(
            "category_confidence IS NULL OR (category_confidence >= 0 AND category_confidence <= 1)",
            name="category_confidence_range",
        ),
        CheckConstraint(
            "match_confidence IS NULL OR (match_confidence >= 0 AND match_confidence <= 1)",
            name="match_confidence_range",
        ),
        CheckConstraint(
            f"NOT (match_status = '{EmailMatchStatus.UNMATCHED.value}' AND application_id IS NOT NULL)",
            name="unmatched_has_no_application",
        ),
        CheckConstraint(json_shape("recipients", "array"), name="recipients_json_array"),
        CheckConstraint(json_shape("label_ids", "array"), name="label_ids_json_array"),
        CheckConstraint(json_shape("attachments", "array"), name="attachments_json_array"),
        CheckConstraint(json_shape("extracted", "object"), name="extracted_json_object"),
        CheckConstraint(json_shape("category_indicators", "array"), name="category_indicators_json_array"),
        CheckConstraint(json_shape("security_flags", "object"), name="security_flags_json_object"),
        CheckConstraint(_TOMBSTONE_SQL, name="tombstone_is_wiped"),
        Index("ix_emails_application_id_received_at", "application_id", "received_at"),
    )

    # --- original columns (migration 0001), unchanged ---
    gmail_message_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    thread_id: Mapped[str | None] = mapped_column(String(255), index=True)
    sender: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    subject: Mapped[str] = mapped_column(String(998), nullable=False, default="")
    # Plain-text preview only (the service caps it); never HTML, full body or attachments.
    body_preview: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=EmailStatus.UNREAD.value, index=True
    )

    # --- Gmail identity (incremental sync, threading) ---
    history_id: Mapped[str | None] = mapped_column(String(32))
    # RFC 5322 Message-ID header. Not unique: a mail sent to oneself yields two Gmail messages.
    rfc_message_id: Mapped[str | None] = mapped_column(String(998), index=True)
    in_reply_to: Mapped[str | None] = mapped_column(String(998))
    references_header: Mapped[str | None] = mapped_column(Text)
    gmail_deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    # --- metadata ---
    sender_name: Mapped[str | None] = mapped_column(String(255))
    reply_to: Mapped[str | None] = mapped_column(String(320))
    recipients: Mapped[list[Any] | None] = mapped_column(JSON(none_as_null=True))
    direction: Mapped[str] = mapped_column(
        String(10), nullable=False, default=EmailDirection.INBOUND.value,
        server_default=EmailDirection.INBOUND.value,
    )
    label_ids: Mapped[list[Any] | None] = mapped_column(JSON(none_as_null=True))
    has_attachments: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    # Name / MIME type / size only; attachment content is never downloaded.
    attachments: Mapped[list[Any] | None] = mapped_column(JSON(none_as_null=True))
    synced_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    # --- classification / extraction (suggestions: never applied automatically) ---
    category: Mapped[str | None] = mapped_column(String(30), index=True)
    category_confidence: Mapped[float | None] = mapped_column(Float)
    classifier: Mapped[str | None] = mapped_column(String(10))
    # J4: why (a fixed sentence built from rule descriptions, never a quote of the message) and which rules matched.
    category_explanation: Mapped[str | None] = mapped_column(String(500))
    category_indicators: Mapped[list[Any] | None] = mapped_column(JSON(none_as_null=True))
    classified_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    interview_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), index=True)
    extracted: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
    suggested_application_status: Mapped[str | None] = mapped_column(String(20))
    security_flags: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))

    # --- link with an application ---
    application_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("applications.id", ondelete="SET NULL")
    )
    match_status: Mapped[str] = mapped_column(
        String(12), nullable=False, default=EmailMatchStatus.UNMATCHED.value,
        server_default=EmailMatchStatus.UNMATCHED.value,
    )
    match_confidence: Mapped[float | None] = mapped_column(Float)
    match_reason: Mapped[str | None] = mapped_column(String(255))

    application: Mapped["Application | None"] = relationship(back_populates="emails")
    drafts: Mapped[list["EmailDraft"]] = relationship(
        back_populates="email", cascade="all, delete-orphan", passive_deletes=True
    )
