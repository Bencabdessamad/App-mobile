import uuid
from typing import TYPE_CHECKING, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.enums import (
    EmailCategory,
    EmailClassifier,
    EmailDirection,
    EmailMatchStatus,
    EmailStatus,
)

from .common import UTCDatetime, reject_null_fields


class EmailCreate(BaseModel):
    gmail_message_id: str = Field(min_length=1, max_length=255)
    thread_id: str | None = Field(default=None, max_length=255)
    sender: str = Field(min_length=1, max_length=320)
    subject: str = Field(default="", max_length=998)
    body_preview: str | None = None
    received_at: UTCDatetime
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
    received_at: UTCDatetime
    status: EmailStatus
    created_at: UTCDatetime
    # J4: classification (rules only). ``category`` is null until the message has been classified.
    category: EmailCategory | None = None
    category_confidence: float | None = None
    classifier: EmailClassifier | None = None
    category_explanation: str | None = None
    category_indicators: list[str] | None = None
    classified_at: UTCDatetime | None = None


class ClassifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=100, ge=1, le=500)


class ClassifyResponse(BaseModel):
    """Counts only: no subject, sender or body of any message."""

    processed: int
    classified: dict[str, int]
    skipped: int
    remaining: int


# ----------------------------------------------------------------------------------------------------- J5a: reading
if TYPE_CHECKING:
    from app.models import Email


class EmailListItem(BaseModel):
    """A message in a list: identity, who/when/what, a one-line preview (<= 200 characters) and its classification."""

    id: uuid.UUID
    thread_id: str | None
    sender: str
    sender_name: str | None
    subject: str
    preview: str | None
    received_at: UTCDatetime
    status: EmailStatus
    direction: EmailDirection
    gmail_unread: bool  # Gmail's own read state (the UNREAD label); ``status`` is the local, user-owned state
    has_attachments: bool
    category: EmailCategory | None
    category_confidence: float | None
    classifier: EmailClassifier | None
    application_id: uuid.UUID | None
    match_status: EmailMatchStatus

    @classmethod
    def from_email(cls, email: "Email") -> "EmailListItem":
        from app.services.email_service import list_preview

        return cls(
            id=email.id, thread_id=email.thread_id, sender=email.sender, sender_name=email.sender_name,
            subject=email.subject, preview=list_preview(email.body_preview), received_at=email.received_at,
            status=email.status, direction=email.direction, has_attachments=email.has_attachments,  # type: ignore[arg-type]
            gmail_unread="UNREAD" in (email.label_ids or []),
            category=email.category, category_confidence=email.category_confidence,  # type: ignore[arg-type]
            classifier=email.classifier, application_id=email.application_id,  # type: ignore[arg-type]
            match_status=email.match_status,  # type: ignore[arg-type]
        )


class EmailPage(BaseModel):
    items: list[EmailListItem]
    next_cursor: str | None  # opaque; pass it back as ``cursor``. Null on the last page.


class AttachmentInfo(BaseModel):
    """Description only: the attachment itself is never downloaded."""

    filename: str | None = None
    mime_type: str | None = None
    size: int | None = None


class EmailDetail(BaseModel):
    """One message: the list fields, the stored text (<= 4000 characters), the recipients and the J4 explanation."""

    id: uuid.UUID
    thread_id: str | None
    sender: str
    sender_name: str | None
    reply_to: str | None
    recipients: list[str]
    subject: str
    body_preview: str | None
    received_at: UTCDatetime
    synced_at: UTCDatetime | None
    status: EmailStatus
    direction: EmailDirection
    label_ids: list[str]
    gmail_unread: bool  # Gmail's own read state (the UNREAD label); ``status`` is the local, user-owned state
    has_attachments: bool
    attachments: list[AttachmentInfo]
    category: EmailCategory | None
    category_confidence: float | None
    classifier: EmailClassifier | None
    category_explanation: str | None
    category_indicators: list[str]
    classified_at: UTCDatetime | None
    application_id: uuid.UUID | None
    match_status: EmailMatchStatus
    match_confidence: float | None
    match_reason: str | None

    @classmethod
    def from_email(cls, email: "Email") -> "EmailDetail":
        from app.services.email_service import detail_body

        return cls(
            id=email.id, thread_id=email.thread_id, sender=email.sender, sender_name=email.sender_name,
            reply_to=email.reply_to, recipients=[str(r) for r in (email.recipients or [])], subject=email.subject,
            body_preview=detail_body(email.body_preview), received_at=email.received_at, synced_at=email.synced_at,
            status=email.status, direction=email.direction,  # type: ignore[arg-type]
            label_ids=[str(x) for x in (email.label_ids or [])], gmail_unread="UNREAD" in (email.label_ids or []),
            has_attachments=email.has_attachments,
            attachments=[AttachmentInfo.model_validate(a) for a in (email.attachments or []) if isinstance(a, dict)],
            category=email.category, category_confidence=email.category_confidence,  # type: ignore[arg-type]
            classifier=email.classifier, category_explanation=email.category_explanation,  # type: ignore[arg-type]
            category_indicators=[str(x) for x in (email.category_indicators or [])],
            classified_at=email.classified_at, application_id=email.application_id,
            match_status=email.match_status, match_confidence=email.match_confidence,  # type: ignore[arg-type]
            match_reason=email.match_reason,
        )


class EmailThread(BaseModel):
    thread_id: str
    items: list[EmailListItem]  # oldest first
    has_more: bool  # more messages exist than the 200 returned


class EmailPatch(BaseModel):
    """The user's correction. Only these two fields exist: nothing else of a message can be edited.

    * ``category``: sets a MANUAL classification (never overwritten by the synchronisation or the J4 batch). It can be
      replaced by another category, but not cleared: there is no reclassification that erases a manual choice.
    * ``status``: the local state (``unread`` / ``read`` / ``processed`` / ``archived``). It is yours: a synchronisation
      never changes it. Gmail's own read state is ``gmail_unread`` (read-only). Gmail itself is never written.
    """

    model_config = ConfigDict(extra="forbid")

    category: EmailCategory | None = None
    status: EmailStatus | None = None

    @model_validator(mode="after")
    def _something_to_change(self) -> Self:
        reject_null_fields(self, ("category", "status"))
        if not self.model_fields_set:
            raise ValueError("provide category and/or status")
        return self
