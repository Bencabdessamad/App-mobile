from datetime import datetime
from typing import Any

from sqlalchemy import JSON, CheckConstraint, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, CreatedAtMixin, UUIDPrimaryKey, json_shape, values_in
from .enums import GmailSyncMode, GmailSyncRunStatus, GmailSyncTrigger
from .types import UTCDateTime

_COUNTERS = (
    "messages_listed", "messages_fetched", "messages_created", "messages_updated",
    "messages_skipped_policy", "messages_deleted", "errors_count",
)


class GmailSyncRun(UUIDPrimaryKey, CreatedAtMixin, Base):
    """One execution of the Gmail synchronisation (history of runs; no FK to other tables)."""

    __tablename__ = "gmail_sync_runs"
    __table_args__ = (
        CheckConstraint(values_in("mode", GmailSyncMode), name="mode_valid"),
        CheckConstraint(values_in("trigger", GmailSyncTrigger), name="trigger_valid"),
        CheckConstraint(values_in("status", GmailSyncRunStatus), name="status_valid"),
        CheckConstraint(" AND ".join(f"{c} >= 0" for c in _COUNTERS), name="counters_non_negative"),
        CheckConstraint(json_shape("details", "object"), name="details_json_object"),
    )

    mode: Mapped[str] = mapped_column(String(12), nullable=False)
    trigger: Mapped[str] = mapped_column(String(12), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default=GmailSyncRunStatus.PENDING.value, index=True
    )
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    history_id_start: Mapped[str | None] = mapped_column(String(32))
    history_id_end: Mapped[str | None] = mapped_column(String(32))
    messages_listed: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    messages_fetched: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    messages_created: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    messages_updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    messages_skipped_policy: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    messages_deleted: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    errors_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    error_code: Mapped[str | None] = mapped_column(String(50))
    # Sanitised text only: never e-mail content, tokens or raw response bodies.
    error_detail: Mapped[str | None] = mapped_column(String(500))
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True))
