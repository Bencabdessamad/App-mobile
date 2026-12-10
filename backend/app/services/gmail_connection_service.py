"""Gmail connection lifecycle (J2): start OAuth, finish it in the callback, report status, disconnect.

Nothing here reads, lists, drafts or sends mail. Secrets handled in memory only: authorization code, access
token (used once for ``users/me/profile`` and dropped), refresh token (encrypted before it touches the database).
"""
import logging
import uuid
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Protocol

from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select
from sqlalchemy.orm import Session, undefer

from app.core.config import Settings
from app.gmail.crypto import CryptoError, TokenCipher
from app.gmail.oauth import (
    SCOPE_READONLY,
    GoogleOAuthClient,
    OAuthError,
    OAuthFlowStore,
    PendingFlow,
    RevocationOutcome,
    TokenGrant,
    build_authorization_url,
    require_exact_scopes,
)
from app.models import GmailAccount, GmailAccountStatus, GmailSyncRun
from app.models.base import utcnow
from app.services.gmail_data_service import PurgeReport, purge_gmail_data, reclaim_space

logger = logging.getLogger(__name__)

MANUAL_REVOCATION_HINT = "Remove the access manually at https://myaccount.google.com/permissions"


REAUTH_MESSAGE = (
    "Google no longer accepts the stored authorisation (expired or revoked). Synchronisation is paused and no request "
    "is sent to Google. Your emails, applications and history are kept. Reconnect the same account with "
    "POST /gmail/oauth/start to resume."
)


class SyncGuard(Protocol):
    """What the disconnection needs from the sync service (J3a): stop new runs, stop the active one for real.

    ``exclusive()`` raises ``SyncStillRunningError`` (before yielding) when the run does not terminate in time.
    """

    def exclusive(self, timeout: float | None = None) -> AbstractAsyncContextManager[None]: ...


class GmailDisabledError(Exception):
    """GMAIL_ENABLED is false."""


class AlreadyConnectedError(Exception):
    """A Gmail account is already connected: disconnect it first (no implicit account replacement)."""


@dataclass(frozen=True)
class CallbackOutcome:
    ok: bool
    code: str  # "connected" or one of ``oauth.ERROR_CODES``


@dataclass
class DisconnectOutcome:
    complete: bool
    local_data_purged: bool
    revocation: str
    purged: PurgeReport | None = None
    physically_reclaimed: bool = False
    warnings: list[str] = field(default_factory=list)


def _account(db: Session, *, with_token: bool = False) -> GmailAccount | None:
    stmt = select(GmailAccount)
    if with_token:
        stmt = stmt.options(undefer(GmailAccount.refresh_token_encrypted))
    return db.scalars(stmt).first()


class GmailConnectionService:
    def __init__(
        self, settings: Settings, store: OAuthFlowStore, google: GoogleOAuthClient,
        sync_guard: SyncGuard | None = None,
    ) -> None:
        self._s = settings
        self._store = store
        self._google = google
        self._sync_guard = sync_guard

    # ---------------------------------------------------------------------------------------------- start
    def start(self, db: Session) -> PendingFlow:
        if not self._s.gmail_enabled:
            raise GmailDisabledError
        account = _account(db)
        if account is not None and account.status == GmailAccountStatus.CONNECTED.value:
            raise AlreadyConnectedError
        flow = self._store.start(
            ttl_seconds=self._s.gmail_oauth_flow_ttl_seconds, redirect_uri=self._s.gmail_oauth_redirect_uri,
        )
        logger.info("gmail oauth: flow started")
        return flow

    def authorization_url(self, flow: PendingFlow) -> str:
        return build_authorization_url(self._s, flow)

    # ------------------------------------------------------------------------------------------- callback
    async def complete_callback(
        self, db: Session, *, state: str | None, code: str | None, error: str | None
    ) -> CallbackOutcome:
        if not self._s.gmail_enabled:
            return CallbackOutcome(False, "invalid_state")
        flow = self._store.consume(state)  # atomic, single use, BEFORE any network call
        if flow is None:
            # Not recorded as the "last result": an unauthenticated visitor must not overwrite it.
            logger.warning("gmail oauth: callback refused (unknown, expired or reused state)")
            return CallbackOutcome(False, "invalid_state")
        try:
            await self._finish(db, flow, code=code, error=error)
        except OAuthError as exc:
            self._store.record_result(False, exc.code)
            logger.warning("gmail oauth: connection failed (%s)", exc.code)
            return CallbackOutcome(False, exc.code)
        except Exception as exc:  # noqa: BLE001 - never leak anything: only the exception class is logged
            db.rollback()
            self._store.record_result(False, "internal_error")
            logger.error("gmail oauth: unexpected failure (%s)", type(exc).__name__)
            return CallbackOutcome(False, "internal_error")
        self._store.record_result(True, "connected")
        logger.info("gmail oauth: connected")
        return CallbackOutcome(True, "connected")

    async def _finish(self, db: Session, flow: PendingFlow, *, code: str | None, error: str | None) -> None:
        if error is not None:
            raise OAuthError("access_denied" if error == "access_denied" else "google_error")
        if not code:
            raise OAuthError("invalid_request")
        grant = await self._google.exchange_code(code, flow.code_verifier, flow.redirect_uri)
        try:
            await self._validate_and_store(db, grant)
        except Exception:  # re-raised after the best-effort revocation
            db.rollback()
            # Nothing is kept: take the grant back at Google too (best effort, never raises).
            await self._google.revoke(grant.refresh_token or grant.access_token)
            raise

    async def _validate_and_store(self, db: Session, grant: TokenGrant) -> None:
        require_exact_scopes(grant, frozenset({SCOPE_READONLY}))
        if not grant.refresh_token:
            raise OAuthError("missing_refresh_token")
        email = await self._google.fetch_profile_email(grant.access_token)  # the access token dies here
        expected = (self._s.gmail_expected_email or "").strip().lower()
        if expected and email != expected:
            raise OAuthError("account_mismatch")
        existing = _account(db)
        if existing is not None:
            if existing.status == GmailAccountStatus.CONNECTED.value:
                raise OAuthError("already_connected")
            if existing.google_email.lower() != email:
                raise OAuthError("account_mismatch")  # a different account needs an explicit disconnect first
        try:
            assert self._s.gmail_token_encryption_key is not None
            cipher = TokenCipher.from_encoded_key(self._s.gmail_token_encryption_key.get_secret_value())
            envelope = cipher.encrypt(grant.refresh_token)
            now = utcnow()
            scopes = sorted(grant.scopes)
            if existing is None:
                db.add(GmailAccount(
                    google_email=email, status=GmailAccountStatus.CONNECTED.value,
                    refresh_token_encrypted=envelope, granted_scopes=scopes,
                    connected_at=now, token_updated_at=now,
                ))
            else:  # re-authorisation of the same account
                existing.status = GmailAccountStatus.CONNECTED.value
                existing.refresh_token_encrypted = envelope
                existing.granted_scopes = scopes
                existing.token_updated_at = now
                existing.last_error_code = None
                existing.last_error_at = None
            db.commit()
        except Exception as exc:  # noqa: BLE001 - any storage failure becomes the fixed code storage_error
            logger.error("gmail oauth: storing the connection failed (%s)", type(exc).__name__)
            raise OAuthError("storage_error") from None

    # --------------------------------------------------------------------------------------------- status
    def status(self, db: Session, active_run_id: uuid.UUID | None = None) -> dict[str, object]:
        """The connection state plus a read-only ``sync`` block.

        Every field is listed explicitly (nothing is serialised from the row). Reads only: no Google call, no lock of
        the synchronisation, never the token, never the cursor value. ``active_run_id`` is the run executing in this
        process (the route reads it from the sync service's memory registry).
        """
        account = _account(db)
        needs_reauth = account is not None and account.status == GmailAccountStatus.NEEDS_REAUTH.value
        active, expires_at = self._store.pending()
        last = self._store.last_result
        s = self._s
        return {
            "enabled": s.gmail_enabled,
            "configured": bool(
                s.gmail_enabled and s.gmail_oauth_client_id and s.gmail_oauth_client_secret
                and s.gmail_token_encryption_key
            ),
            "state": "disconnected" if account is None else account.status,
            "google_email": None if account is None else account.google_email,
            "granted_scopes": [] if account is None else list(account.granted_scopes),
            "connected_at": None if account is None else account.connected_at,
            "token_updated_at": None if account is None else account.token_updated_at,
            "last_error_code": None if account is None else account.last_error_code,
            "last_error_at": None if account is None else account.last_error_at,
            "reauth_required": needs_reauth,
            "message": REAUTH_MESSAGE if needs_reauth else None,
            "pending_flow": {"active": active, "expires_at": expires_at},
            "last_oauth_result": None if last is None else {"ok": last.ok, "code": last.code, "at": last.at},
            "redirect_uri": s.gmail_oauth_redirect_uri,
            "sync": self._sync_block(db, account, active_run_id),
        }

    def _sync_block(self, db: Session, account: GmailAccount | None, active_run_id: uuid.UUID | None) -> dict[str, object]:
        has_cursor = account is not None and bool(account.history_id)
        last = None
        if account is not None:  # without a connection there is no synchronisation history to speak of
            last = db.execute(
                select(GmailSyncRun.id, GmailSyncRun.status, GmailSyncRun.finished_at, GmailSyncRun.error_code)
                .order_by(GmailSyncRun.created_at.desc(), GmailSyncRun.id).limit(1)
            ).first()
        return {
            "last_sync_at": None if account is None else account.last_sync_at,
            "last_success_at": None if account is None else account.last_success_at,
            "has_cursor": has_cursor,
            "cursor_updated_at": account.history_id_updated_at if account is not None and has_cursor else None,
            "active_run_id": active_run_id if account is not None else None,
            "last_run": None if last is None else {
                "id": last.id, "status": last.status, "finished_at": last.finished_at, "error_code": last.error_code,
            },
            # The loop's timer lives in memory only: the next run time is not reported (always null).
            "periodic": {
                "enabled": self._s.gmail_sync_periodic_enabled,
                "interval_minutes": self._s.gmail_sync_interval_minutes if self._s.gmail_sync_periodic_enabled else None,
                "next_run_at": None,
            },
        }

    # ----------------------------------------------------------------------------------------- disconnect
    async def disconnect(self, db: Session) -> DisconnectOutcome:
        """Stop any synchronisation FOR REAL, then revoke and purge (see ``_disconnect``).

        The whole disconnection runs inside ``sync_guard.exclusive()``: no new run can start, the active run is cancelled
        and has really terminated (its writes included) before the first revocation or purge. If it does not terminate
        in time, ``SyncStillRunningError`` propagates and NOTHING is revoked or purged.
        """
        if self._sync_guard is None:
            return await self._disconnect(db)
        async with self._sync_guard.exclusive():
            return await self._disconnect(db)

    async def _disconnect(self, db: Session) -> DisconnectOutcome:
        """Revoke at Google, then ALWAYS try the local purge, whatever the revocation returned.

        The revocation goes first on purpose: once the local row is gone the token is gone too, and a grant
        left active at Google could then only be removed by hand.
        """
        self._store.clear()
        revocation: str = "not_needed"
        account = _account(db, with_token=True)
        if account is not None:
            token: str | None = None
            try:
                assert self._s.gmail_token_encryption_key is not None
                cipher = TokenCipher.from_encoded_key(self._s.gmail_token_encryption_key.get_secret_value())
                token = cipher.decrypt(account.refresh_token_encrypted)
            except (CryptoError, AssertionError, ValueError):
                revocation = "skipped_undecryptable"
            if token is not None:
                outcome: RevocationOutcome = await self._google.revoke(token)
                revocation = outcome
                del token

        out = DisconnectOutcome(complete=False, local_data_purged=False, revocation=revocation)
        try:
            out.purged = purge_gmail_data(db)
            out.local_data_purged = True
        except Exception as exc:  # noqa: BLE001 - reported as an incomplete disconnection, never raised
            logger.error("gmail disconnect: local purge FAILED (%s)", type(exc).__name__)
            out.warnings.append("The local Gmail data could NOT be deleted: the disconnection is not complete. "
                                "Retry the disconnection.")
        if out.local_data_purged:
            report = await run_in_threadpool(reclaim_space, db.get_bind())  # type: ignore[arg-type]
            out.physically_reclaimed = report.vacuumed
            if not report.vacuumed:
                out.warnings.append("The rows were deleted but the database file could not be compacted "
                                    "(VACUUM failed): deleted text may remain in free pages until it succeeds.")
        if revocation in ("failed", "skipped_undecryptable"):
            out.warnings.append(f"Google could not be told to revoke the access. {MANUAL_REVOCATION_HINT}")
        out.complete = (
            out.local_data_purged and out.physically_reclaimed
            and revocation in ("revoked", "already_invalid", "not_needed")
        )
        logger.info("gmail disconnect: purged=%s revocation=%s complete=%s",
                    out.local_data_purged, revocation, out.complete)
        return out
