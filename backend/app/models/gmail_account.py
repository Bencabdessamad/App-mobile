from datetime import datetime

from sqlalchemy import JSON, CheckConstraint, Integer, String, Text, text
from sqlalchemy.orm import Mapped, deferred, mapped_column

from .base import Base, CreatedAtMixin, UUIDPrimaryKey, json_shape, utcnow, values_in
from .enums import GmailAccountStatus
from .types import UTCDateTime


class GmailAccount(UUIDPrimaryKey, CreatedAtMixin, Base):
    """The single Gmail connection of this personal, single-user app.

    Singleton: ``slot`` is UNIQUE and constrained to 1, so the database itself refuses a second
    account. There is deliberately no user/account foreign key anywhere. No access token and no
    OAuth client secret is ever stored: only the AES-256-GCM encrypted refresh token
    (``app/gmail/crypto.py`` envelope, ``v1.<nonce>.<ciphertext>``).
    """

    __tablename__ = "gmail_accounts"
    __table_args__ = (
        CheckConstraint("slot = 1", name="single_account"),
        CheckConstraint(values_in("status", GmailAccountStatus), name="status_valid"),
        # A raw Google refresh token ("1//...") can never be written by mistake: only the envelope.
        CheckConstraint("substr(refresh_token_encrypted, 1, 3) = 'v1.'", name="token_is_encrypted"),
        CheckConstraint(json_shape("granted_scopes", "array", nullable=False), name="scopes_json_array"),
    )

    slot: Mapped[int] = mapped_column(Integer, nullable=False, unique=True, default=1, server_default=text("1"))
    google_email: Mapped[str] = mapped_column(String(320), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=GmailAccountStatus.CONNECTED.value,
        server_default=GmailAccountStatus.CONNECTED.value,
    )
    refresh_token_encrypted: Mapped[str] = deferred(mapped_column(Text, nullable=False))
    granted_scopes: Mapped[list[str]] = mapped_column(JSON(none_as_null=True), nullable=False)
    connected_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)
    token_updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utcnow)
    # Incremental-sync cursor (Gmail historyId is an opaque, ever-growing number kept as a string).
    history_id: Mapped[str | None] = mapped_column(String(32))
    history_id_updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_sync_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_success_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # Short machine code (e.g. "invalid_grant"); never a response body or a token.
    last_error_code: Mapped[str | None] = mapped_column(String(50))
    last_error_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=utcnow, onupdate=utcnow, nullable=False
    )

    def __repr__(self) -> str:  # never include the token, nor the address
        return f"<GmailAccount id={self.id} status={self.status}>"

    __str__ = __repr__
