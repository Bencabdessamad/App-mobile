"""Request / response models of the manual Gmail synchronisation (J3b).

Explicit fields only, and never built by serialising the ORM row: no token, no e-mail content (subject, sender,
body, attachment) and no free text from Google can be added by accident. ``details`` goes through a closed
allow-list; anything else stored there is dropped.
"""
import re
import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.models import GmailSyncRun
from app.services.gmail_sync_service import RUN_ERROR_TEXT

from .common import UTCDatetime

_CODE = re.compile(r"^[a-z][a-z0-9_]{0,49}$")
_KNOWN_TEXTS = frozenset(RUN_ERROR_TEXT.values())


class SyncStartRequest(BaseModel):
    """Everything is optional; nothing here can steer the Gmail query (no label, no search, no id)."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["auto", "full"] = "auto"  # auto = incremental when a cursor exists, else the bounded window
    max_messages: int | None = Field(default=None, ge=1, le=2000)  # capped by GMAIL_SYNC_INITIAL_MAX_MESSAGES


class SyncCounts(BaseModel):
    listed: int
    fetched: int
    created: int
    updated: int
    skipped_policy: int
    deleted: int
    errors: int


class SyncCoverage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["window"] | None = None
    label: Literal["INBOX"] | None = None
    since: datetime | None = None
    days: int | None = Field(default=None, ge=0)
    max_messages: int | None = Field(default=None, ge=0)
    truncated_by_limit: bool | None = None


class SyncDetails(BaseModel):
    model_config = ConfigDict(extra="ignore")

    requested_mode: Literal["auto", "full", "incremental"] | None = None
    fallback: Literal["history_expired"] | None = None
    coverage: SyncCoverage | None = None
    malformed: int | None = Field(default=None, ge=0)
    too_large: int | None = Field(default=None, ge=0)
    vanished: int | None = Field(default=None, ge=0)


class GmailSyncRunSummary(BaseModel):
    id: uuid.UUID
    mode: Literal["full", "incremental"]
    trigger: Literal["manual", "scheduled"]
    status: Literal["pending", "running", "completed", "failed", "partial"]
    active: bool  # true only for the run executing in THIS process right now
    created_at: UTCDatetime
    started_at: UTCDatetime | None = None
    finished_at: UTCDatetime | None = None
    duration_seconds: float | None = None
    counts: SyncCounts
    error_code: str | None = None
    error_detail: str | None = None


class GmailSyncRunRead(GmailSyncRunSummary):
    history_id_start: str | None = None
    history_id_end: str | None = None
    details: SyncDetails


class GmailSyncRunList(BaseModel):
    items: list[GmailSyncRunSummary]
    active_run_id: uuid.UUID | None = None


def _summary_fields(run: GmailSyncRun, active_run_id: uuid.UUID | None) -> dict[str, Any]:
    duration = None
    if run.started_at is not None and run.finished_at is not None:
        duration = max(0.0, (run.finished_at - run.started_at).total_seconds())
    return {
        "id": run.id, "mode": run.mode, "trigger": run.trigger, "status": run.status,
        "active": run.id == active_run_id, "created_at": run.created_at, "started_at": run.started_at,
        "finished_at": run.finished_at, "duration_seconds": duration,
        "counts": SyncCounts(
            listed=run.messages_listed, fetched=run.messages_fetched, created=run.messages_created,
            updated=run.messages_updated, skipped_policy=run.messages_skipped_policy,
            deleted=run.messages_deleted, errors=run.errors_count,
        ),
        # only our own codes / our own fixed texts: nothing that came from Google can pass through
        "error_code": run.error_code if run.error_code and _CODE.match(run.error_code) else None,
        "error_detail": run.error_detail if run.error_detail in _KNOWN_TEXTS else None,
    }


def to_summary(run: GmailSyncRun, active_run_id: uuid.UUID | None) -> GmailSyncRunSummary:
    return GmailSyncRunSummary(**_summary_fields(run, active_run_id))


def to_read(run: GmailSyncRun, active_run_id: uuid.UUID | None) -> GmailSyncRunRead:
    try:
        details = SyncDetails.model_validate(run.details or {})
    except ValidationError:
        details = SyncDetails()  # a malformed stored value is dropped, never echoed
    return GmailSyncRunRead(
        **_summary_fields(run, active_run_id),
        history_id_start=run.history_id_start, history_id_end=run.history_id_end, details=details,
    )
