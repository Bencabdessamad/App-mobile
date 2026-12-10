"""Gmail synchronisation service (J3a): read-only, INBOX only, bounded window, incremental via history.

Guarantees (each one has a test):

* **Account version = the encrypted refresh-token envelope.** A run captures ``(account id, refresh_token_encrypted)``.
  Every batch is ONE SQLite transaction whose first statement is a conditional no-op UPDATE on the account row
  (``WHERE id=? AND refresh_token_encrypted=<captured> AND status='connected'``): it takes the write lock and proves,
  atomically with the batch's own writes, that the account still exists, is the same grant and is connected. A
  reconnection (new envelope) or a disconnection therefore stops a stale run before it can write anything. A refresh
  token rotation is itself a conditional UPDATE on that version, and the run's binding only adopts the new version
  after that commit succeeded.
* **``completed`` and the new cursor are written in one guarded transaction.** Any other outcome leaves the cursor
  untouched. Deterministically malformed messages are skipped and counted (retrying cannot fix them, so they must not
  freeze the cursor); transient failures (network, 5xx, quota after retries) make the run ``partial``.
* **No SQLite write ever runs in a thread.** Database work is plain synchronous code executed in the event-loop
  thread, with no ``await`` inside a transaction: cancellation can only land between transactions and, once a run's
  task is done, nothing of it can still write. Only the pure parser uses ``asyncio.to_thread``.
* **Admission is separate from the disconnect coordination.** No lock is held while a run executes. ``_active`` (the
  registry) is the single-run invariant; ``_closing`` refuses new admissions and batch writes while a disconnection
  is in progress; ``exclusive()`` cancels the active run and waits for its REAL termination before yielding.
* **No Gmail tombstone except ``messagesDeleted``**; spam / trash / archive only change labels; a message missing from a
  list is never treated as deleted; a 404 on a fetch deletes nothing.
* Logs carry codes and counters only: never an id, an address, a subject, a body or a token.
"""
import asyncio
import contextlib
import logging
import re
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, TypeVar

import httpx
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker, undefer

from app.core.config import Settings
from app.gmail.client import AccountChanged, GmailApiClient, GmailApiError
from app.gmail.crypto import CryptoError, TokenCipher
from app.gmail.oauth import SCOPE_READONLY
from app.gmail.parser import MessageSkip, ParsedMessage, parse_message
from app.models import Email, GmailAccount, GmailSyncRun
from app.models.base import utcnow
from app.models.enums import (
    EmailStatus,
    GmailAccountStatus,
    GmailSyncMode,
    GmailSyncRunStatus,
    GmailSyncTrigger,
)
from app.services.email_classification_service import classify_in_place
from app.services.gmail_data_service import tombstone_email

logger = logging.getLogger("app.gmail.sync")

T = TypeVar("T")
_ID = re.compile(r"^[A-Za-z0-9_-]{1,255}$")
LABEL_INBOX = "INBOX"
FATAL_CODES = frozenset({"invalid_grant", "client_misconfigured", "api_forbidden", "scope_mismatch"})
RUN_ERROR_TEXT = {
    "invalid_grant": "Google refused the stored authorisation: reconnect the Gmail account.",
    "account_changed": "The Gmail connection changed while the run was executing.",
    "cancelled": "The run was cancelled (disconnection or shutdown).",
    "interrupted": "The backend stopped while the run was executing.",
    "timeout": "The run exceeded its time limit.",
    "partial": "Some messages could not be fetched; the cursor was not advanced.",
}


# ---------------------------------------------------------------------------------------------- exceptions
class SyncRefused(Exception):
    """A run cannot start. ``code``: gmail_disabled | not_connected | needs_reauth | scope_mismatch |
    sync_in_progress | disconnect_in_progress."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class SyncClosed(Exception):
    """A disconnection (or shutdown) is in progress: no batch may be written."""


class ServiceClosedError(Exception):
    """The service has been shut down (or is shutting down): no exclusive operation (disconnection, maintenance) may
    start any more. Raised BEFORE the body of ``exclusive()`` runs, so nothing is revoked, purged or modified."""


class SyncStillRunningError(Exception):
    """The active run did not terminate within the allowed time: the caller must NOT purge anything."""


# ------------------------------------------------------------------------------------------------ run state
@dataclass
class AccountBinding:
    """The account version a run is allowed to write against. ``version`` is the exact encrypted envelope."""

    account_id: uuid.UUID
    version: str


@dataclass
class RunStats:
    listed: int = 0
    fetched: int = 0
    created: int = 0
    updated: int = 0
    skipped_policy: int = 0
    deleted: int = 0
    errors: int = 0

    def plus(self, other: "RunStats") -> "RunStats":
        return RunStats(*(getattr(self, f) + getattr(other, f) for f in self.__dataclass_fields__))


@dataclass
class _Ctx:
    run_id: uuid.UUID
    binding: AccountBinding
    mode: str
    cursor: str | None
    limit: int
    client: GmailApiClient | None = None
    stats: RunStats = field(default_factory=RunStats)
    details: dict[str, Any] = field(default_factory=dict)
    first_error: str | None = None
    new_cursor: str | None = None
    started: bool = False  # False if the task was cancelled before its coroutine ever ran


@dataclass
class ActiveRun:
    run_id: uuid.UUID
    task: "asyncio.Task[None] | None"
    done: asyncio.Event


@dataclass
class _Events:
    added: list[str] = field(default_factory=list)  # ordered, unique
    inbox_added: set[str] = field(default_factory=set)
    label_events: dict[str, list[tuple[str, frozenset[str]]]] = field(default_factory=dict)
    deleted: list[str] = field(default_factory=list)
    mentioned: set[str] = field(default_factory=set)


class GmailSyncService:
    def __init__(
        self,
        settings: Settings,
        session_factory: "sessionmaker[Session]",
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Any] = asyncio.sleep,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._s = settings
        self._factory = session_factory
        self._transport = transport
        self._sleep = sleep
        self._clock = clock
        self._admission = asyncio.Lock()  # held for a few synchronous statements only, never during a run
        self._maintenance = asyncio.Lock()  # serialises disconnections / shutdown among themselves
        self._active: ActiveRun | None = None  # the single-run invariant
        self._closing = False
        self._closed = False

    # ==================================================================================== admission
    async def start_run(self, mode: str = "auto", max_messages: int | None = None,
                        trigger: str = GmailSyncTrigger.MANUAL.value) -> uuid.UUID:
        """Create the ``pending`` run and start its task. Returns at once: the run is NOT finished.

        ``trigger`` is ``manual`` (default, the API) or ``scheduled``; anything else is a programming error
        (``ValueError``), raised before any lock is taken or row written.
        """
        if trigger not in {t.value for t in GmailSyncTrigger}:
            raise ValueError(f"invalid sync trigger: {trigger!r}")
        trigger = GmailSyncTrigger(trigger).value
        async with self._admission:
            if not self._s.gmail_enabled:
                raise SyncRefused("gmail_disabled")
            if self._closing or self._closed:
                raise SyncRefused("disconnect_in_progress")
            if self._active is not None:
                raise SyncRefused("sync_in_progress")
            # From here to the registration of the task there is no `await`: the admission is atomic.
            ctx = self._admit(mode, max_messages, trigger)
            done = asyncio.Event()
            task = asyncio.create_task(self._run(ctx), name=f"gmail-sync-{ctx.run_id}")
            task.add_done_callback(lambda t: self._task_finished(ctx, done, t))
            self._active = ActiveRun(ctx.run_id, task, done)
            return ctx.run_id

    def _admit(self, mode: str, max_messages: int | None, trigger: str) -> _Ctx:
        with self._factory() as db:
            account = db.scalars(select(GmailAccount).options(undefer(GmailAccount.refresh_token_encrypted))).first()
            if account is None:
                raise SyncRefused("not_connected")
            if account.status != GmailAccountStatus.CONNECTED.value:
                raise SyncRefused("needs_reauth")
            if sorted(account.granted_scopes) != [SCOPE_READONLY]:
                raise SyncRefused("scope_mismatch")
            self._sweep(db)  # no task is active here, so any pending/running row is an orphan of a dead process
            cursor = account.history_id
            resolved = GmailSyncMode.INCREMENTAL.value if (mode in ("auto", "incremental") and cursor) \
                else GmailSyncMode.FULL.value
            limit = self._s.gmail_sync_initial_max_messages
            if max_messages is not None:
                limit = max(1, min(limit, max_messages))
            run = GmailSyncRun(
                mode=resolved, trigger=trigger, status=GmailSyncRunStatus.PENDING.value,
                history_id_start=cursor if resolved == GmailSyncMode.INCREMENTAL.value else None,
                details={"requested_mode": mode},
            )
            db.add(run)
            db.commit()
            ctx = _Ctx(run.id, AccountBinding(account.id, account.refresh_token_encrypted), resolved, cursor, limit)
            ctx.details["requested_mode"] = mode  # the run's flushes rewrite `details` from the context: keep it there
            return ctx

    def _sweep(self, db: Session) -> int:
        stale = db.scalars(select(GmailSyncRun).where(GmailSyncRun.status.in_(
            [GmailSyncRunStatus.PENDING.value, GmailSyncRunStatus.RUNNING.value]))).all()
        now = self._clock()
        for run in stale:
            run.status = GmailSyncRunStatus.FAILED.value
            run.error_code = "interrupted"
            run.error_detail = RUN_ERROR_TEXT["interrupted"]
            run.finished_at = now
        if stale:
            db.commit()
            logger.warning("gmail sync: %d interrupted run(s) marked failed", len(stale))
        return len(stale)

    def sweep_orphans(self) -> int:
        """Startup helper: mark runs left ``pending``/``running`` by a dead process as failed (``interrupted``)."""
        if self._active is not None:
            return 0
        with self._factory() as db:
            return self._sweep(db)

    # ============================================================================ disconnect coordination
    @asynccontextmanager
    async def exclusive(self, timeout: float | None = None) -> AsyncIterator[None]:
        """Stop new runs, cancel the active one and wait for its REAL termination; then yield.

        * Refused once the service is closed (``ServiceClosedError``, raised BEFORE the body, before any revocation or
          purge): ``shutdown()`` closes the door for good, then waits for every exclusive operation that is already
          inside (it takes ``_maintenance`` too). An operation still QUEUED for ``_maintenance`` when the shutdown starts
          has done nothing yet and is refused as soon as it gets the lock; a refusal never touches any lock or flag
          owned by another operation (``_closing`` is only ever set by the current ``_maintenance`` holder).
        * If the active run does not end within ``timeout``, ``SyncStillRunningError`` is raised BEFORE the body: the
          caller must not purge anything.

        Lock order is always ``_maintenance`` -> ``_admission`` (``start_run`` only ever takes ``_admission``, and
        nothing is awaited while ``_admission`` is held), so these locks cannot deadlock with each other; ``_closing`` is
        a plain flag, not a lock.
        """
        if self._closed:  # fast refusal: do not even queue behind a running operation
            raise ServiceClosedError
        wait = self._s.gmail_sync_cancel_wait_seconds if timeout is None else timeout
        async with self._maintenance:
            async with self._admission:
                if self._closed:  # closed while this operation was queued: nothing has been done yet
                    raise ServiceClosedError
                self._closing = True  # from here this operation is "inside": a shutdown will wait for its end
                active = self._active
            try:
                if active is not None:
                    if active.task is not None:
                        active.task.cancel()
                    try:
                        await asyncio.wait_for(active.done.wait(), wait)
                    except TimeoutError:
                        raise SyncStillRunningError from None
                yield
            finally:
                self._closing = False

    async def shutdown(self, grace: float | None = None) -> bool:
        """Permanent, cancellation-safe closing of the service (application shutdown). Never raises on a timeout.

        Returns True ONLY when, within ``grace`` seconds (one budget for everything):
        * no run is active any more (the cancelled task is really over, so none of its SQLite writes can happen);
        * no ``exclusive()`` operation is still executing (a disconnection that ended the run may still be revoking or
          purging while holding ``_maintenance``: the shutdown waits for it by taking that very lock);
        * every database connection has been given back (no session left open).
        Returns False (and logs) otherwise: the caller must then NOT release the single-worker lock nor dispose the
        engine, and must not call the shutdown clean.

        If the shutdown itself is cancelled, ``CancelledError`` propagates: the locks are released by their context
        managers, nothing is marked finished, and the service stays closed (``_closed`` never reopens).
        """
        wait = self._s.gmail_sync_cancel_wait_seconds if grace is None else grace
        self._closed = True  # no new run from now on, whatever happens next
        try:
            async with asyncio.timeout(wait):
                async with self._maintenance:  # waits for a disconnection / maintenance still in progress
                    async with self._admission:
                        active = self._active
                    if active is not None:
                        if active.task is not None:
                            active.task.cancel()
                        await active.done.wait()  # the task is over: no further write of this run
                while self.connections_in_use() > 0:  # e.g. the request session of a disconnection finishing up
                    await asyncio.sleep(0.005)
        except TimeoutError:
            logger.error(
                "gmail sync: shutdown incomplete (active run: %s, database connections in use: %d)",
                self._active is not None, self.connections_in_use(),
            )
            return False
        return True

    def connections_in_use(self) -> int:
        """Database connections currently checked out of the pool (0 when the pool cannot tell)."""
        bind = getattr(self._factory, "kw", {}).get("bind")
        checkedout = getattr(getattr(bind, "pool", None), "checkedout", None)
        return int(checkedout()) if callable(checkedout) else 0

    async def wait_idle(self) -> None:
        active = self._active
        if active is not None:
            await active.done.wait()

    @property
    def active_run_id(self) -> uuid.UUID | None:
        return None if self._active is None else self._active.run_id

    # ================================================================================== the run's task
    def _task_finished(self, ctx: _Ctx, done: asyncio.Event, task: "asyncio.Task[None]") -> None:
        """The ONLY place that releases the registry and signals ``done``: it runs however the task ended.

        (A task cancelled before its first step never executes its own ``finally``: relying on the coroutine to signal
        its end would leave ``exclusive()`` waiting for a run that no longer exists.)
        """
        try:
            if not ctx.started:  # cancelled before it began: the row is still `pending`
                self._write_outcome(ctx, GmailSyncRunStatus.FAILED.value, "cancelled")
            if not task.cancelled():
                task.exception()  # retrieved: never an "exception was never retrieved" warning
        except Exception as exc:  # noqa: BLE001
            logger.error("gmail sync: could not close the run (%s)", type(exc).__name__)
        finally:
            if self._active is not None and self._active.run_id == ctx.run_id:
                self._active = None
            done.set()  # "no further write of this run is possible": its task is over

    async def _run(self, ctx: _Ctx) -> None:
        ctx.started = True
        status, code = GmailSyncRunStatus.FAILED.value, "internal_error"
        cancelled = False
        try:
            try:
                async with asyncio.timeout(self._s.gmail_sync_run_timeout_seconds):
                    ctx.client = self._make_client(ctx)
                    self._mark_running(ctx)
                    if ctx.mode == GmailSyncMode.INCREMENTAL.value:
                        await self._incremental(ctx)
                    else:
                        await self._full(ctx)
                    if ctx.stats.errors:
                        status, code = GmailSyncRunStatus.PARTIAL.value, ctx.first_error or "partial"
                    else:
                        self._complete(ctx)  # ONE guarded transaction: run -> completed + new cursor
                        status, code = GmailSyncRunStatus.COMPLETED.value, ""
            except TimeoutError:
                code = "timeout"
            except asyncio.CancelledError:
                code, cancelled = "cancelled", True
            except SyncClosed:
                code = "cancelled"
            except AccountChanged:
                code = "account_changed"
            except GmailApiError as exc:
                code = exc.code
                if exc.code == "invalid_grant":
                    code = "invalid_grant" if self._mark_needs_reauth(ctx.binding) else "account_changed"
            except CryptoError:
                code = "token_undecryptable"
            except SQLAlchemyError as exc:
                code = "database_error"
                logger.error("gmail sync: database error (%s)", type(exc).__name__)
            except Exception as exc:  # noqa: BLE001 - only the class name is ever logged
                logger.error("gmail sync: unexpected failure (%s)", type(exc).__name__)
        finally:
            try:
                if ctx.client is not None:
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await ctx.client.aclose()
                if status != GmailSyncRunStatus.COMPLETED.value:
                    self._write_outcome(ctx, status, code)
                logger.info(
                    "gmail sync: run %s (%s) listed=%d fetched=%d created=%d updated=%d skipped=%d deleted=%d errors=%d",
                    status, code or "ok", ctx.stats.listed, ctx.stats.fetched, ctx.stats.created, ctx.stats.updated,
                    ctx.stats.skipped_policy, ctx.stats.deleted, ctx.stats.errors,
                )
            except Exception as exc:  # noqa: BLE001
                logger.error("gmail sync: could not record the run outcome (%s)", type(exc).__name__)
        if cancelled:
            raise asyncio.CancelledError

    def _make_client(self, ctx: _Ctx) -> GmailApiClient:
        key = self._s.gmail_token_encryption_key
        if key is None:
            raise CryptoError("missing key")
        refresh = TokenCipher.from_encoded_key(key.get_secret_value()).decrypt(ctx.binding.version)

        async def on_rotation(new_token: str) -> None:
            self._rotate(ctx.binding, new_token)

        client = GmailApiClient(
            self._s, refresh, on_rotation=on_rotation, transport=self._transport, sleep=self._sleep,
        )
        del refresh
        return client

    # ====================================================================================== DB primitives
    # Everything below is synchronous, runs in the event-loop thread and contains no `await`.
    def _account_guard(self, binding: AccountBinding) -> Any:
        """No-op UPDATE: takes the write lock and matches only if the account is still this exact connection."""
        return update(GmailAccount).where(
            GmailAccount.id == binding.account_id,
            GmailAccount.refresh_token_encrypted == binding.version,
            GmailAccount.status == GmailAccountStatus.CONNECTED.value,
        ).values(slot=GmailAccount.slot, updated_at=GmailAccount.updated_at).execution_options(
            synchronize_session=False)

    def _guarded(self, binding: AccountBinding, work: Callable[[Session], T]) -> T:
        """ONE transaction: guard first, then ``work``, then commit. The session is always closed."""
        if self._closing or self._closed:
            raise SyncClosed
        with self._factory() as db:
            try:
                if db.execute(self._account_guard(binding)).rowcount != 1:
                    raise AccountChanged
                result = work(db)
                db.commit()
                return result
            except BaseException:
                db.rollback()
                raise

    def _rotate(self, binding: AccountBinding, new_token: str) -> None:
        """Persist a rotated refresh token with a conditional UPDATE on the captured version.

        The binding adopts the new version only after the commit succeeded. If the account was reconnected or removed
        meanwhile, nothing is written (the newer token is never overwritten) and the run stops.
        """
        if self._closing or self._closed:
            raise SyncClosed
        key = self._s.gmail_token_encryption_key
        if key is None:
            raise CryptoError("missing key")
        envelope = TokenCipher.from_encoded_key(key.get_secret_value()).encrypt(new_token)
        with self._factory() as db:
            try:
                result = db.execute(update(GmailAccount).where(
                    GmailAccount.id == binding.account_id,
                    GmailAccount.refresh_token_encrypted == binding.version,
                    GmailAccount.status == GmailAccountStatus.CONNECTED.value,
                ).values(refresh_token_encrypted=envelope, token_updated_at=self._clock())
                    .execution_options(synchronize_session=False))
                if result.rowcount != 1:
                    raise AccountChanged
                db.commit()
            except BaseException:
                db.rollback()
                raise
        binding.version = envelope  # only now: the new version is committed

    def _mark_needs_reauth(self, binding: AccountBinding) -> bool:
        """``invalid_grant``: flag the account, but only if it is still the very connection this run used."""
        if self._closing or self._closed:
            return False
        now = self._clock()
        with self._factory() as db:
            try:
                result = db.execute(update(GmailAccount).where(
                    GmailAccount.id == binding.account_id,
                    GmailAccount.refresh_token_encrypted == binding.version,
                    GmailAccount.status == GmailAccountStatus.CONNECTED.value,
                ).values(status=GmailAccountStatus.NEEDS_REAUTH.value, last_error_code="invalid_grant",
                         last_error_at=now, last_sync_at=now).execution_options(synchronize_session=False))
                db.commit()
                return result.rowcount == 1
            except BaseException:
                db.rollback()
                raise

    def _flush_run(self, db: Session, ctx: _Ctx, stats: RunStats, **fields: Any) -> None:
        db.execute(update(GmailSyncRun).where(GmailSyncRun.id == ctx.run_id).values(
            messages_listed=stats.listed, messages_fetched=stats.fetched, messages_created=stats.created,
            messages_updated=stats.updated, messages_skipped_policy=stats.skipped_policy,
            messages_deleted=stats.deleted, errors_count=stats.errors, details=dict(ctx.details), **fields,
        ).execution_options(synchronize_session=False))

    def _mark_running(self, ctx: _Ctx) -> None:
        def work(db: Session) -> None:
            self._flush_run(db, ctx, ctx.stats, status=GmailSyncRunStatus.RUNNING.value, started_at=self._clock())

        self._guarded(ctx.binding, work)

    def _complete(self, ctx: _Ctx) -> None:
        """The final transaction: run -> completed AND new cursor, atomically, behind the account guard."""
        assert ctx.new_cursor is not None
        cursor = ctx.new_cursor

        def work(db: Session) -> None:
            now = self._clock()
            self._flush_run(db, ctx, ctx.stats, status=GmailSyncRunStatus.COMPLETED.value, finished_at=now,
                            history_id_end=cursor, error_code=None, error_detail=None)
            db.execute(update(GmailAccount).where(GmailAccount.id == ctx.binding.account_id).values(
                history_id=cursor, history_id_updated_at=now, last_sync_at=now, last_success_at=now,
                last_error_code=None, last_error_at=None,
            ).execution_options(synchronize_session=False))

        self._guarded(ctx.binding, work)

    def _write_outcome(self, ctx: _Ctx, status: str, code: str) -> None:
        """Record a non-completed outcome. The cursor is NEVER touched here. Allowed while closing (UPDATE only)."""
        now = self._clock()
        with self._factory() as db:
            try:
                detail = RUN_ERROR_TEXT["partial"] if status == GmailSyncRunStatus.PARTIAL.value \
                    else RUN_ERROR_TEXT.get(code)
                self._flush_run(db, ctx, ctx.stats, status=status, finished_at=now, history_id_end=None,
                                error_code=code, error_detail=detail)
                if code not in ("account_changed", "cancelled"):
                    db.execute(update(GmailAccount).where(
                        GmailAccount.id == ctx.binding.account_id,
                        GmailAccount.refresh_token_encrypted == ctx.binding.version,
                        GmailAccount.status == GmailAccountStatus.CONNECTED.value,
                    ).values(last_sync_at=now, last_error_code=code[:50], last_error_at=now)
                        .execution_options(synchronize_session=False))
                db.commit()
            except BaseException:
                db.rollback()
                raise

    # ====================================================================================== reads / upserts
    def _known(self, ids: list[str]) -> dict[str, bool]:
        """id -> already tombstoned?, for the ids that exist locally."""
        out: dict[str, bool] = {}
        with self._factory() as db:
            for i in range(0, len(ids), 500):
                rows = db.execute(select(Email.gmail_message_id, Email.gmail_deleted_at).where(
                    Email.gmail_message_id.in_(ids[i:i + 500])))
                out.update({mid: deleted is not None for mid, deleted in rows})
        return out

    @staticmethod
    def _new_email(p: ParsedMessage, now: datetime) -> Email:
        return Email(
            gmail_message_id=p.gmail_message_id, thread_id=p.thread_id, sender=p.sender, subject=p.subject,
            body_preview=p.body_preview, received_at=p.received_at, status=p.status, history_id=p.history_id,
            rfc_message_id=p.rfc_message_id, in_reply_to=p.in_reply_to, references_header=p.references_header,
            sender_name=p.sender_name, reply_to=p.reply_to, recipients=list(p.recipients), direction=p.direction,
            label_ids=list(p.label_ids), has_attachments=p.has_attachments, attachments=list(p.attachments),
            synced_at=now,
        )

    @staticmethod
    def _set_labels(email: Email, labels: list[str], now: datetime) -> bool:
        """Gmail-owned fields only. ``processed`` / ``archived`` are the user's workflow states: never overwritten."""
        changed = False
        if list(email.label_ids or []) != labels:
            email.label_ids = labels
            changed = True
        if email.status in (EmailStatus.UNREAD.value, EmailStatus.READ.value):
            wanted = EmailStatus.UNREAD.value if "UNREAD" in labels else EmailStatus.READ.value
            if email.status != wanted:
                email.status = wanted
                changed = True
        if changed:
            email.synced_at = now
        return changed

    def _write_parsed(self, ctx: _Ctx, parsed: list[ParsedMessage], extra: RunStats) -> RunStats:
        """Upsert a batch (one guarded transaction). Existing rows: labels / unread-read only, nothing else."""
        def work(db: Session) -> RunStats:
            now = self._clock()
            delta = RunStats(fetched=extra.fetched, skipped_policy=extra.skipped_policy, errors=extra.errors)
            rows = {e.gmail_message_id: e for e in db.scalars(select(Email).where(
                Email.gmail_message_id.in_([p.gmail_message_id for p in parsed])))} if parsed else {}
            for p in parsed:
                existing = rows.get(p.gmail_message_id)
                if existing is None:
                    if LABEL_INBOX not in p.label_ids:
                        delta.skipped_policy += 1  # not (or no longer) in the INBOX: outside the synced perimeter
                        continue
                    created = self._new_email(p, now)
                    classify_in_place(created, now)  # local rules, same transaction; a failure leaves it unclassified
                    db.add(created)
                    delta.created += 1
                elif existing.gmail_deleted_at is not None:
                    delta.skipped_policy += 1  # a tombstone is never revived
                else:
                    if self._set_labels(existing, list(p.label_ids), now):
                        delta.updated += 1
                    classify_in_place(existing, now)  # only if it has no category yet (never a reviewed one)
            db.flush()
            self._flush_run(db, ctx, ctx.stats.plus(delta))
            return delta

        delta = self._guarded(ctx.binding, work)
        ctx.stats = ctx.stats.plus(delta)
        return delta

    def _write_label_events(self, ctx: _Ctx, chunk: list[tuple[str, list[tuple[str, frozenset[str]]]]]) -> None:
        def work(db: Session) -> RunStats:
            now = self._clock()
            delta = RunStats()
            rows = {e.gmail_message_id: e for e in db.scalars(select(Email).where(
                Email.gmail_message_id.in_([mid for mid, _ in chunk])))}
            for mid, events in chunk:
                email = rows.get(mid)
                if email is None or email.gmail_deleted_at is not None:
                    continue
                labels = list(email.label_ids or [])
                for kind, changed in events:  # chronological, set operations: idempotent on replay
                    if kind == "add":
                        labels += [x for x in sorted(changed) if x not in labels]
                    else:
                        labels = [x for x in labels if x not in changed]
                if self._set_labels(email, labels, now):
                    delta.updated += 1
                classify_in_place(email, now)  # only if it has no category yet (never a reviewed one)
            db.flush()
            self._flush_run(db, ctx, ctx.stats.plus(delta))
            return delta

        ctx.stats = ctx.stats.plus(self._guarded(ctx.binding, work))

    def _write_tombstones(self, ctx: _Ctx, ids: list[str]) -> None:
        def work(db: Session) -> RunStats:
            delta = RunStats()
            for email in db.scalars(select(Email).where(
                    Email.gmail_message_id.in_(ids), Email.gmail_deleted_at.is_(None))):
                tombstone_email(db, email)
                delta.deleted += 1
            self._flush_run(db, ctx, ctx.stats.plus(delta))
            return delta

        ctx.stats = ctx.stats.plus(self._guarded(ctx.binding, work))

    # ============================================================================== fetch + parse
    async def _fetch_many(self, ctx: _Ctx, ids: list[str]) -> list[tuple[str, Any]]:
        assert ctx.client is not None
        client = ctx.client
        sem = asyncio.Semaphore(self._s.gmail_sync_concurrency)

        async def one(mid: str) -> tuple[str, Any]:
            async with sem:
                try:
                    return mid, await client.get_message(mid)
                except GmailApiError as exc:
                    return mid, exc

        tasks = [asyncio.ensure_future(one(mid)) for mid in ids]
        try:
            return list(await asyncio.gather(*tasks))
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)  # reap: no orphan fetch survives the run

    def _parse_sync(self, raw: Any) -> ParsedMessage | MessageSkip:
        try:
            return parse_message(raw, preview_chars=self._s.gmail_sync_preview_chars,
                                 max_bytes=self._s.gmail_sync_max_message_bytes)
        except Exception:  # noqa: BLE001 - the parser must not raise; if it does, the message is simply skipped
            return MessageSkip("malformed")

    async def _fetch_and_store(self, ctx: _Ctx, ids: list[str]) -> None:
        """Fetch -> parse (threads, pure) -> ONE guarded write per chunk."""
        step = self._s.gmail_sync_batch_size
        for i in range(0, len(ids), step):
            chunk = ids[i:i + step]
            results = await self._fetch_many(ctx, chunk)
            extra = RunStats()
            raws: list[Any] = []
            for _, outcome in results:
                if isinstance(outcome, GmailApiError):
                    code = outcome.code
                    if code in FATAL_CODES:
                        raise outcome
                    if code == "not_found":  # gone between listing and fetching: counted, never a deletion
                        ctx.details["vanished"] = ctx.details.get("vanished", 0) + 1
                    elif code == "too_large":
                        extra.skipped_policy += 1
                        ctx.details["too_large"] = ctx.details.get("too_large", 0) + 1
                    else:
                        extra.errors += 1
                        ctx.first_error = ctx.first_error or code
                else:
                    extra.fetched += 1
                    raws.append(outcome)
            parsed_all = await asyncio.gather(*(asyncio.to_thread(self._parse_sync, raw) for raw in raws))
            parsed: list[ParsedMessage] = []
            for item in parsed_all:
                if isinstance(item, MessageSkip):
                    extra.skipped_policy += 1  # deterministic: retrying cannot help, so it must not freeze the cursor
                    ctx.details[item.reason] = ctx.details.get(item.reason, 0) + 1
                else:
                    parsed.append(item)
            self._write_parsed(ctx, parsed, extra)

    # ======================================================================================== full / window
    async def _full(self, ctx: _Ctx) -> None:
        assert ctx.client is not None
        client, s = ctx.client, self._s
        ctx.mode = GmailSyncMode.FULL.value
        cursor = await client.get_profile_history_id()  # read BEFORE listing: overlap is absorbed by idempotence
        since = self._clock() - timedelta(days=s.gmail_sync_initial_days)
        query = f"after:{int(since.timestamp())}"
        ids: list[str] = []
        token: str | None = None
        truncated = False
        while True:
            page = await client.list_messages(
                label_id=LABEL_INBOX, query=query, max_results=min(s.gmail_sync_page_size, ctx.limit - len(ids)),
                page_token=token,
            )
            seen = set(ids)
            ids.extend(i for i in dict.fromkeys(page.ids) if i not in seen)
            token = page.next_page_token
            if len(ids) >= ctx.limit:
                ids = ids[:ctx.limit]
                truncated = token is not None
                break
            if not token:
                break
        ctx.details["coverage"] = {
            "kind": "window", "label": LABEL_INBOX, "since": since.isoformat(), "days": s.gmail_sync_initial_days,
            "max_messages": ctx.limit, "truncated_by_limit": truncated,
        }
        ctx.stats.listed = len(ids)
        known = self._known(ids)
        await self._fetch_and_store(ctx, [i for i in ids if i not in known])  # known rows are left untouched
        ctx.new_cursor = cursor

    # =================================================================================== incremental
    async def _incremental(self, ctx: _Ctx) -> None:
        assert ctx.client is not None and ctx.cursor is not None
        records: list[dict[str, Any]] = []
        token: str | None = None
        last_history_id: str | None = None
        try:
            while True:
                page = await ctx.client.list_history(ctx.cursor, token)
                records.extend(page.records)
                last_history_id = page.history_id or last_history_id
                token = page.next_page_token
                if not token:
                    break
        except GmailApiError as exc:
            if exc.code != "history_expired":
                raise
            ctx.details["fallback"] = "history_expired"  # the cursor is too old: bounded window resync instead
            ctx.cursor = None
            self._guarded(ctx.binding, lambda db: self._flush_run(  # the run row says what actually ran
                db, ctx, ctx.stats, mode=GmailSyncMode.FULL.value))
            await self._full(ctx)
            return

        ids_seen = [int(r["id"]) for r in records if str(r.get("id", "")).isdigit()]
        ctx.new_cursor = last_history_id or (str(max(ids_seen)) if ids_seen else ctx.cursor)
        ev = self._collect_events(records)
        ctx.stats.listed = len(ev.mentioned)
        known = self._known(sorted(ev.mentioned))
        deleted = set(ev.deleted)

        # 1. labels of messages we already hold (spam / trash / archive / read: labels only, never a deletion)
        changes = [(mid, evs) for mid, evs in ev.label_events.items()
                   if mid in known and not known[mid] and mid not in deleted]
        step = self._s.gmail_sync_batch_size
        for i in range(0, len(changes), step):
            self._write_label_events(ctx, changes[i:i + step])
        # 2. new messages (added, or moved back into the INBOX) that we do not hold yet
        wanted = [mid for mid in dict.fromkeys([*ev.added, *sorted(ev.inbox_added)])
                  if mid not in known and mid not in deleted]
        await self._fetch_and_store(ctx, wanted)
        # 3. confirmed deletions: the ONLY place a tombstone can be created
        victims = [mid for mid in ev.deleted if mid in known and not known[mid]]
        for i in range(0, len(victims), step):
            self._write_tombstones(ctx, victims[i:i + step])

    @staticmethod
    def _message_id(item: Any) -> str | None:
        message = item.get("message") if isinstance(item, dict) else None
        mid = message.get("id") if isinstance(message, dict) else None
        return mid if isinstance(mid, str) and _ID.fullmatch(mid) else None

    def _collect_events(self, records: list[dict[str, Any]]) -> _Events:
        ev = _Events()

        def ordered(rec: dict[str, Any]) -> int:
            raw = str(rec.get("id", ""))
            return int(raw) if raw.isdigit() else 0

        for rec in sorted(records, key=ordered):
            for item in rec.get("messagesAdded") or []:
                mid = self._message_id(item)
                if mid:
                    ev.mentioned.add(mid)
                    if mid not in ev.added:
                        ev.added.append(mid)
            for key, kind in (("labelsAdded", "add"), ("labelsRemoved", "remove")):
                for item in rec.get(key) or []:
                    mid = self._message_id(item)
                    labels = item.get("labelIds") if isinstance(item, dict) else None
                    if not mid or not isinstance(labels, list):
                        continue
                    changed = frozenset(x for x in labels if isinstance(x, str))
                    ev.mentioned.add(mid)
                    ev.label_events.setdefault(mid, []).append((kind, changed))
                    if kind == "add" and LABEL_INBOX in changed:
                        ev.inbox_added.add(mid)
            for item in rec.get("messagesDeleted") or []:
                mid = self._message_id(item)
                if mid:
                    ev.mentioned.add(mid)
                    if mid not in ev.deleted:
                        ev.deleted.append(mid)
        return ev
