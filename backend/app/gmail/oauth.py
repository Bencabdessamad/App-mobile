"""Google OAuth 2.0 (authorization code + PKCE S256) for the single personal Gmail connection.

Scope of J2: build the authorization URL, keep ONE pending flow (single-use state + PKCE verifier) in memory,
exchange the code, read the account address, revoke a token. Nothing here reads, lists, drafts or sends mail.

Security rules enforced here:

* the only Google endpoints ever contacted are the three constants below (hard-coded, not configurable), and
  the only Gmail API call is ``users/me/profile`` (the address, nothing else is kept);
* no response body, token, code, state or verifier is ever put in an exception message or a log line: failures
  are reduced to the fixed codes of ``OAuthError``;
* the scope check is an exact set comparison: an extra scope is never accepted.
"""

import base64
import hashlib
import hmac
import logging
import secrets
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal
from urllib.parse import urlencode

import httpx

from app.core.config import Settings
from app.models.base import utcnow

logger = logging.getLogger(__name__)

SCOPE_READONLY = "https://www.googleapis.com/auth/gmail.readonly"
AUTHORIZATION_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
PROFILE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"

MAX_CODE_LENGTH = 2048
MAX_STATE_LENGTH = 256

# Every failure the OAuth layer can report. These fixed strings are the ONLY error text shown to the user.
ERROR_CODES = frozenset({
    "invalid_state", "invalid_request", "access_denied", "google_error", "invalid_grant", "client_misconfigured",
    "redirect_uri_mismatch", "google_unavailable", "invalid_response", "missing_refresh_token", "scope_mismatch",
    "account_mismatch", "already_connected", "gmail_api_forbidden", "storage_error", "internal_error",
})
RevocationOutcome = Literal["revoked", "already_invalid", "failed"]


class OAuthError(Exception):
    """A content-free failure: ``str(exc)`` is the fixed error code, never Google's response."""

    def __init__(self, code: str) -> None:
        assert code in ERROR_CODES, code
        super().__init__(code)
        self.code = code


# ----------------------------------------------------------------------------------------------- PKCE / state
def new_state() -> str:
    return secrets.token_urlsafe(32)  # 256 bits


def new_code_verifier() -> str:
    return secrets.token_urlsafe(48)  # 64 characters: within the 43-128 range of RFC 7636


def code_challenge(verifier: str) -> str:
    """PKCE S256: BASE64URL(SHA256(verifier)) without padding."""
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class PendingFlow:
    state: str = field(repr=False)
    code_verifier: str = field(repr=False)
    scope_level: str
    redirect_uri: str
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class OAuthResult:
    ok: bool
    code: str  # "connected" or an error code
    at: datetime


class OAuthFlowStore:
    """Holds at most ONE pending flow, in memory (single worker only: see ``single_worker``).

    * ``start`` replaces any pending flow (the old state stops working);
    * ``consume`` is atomic: a matching, unexpired state is returned once and forgotten; a wrong state does
      not touch the pending flow, so garbage requests cannot cancel a legitimate connection.
    """

    def __init__(self, clock: Callable[[], datetime] = utcnow) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._flow: PendingFlow | None = None
        self._last_result: OAuthResult | None = None

    def start(self, *, ttl_seconds: int, redirect_uri: str, scope_level: str = "readonly") -> PendingFlow:
        now = self._clock()
        flow = PendingFlow(
            state=new_state(), code_verifier=new_code_verifier(), scope_level=scope_level,
            redirect_uri=redirect_uri, created_at=now, expires_at=now + timedelta(seconds=ttl_seconds),
        )
        with self._lock:
            self._flow = flow
        return flow

    def consume(self, state: str | None) -> PendingFlow | None:
        if not state or len(state) > MAX_STATE_LENGTH:
            return None
        with self._lock:
            flow = self._flow
            if flow is None:
                return None
            if not hmac.compare_digest(flow.state.encode("utf-8"), state.encode("utf-8")):
                return None
            self._flow = None  # single use: gone before any network call is made
            if self._clock() >= flow.expires_at:
                return None
            return flow

    def clear(self) -> None:
        with self._lock:
            self._flow = None

    def pending(self) -> tuple[bool, datetime | None]:
        with self._lock:
            flow = self._flow
            if flow is None or self._clock() >= flow.expires_at:
                return False, None
            return True, flow.expires_at

    def record_result(self, ok: bool, code: str) -> None:
        with self._lock:
            self._last_result = OAuthResult(ok=ok, code=code, at=self._clock())

    @property
    def last_result(self) -> OAuthResult | None:
        with self._lock:
            return self._last_result

    def secret_values(self) -> list[str]:
        """The live state and verifier, so that the log filter can mask them wherever they appear."""
        with self._lock:
            return [] if self._flow is None else [self._flow.state, self._flow.code_verifier]


def build_authorization_url(settings: Settings, flow: PendingFlow) -> str:
    assert settings.gmail_oauth_client_id is not None
    params = {
        "response_type": "code",
        "client_id": settings.gmail_oauth_client_id,
        "redirect_uri": flow.redirect_uri,
        "scope": SCOPE_READONLY,  # J2 never asks for anything else
        "state": flow.state,
        "code_challenge": code_challenge(flow.code_verifier),
        "code_challenge_method": "S256",
        "access_type": "offline",  # we need a refresh token
        "prompt": "consent",  # ...returned at every connection
    }
    if settings.gmail_expected_email:
        params["login_hint"] = settings.gmail_expected_email
    return f"{AUTHORIZATION_URL}?{urlencode(params)}"


# ------------------------------------------------------------------------------------------------ Google client
@dataclass(frozen=True)
class TokenGrant:
    """What the token endpoint returned. Lives in memory only, for the duration of one callback."""

    access_token: str = field(repr=False)
    refresh_token: str | None = field(repr=False)
    scopes: frozenset[str]


def granted_scopes(scope_field: object, requested: frozenset[str]) -> frozenset[str]:
    """Scopes actually granted, from the token response.

    RFC 6749 section 5.1: ``scope`` is REQUIRED if it differs from the scope requested and OPTIONAL when
    identical. So an absent field means "exactly what was requested" - nothing more can have been granted.
    A present field is taken at face value (a blank or non-string value yields an empty set and is rejected).
    """
    if scope_field is None:
        return requested
    if not isinstance(scope_field, str):
        return frozenset()
    return frozenset(scope_field.split())


def require_exact_scopes(grant: TokenGrant, allowed: frozenset[str] = frozenset({SCOPE_READONLY})) -> None:
    if grant.scopes != allowed:  # exact equality: neither an extra nor a missing scope
        raise OAuthError("scope_mismatch")


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        raise OAuthError("invalid_response") from None
    if not isinstance(data, dict):
        raise OAuthError("invalid_response")
    return data


_TOKEN_ERRORS = {
    "invalid_grant": "invalid_grant",
    "invalid_client": "client_misconfigured",
    "unauthorized_client": "client_misconfigured",
    "redirect_uri_mismatch": "redirect_uri_mismatch",
}


class GoogleOAuthClient:
    """The three Google calls of J2. One short-lived ``httpx`` client per call, no redirects, no retries
    (an authorization code is single-use: replaying it would only burn it)."""

    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._transport = transport

    def _http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=self._transport, timeout=self._settings.http_timeout_seconds, follow_redirects=False,
        )

    async def exchange_code(self, code: str, code_verifier: str, redirect_uri: str) -> TokenGrant:
        s = self._settings
        assert s.gmail_oauth_client_id and s.gmail_oauth_client_secret
        form = {
            "grant_type": "authorization_code", "code": code, "code_verifier": code_verifier,
            "redirect_uri": redirect_uri, "client_id": s.gmail_oauth_client_id,
            "client_secret": s.gmail_oauth_client_secret.get_secret_value(),
        }
        try:
            async with self._http() as http:
                response = await http.post(TOKEN_URL, data=form, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            logger.warning("gmail oauth: token request failed (%s)", type(exc).__name__)
            raise OAuthError("google_unavailable") from None
        if response.status_code != 200:
            raise OAuthError(self._token_error_code(response))
        data = _json_object(response)
        access, refresh = data.get("access_token"), data.get("refresh_token")
        token_type = data.get("token_type")
        if not isinstance(access, str) or not access or not isinstance(token_type, str) \
                or token_type.lower() != "bearer":
            raise OAuthError("invalid_response")
        if refresh is not None and (not isinstance(refresh, str) or not refresh):
            raise OAuthError("invalid_response")
        scopes = granted_scopes(data.get("scope"), frozenset({SCOPE_READONLY}))
        return TokenGrant(access_token=access, refresh_token=refresh, scopes=scopes)

    @staticmethod
    def _token_error_code(response: httpx.Response) -> str:
        if response.status_code >= 500 or response.status_code == 429:
            return "google_unavailable"
        try:
            error = response.json().get("error")
        except (ValueError, AttributeError):
            return "google_error"
        return _TOKEN_ERRORS.get(error, "google_error") if isinstance(error, str) else "google_error"

    async def fetch_profile_email(self, access_token: str) -> str:
        """The connected address, via ``users/me/profile``. Message/thread counts and history id are ignored."""
        try:
            async with self._http() as http:
                response = await http.get(PROFILE_URL, headers={"Authorization": f"Bearer {access_token}"})
        except httpx.HTTPError as exc:
            logger.warning("gmail oauth: profile request failed (%s)", type(exc).__name__)
            raise OAuthError("google_unavailable") from None
        if response.status_code >= 500 or response.status_code == 429:
            raise OAuthError("google_unavailable")
        if response.status_code in (401, 403):
            raise OAuthError("gmail_api_forbidden")  # typically: Gmail API not enabled in the Google project
        if response.status_code != 200:
            raise OAuthError("google_error")
        email = _json_object(response).get("emailAddress")
        if not isinstance(email, str) or "@" not in email or len(email) > 320 or any(c.isspace() for c in email):
            raise OAuthError("invalid_response")
        return email.lower()

    async def revoke(self, token: str) -> RevocationOutcome:
        """Revoke a refresh (or access) token. The token travels in the POST body, never in the URL."""
        try:
            async with self._http() as http:
                response = await http.post(REVOKE_URL, data={"token": token})
        except httpx.HTTPError as exc:
            logger.warning("gmail oauth: revocation request failed (%s)", type(exc).__name__)
            return "failed"
        if response.status_code == 200:
            return "revoked"
        if response.status_code == 400:
            try:
                error = response.json().get("error")
            except (ValueError, AttributeError):
                error = None
            if error == "invalid_token":  # already expired/revoked: the grant no longer exists
                return "already_invalid"
        return "failed"
