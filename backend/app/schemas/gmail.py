"""Responses of the Gmail connection endpoints. Explicit fields only: no token, code, state, verifier or
client secret can be added by accident (these schemas are never built from the ORM object)."""
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .common import UTCDatetime, safe_code


class StartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope_level: Literal["readonly"] = "readonly"  # J2: read-only consent only


class StartResponse(BaseModel):
    authorization_url: str
    expires_at: UTCDatetime
    redirect_uri: str


class PendingFlowInfo(BaseModel):
    active: bool
    expires_at: UTCDatetime | None = None


class OAuthResultInfo(BaseModel):
    ok: bool
    code: str
    at: UTCDatetime


class SyncRunBrief(BaseModel):
    """The last run, reduced to four fields: no counts, no details, no free text."""

    id: uuid.UUID
    status: Literal["pending", "running", "completed", "failed", "partial"]
    finished_at: UTCDatetime | None = None
    error_code: str | None = None  # one of the exposable codes (app.gmail.error_codes), else null

    @field_validator("error_code")
    @classmethod
    def _only_exposable_codes(cls, value: str | None) -> str | None:
        return safe_code(value)


class PeriodicInfo(BaseModel):
    """Periodic synchronisation. It does not exist yet (J3c-3): ``enabled`` is false, ``interval_minutes`` and
    ``next_run_at`` are null. They will carry the real configuration / schedule once the scheduler exists."""

    enabled: bool = False
    interval_minutes: int | None = None
    next_run_at: UTCDatetime | None = None


class SyncInfo(BaseModel):
    """What the synchronisation has done so far. Never the cursor itself, never any count of mail content.

    * ``last_sync_at``: end of the last attempt that reached Gmail, whatever its outcome (null if none yet).
    * ``last_success_at``: end of the last ``completed`` run.
    * ``has_cursor`` / ``cursor_updated_at``: whether an incremental cursor is stored, and when it last advanced
      (only a ``completed`` run advances it). The value of the cursor is never exposed.
    * ``active_run_id``: the run executing in this process right now (memory only), else null.
    * ``last_run``: the most recent run recorded, else null.
    """

    last_sync_at: UTCDatetime | None = None
    last_success_at: UTCDatetime | None = None
    has_cursor: bool = False
    cursor_updated_at: UTCDatetime | None = None
    active_run_id: uuid.UUID | None = None
    last_run: SyncRunBrief | None = None
    periodic: PeriodicInfo = Field(default_factory=PeriodicInfo)


class GmailStatus(BaseModel):
    enabled: bool
    configured: bool
    state: Literal["disconnected", "connected", "needs_reauth"]
    google_email: str | None = None
    granted_scopes: list[str] = []
    connected_at: UTCDatetime | None = None
    token_updated_at: UTCDatetime | None = None
    last_error_code: str | None = None  # one of the exposable codes, else null (same rule as the runs)
    last_error_at: UTCDatetime | None = None
    reauth_required: bool = False  # true only in the needs_reauth state: reconnect through /gmail/oauth/start
    message: str | None = None  # a fixed, human-readable sentence (never derived from Google's answer)
    pending_flow: PendingFlowInfo
    last_oauth_result: OAuthResultInfo | None = None
    redirect_uri: str  # compare it with the "Authorized redirect URI" in Google Cloud Console
    sync: SyncInfo = Field(default_factory=SyncInfo)

    @field_validator("last_error_code")
    @classmethod
    def _only_exposable_codes(cls, value: str | None) -> str | None:
        return safe_code(value)


class PurgedCounts(BaseModel):
    gmail_accounts: int
    gmail_sync_runs: int
    emails: int
    email_drafts: int


class DisconnectResponse(BaseModel):
    """``complete`` is true only when the local purge succeeded AND the Google grant is gone."""

    complete: bool
    local_data_purged: bool
    revocation: Literal["revoked", "already_invalid", "failed", "skipped_undecryptable", "not_needed"]
    purged: PurgedCounts | None = None
    physically_reclaimed: bool = False
    warnings: list[str] = []
