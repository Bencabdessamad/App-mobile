"""Responses of the Gmail connection endpoints. Explicit fields only: no token, code, state, verifier or
client secret can be added by accident (these schemas are never built from the ORM object)."""
from typing import Literal

from pydantic import BaseModel, ConfigDict

from .common import UTCDatetime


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


class GmailStatus(BaseModel):
    enabled: bool
    configured: bool
    state: Literal["disconnected", "connected", "needs_reauth"]
    google_email: str | None = None
    granted_scopes: list[str] = []
    connected_at: UTCDatetime | None = None
    token_updated_at: UTCDatetime | None = None
    last_error_code: str | None = None
    pending_flow: PendingFlowInfo
    last_oauth_result: OAuthResultInfo | None = None
    redirect_uri: str  # compare it with the "Authorized redirect URI" in Google Cloud Console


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
