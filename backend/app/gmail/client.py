"""Read-only Gmail API client (J3a).

* Gmail calls are **GET only**, on ``gmail.googleapis.com/gmail/v1/users/me/...``. The single other request this
  module can make is the OAuth refresh (``POST oauth2.googleapis.com/token``, ``grant_type=refresh_token``): the
  protocol requires it, it asks for no scope at all, and the granted scope is checked to be exactly
  ``gmail.readonly``. Both rules are enforced by a request hook, not only by convention.
* The access token lives in memory only (never stored, never logged). The refresh token is handed over by the
  caller, held in memory for the life of the client and dropped on ``aclose``.
* Every failure is a ``GmailApiError`` carrying a fixed code: never a response body, a URL, a token or e-mail
  content. Nothing here logs more than a code.
* Retries: GET requests only, bounded, with exponential backoff + jitter, ``Retry-After`` honoured (capped).
"""
import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.core.config import Settings
from app.gmail.oauth import SCOPE_READONLY, TOKEN_URL, granted_scopes

logger = logging.getLogger(__name__)

GMAIL_HOST = "gmail.googleapis.com"
GMAIL_ROOT = f"https://{GMAIL_HOST}/gmail/v1/users/me"
TOKEN_HOST = urlsplit(TOKEN_URL).hostname
HISTORY_TYPES = ("messageAdded", "messageDeleted", "labelAdded", "labelRemoved")

ERROR_CODES = frozenset({
    "invalid_grant", "client_misconfigured", "rate_limited", "google_unavailable", "network_error", "timeout",
    "api_forbidden", "not_found", "history_expired", "too_large", "invalid_response", "google_error",
    "scope_mismatch",
})
_RATE_LIMIT_REASONS = frozenset({"ratelimitexceeded", "userratelimitexceeded"})
_TOKEN_ERRORS = {
    "invalid_grant": "invalid_grant", "invalid_client": "client_misconfigured",
    "unauthorized_client": "client_misconfigured",
}

RotationCallback = Callable[[str], Awaitable[None]]


class GmailApiError(Exception):
    """Content-free failure: ``str(exc)`` is the fixed error code."""

    def __init__(self, code: str) -> None:
        assert code in ERROR_CODES, code
        super().__init__(code)
        self.code = code


class AccountChanged(Exception):
    """The Gmail account row was reconnected, rotated by someone else, or removed while a run was using it."""


@dataclass(frozen=True)
class HistoryPage:
    records: list[dict[str, Any]]
    history_id: str | None
    next_page_token: str | None


@dataclass(frozen=True)
class MessagePage:
    ids: list[str]
    next_page_token: str | None


async def _guard_request(request: httpx.Request) -> None:
    """Hard allow-list: GET on the Gmail user API, or POST on the OAuth token endpoint. Nothing else, ever."""
    host, path = request.url.host, request.url.path
    if request.method == "GET" and host == GMAIL_HOST and path.startswith("/gmail/v1/users/me/"):
        return
    if request.method == "POST" and host == TOKEN_HOST and path == urlsplit(TOKEN_URL).path:
        return
    raise RuntimeError("request refused by the Gmail client allow-list")


class GmailApiClient:
    def __init__(
        self,
        settings: Settings,
        refresh_token: str,
        *,
        on_rotation: RotationCallback | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._s = settings
        self._refresh_token: str | None = refresh_token
        self._on_rotation = on_rotation
        self._sleep, self._jitter, self._clock = sleep, jitter, clock
        self._access: str | None = None
        self._access_expires = 0.0
        self._token_lock = asyncio.Lock()
        self._max_response = settings.gmail_sync_max_message_bytes * 2
        self._http = httpx.AsyncClient(
            transport=transport, timeout=settings.http_timeout_seconds, follow_redirects=False,
            event_hooks={"request": [_guard_request]},
        )

    async def aclose(self) -> None:
        self._refresh_token = None
        self._access = None
        await self._http.aclose()

    # ------------------------------------------------------------------------------------------ tokens
    async def _ensure_access_token(self, *, force: bool = False) -> str:
        async with self._token_lock:
            if not force and self._access and self._clock() < self._access_expires:
                return self._access
            self._access = None
            await self._refresh()
            assert self._access is not None
            return self._access

    async def _refresh(self) -> None:
        s = self._s
        assert s.gmail_oauth_client_id and s.gmail_oauth_client_secret and self._refresh_token
        form = {
            "grant_type": "refresh_token", "refresh_token": self._refresh_token,
            "client_id": s.gmail_oauth_client_id, "client_secret": s.gmail_oauth_client_secret.get_secret_value(),
        }
        attempt = 0
        while True:
            try:
                response = await self._http.post(TOKEN_URL, data=form, headers={"Accept": "application/json"})
                code, retriable, wait = self._classify_token_response(response)
            except httpx.TimeoutException:
                code, retriable, wait = "timeout", True, None
            except httpx.TransportError:
                code, retriable, wait = "network_error", True, None
            except httpx.HTTPError:
                raise GmailApiError("network_error") from None
            if code is None:
                break
            if not retriable or attempt >= s.gmail_sync_max_retries:
                raise GmailApiError(code)
            await self._backoff(attempt, wait)
            attempt += 1
        data = self._json(response)
        access, token_type = data.get("access_token"), data.get("token_type")
        if not isinstance(access, str) or not access or not isinstance(token_type, str) \
                or token_type.lower() != "bearer":
            raise GmailApiError("invalid_response")
        if granted_scopes(data.get("scope"), frozenset({SCOPE_READONLY})) != frozenset({SCOPE_READONLY}):
            raise GmailApiError("scope_mismatch")  # never accept a token that is broader than gmail.readonly
        expires_in = data.get("expires_in")
        lifetime = expires_in if isinstance(expires_in, (int, float)) and expires_in > 0 else 3600
        rotated = data.get("refresh_token")
        if rotated is not None and (not isinstance(rotated, str) or not rotated):
            raise GmailApiError("invalid_response")
        if rotated and rotated != self._refresh_token:
            if self._on_rotation is not None:
                await self._on_rotation(rotated)  # persisted (and confirmed) by the caller BEFORE any use
            self._refresh_token = rotated
        self._access = access
        self._access_expires = self._clock() + max(0.0, lifetime - 60)

    @staticmethod
    def _classify_token_response(response: httpx.Response) -> tuple[str | None, bool, float | None]:
        status = response.status_code
        if status == 200:
            return None, False, None
        if status == 429 or status >= 500:
            return ("rate_limited" if status == 429 else "google_unavailable"), True, _retry_after(response)
        try:
            error = response.json().get("error")
        except (ValueError, AttributeError):
            error = None
        return (_TOKEN_ERRORS.get(error, "google_error") if isinstance(error, str) else "google_error"), False, None

    # ----------------------------------------------------------------------------------------- requests
    async def _backoff(self, attempt: int, retry_after: float | None) -> None:
        s = self._s
        if retry_after is not None:
            delay = min(retry_after, s.gmail_sync_retry_max_seconds)
        else:
            delay = min(s.gmail_sync_retry_max_seconds, s.gmail_sync_retry_base_seconds * (2 ** attempt))
            delay *= 0.5 + self._jitter() / 2
        logger.info("gmail api: retrying in %.1fs (attempt %d)", delay, attempt + 1)
        await self._sleep(delay)

    @staticmethod
    def _json(response: httpx.Response) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError:
            raise GmailApiError("invalid_response") from None
        if not isinstance(data, dict):
            raise GmailApiError("invalid_response")
        return data

    async def _get(self, path: str, params: Any = None, *, not_found: str = "not_found") -> dict[str, Any]:
        s = self._s
        attempt = 0
        refreshed_for_401 = False
        while True:
            token = await self._ensure_access_token()
            code: str | None
            try:
                async with self._http.stream(
                    "GET", f"{GMAIL_ROOT}{path}", params=params, headers={"Authorization": f"Bearer {token}"},
                ) as response:
                    body = await self._read_limited(response)
                    status = response.status_code
                    headers = response.headers
            except httpx.TimeoutException:
                code, retriable, wait = "timeout", True, None
            except httpx.TransportError:
                code, retriable, wait = "network_error", True, None
            except httpx.HTTPError:
                raise GmailApiError("network_error") from None
            else:
                if status == 200:
                    return self._parse_json(body)
                if status == 401:
                    if refreshed_for_401:
                        raise GmailApiError("api_forbidden")
                    refreshed_for_401 = True
                    await self._ensure_access_token(force=True)  # one refresh, then one replay; no backoff
                    continue
                code, retriable, wait = self._classify_api_error(status, headers, body, not_found)
            if not retriable or attempt >= s.gmail_sync_max_retries:
                raise GmailApiError(code)
            await self._backoff(attempt, wait)
            attempt += 1

    async def _read_limited(self, response: httpx.Response) -> bytes:
        chunks: list[bytes] = []
        total = 0
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > self._max_response:
                raise GmailApiError("too_large")  # the connection is closed by leaving the stream block
            chunks.append(chunk)
        return b"".join(chunks)

    def _parse_json(self, body: bytes) -> dict[str, Any]:
        import json

        try:
            data = json.loads(body)
        except ValueError:
            raise GmailApiError("invalid_response") from None
        if not isinstance(data, dict):
            raise GmailApiError("invalid_response")
        return data

    @staticmethod
    def _classify_api_error(
        status: int, headers: httpx.Headers, body: bytes, not_found: str
    ) -> tuple[str, bool, float | None]:
        if status == 429:
            return "rate_limited", True, _retry_after_header(headers)
        if status >= 500:
            return "google_unavailable", True, _retry_after_header(headers)
        if status == 404:
            return not_found, False, None
        if status == 403:
            reason = _error_reason(body)
            if reason in _RATE_LIMIT_REASONS:
                return "rate_limited", True, _retry_after_header(headers)
            return "api_forbidden", False, None
        return "google_error", False, None

    # --------------------------------------------------------------------------------------- endpoints
    async def get_profile_history_id(self) -> str:
        history_id = (await self._get("/profile")).get("historyId")
        if not isinstance(history_id, str) or not history_id.isdigit() or len(history_id) > 32:
            raise GmailApiError("invalid_response")
        return history_id

    async def list_messages(
        self, *, label_id: str, query: str, max_results: int, page_token: str | None = None
    ) -> MessagePage:
        params: dict[str, Any] = {"labelIds": label_id, "q": query, "maxResults": max_results}
        if page_token:
            params["pageToken"] = page_token
        data = await self._get("/messages", params)
        raw = data.get("messages", [])
        if not isinstance(raw, list):
            raise GmailApiError("invalid_response")
        ids = [m["id"] for m in raw if isinstance(m, dict) and isinstance(m.get("id"), str)]
        return MessagePage(ids, _token(data))

    async def get_message(self, message_id: str) -> dict[str, Any]:
        return await self._get(f"/messages/{message_id}", {"format": "full"})

    async def list_history(self, start_history_id: str, page_token: str | None = None) -> HistoryPage:
        params: list[tuple[str, Any]] = [("startHistoryId", start_history_id), ("maxResults", self._s.gmail_sync_page_size)]
        params.extend(("historyTypes", t) for t in HISTORY_TYPES)
        if page_token:
            params.append(("pageToken", page_token))
        data = await self._get("/history", params, not_found="history_expired")
        records = data.get("history", [])
        if not isinstance(records, list):
            raise GmailApiError("invalid_response")
        history_id = data.get("historyId")
        return HistoryPage(
            [r for r in records if isinstance(r, dict)],
            history_id if isinstance(history_id, str) and history_id.isdigit() else None,
            _token(data),
        )


def _token(data: dict[str, Any]) -> str | None:
    token = data.get("nextPageToken")
    return token if isinstance(token, str) and token else None


def _retry_after_header(headers: httpx.Headers) -> float | None:
    value = headers.get("retry-after")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def _retry_after(response: httpx.Response) -> float | None:
    return _retry_after_header(response.headers)


def _error_reason(body: bytes) -> str:
    import json

    try:
        error = json.loads(body).get("error")
    except (ValueError, AttributeError):
        return ""
    if isinstance(error, dict):
        errors = error.get("errors")
        if isinstance(errors, list) and errors and isinstance(errors[0], dict):
            reason = errors[0].get("reason")
            if isinstance(reason, str):
                return reason.lower()
    return ""
