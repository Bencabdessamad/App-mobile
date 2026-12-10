"""Periodic Gmail synchronisation (J3c-3): one dedicated asyncio loop owned by the FastAPI lifespan.

* Off unless ``GMAIL_SYNC_PERIODIC_ENABLED``. The first run happens one interval after startup, never at startup.
* The interval runs from the END of a run to the start of the next one, so two runs can never overlap (and the service
  admits a single run anyway).
* After each failure the delay doubles, up to ``max(6 h, interval)``; a success resets it.
* The loop only AWAITS a run, it never owns it: cancelling the loop does not cancel an admitted run (that is the job of
  ``GmailSyncService.shutdown()`` / ``exclusive()``, J3b). Stop the loop first, then shut the service down.
* A refusal never reaches Google. Nothing here logs more than an exception type.
"""
import asyncio
import logging
from collections.abc import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.models import GmailSyncRun
from app.services.gmail_sync_service import GmailSyncService, SyncRefused

logger = logging.getLogger(__name__)

BACKOFF_CAP_MINUTES = 360
# The run was interrupted from outside (disconnection, shutdown, concurrent change): not a Gmail failure.
NEUTRAL_CODES = frozenset({"cancelled", "account_changed", "interrupted"})
# Nothing to synchronise until the user acts: wait one plain interval, with no inherited backoff.
WAITING_FOR_USER = frozenset({"not_connected", "needs_reauth", "scope_mismatch"})


def delay_seconds(interval_minutes: int, failures: int) -> float:
    cap = max(BACKOFF_CAP_MINUTES, interval_minutes)
    return min(interval_minutes * 2 ** min(failures, 20), cap) * 60.0


def _outcome(factory: "sessionmaker[Session]", run_id: object) -> tuple[str, str | None]:
    with factory() as db:
        row = db.execute(select(GmailSyncRun.status, GmailSyncRun.error_code).where(GmailSyncRun.id == run_id)).one()
    return row.status, row.error_code


async def run_periodic(
    settings: Settings, sync: GmailSyncService, factory: "sessionmaker[Session]",
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
) -> None:
    interval = settings.gmail_sync_interval_minutes
    failures = 0
    while True:
        await sleep(delay_seconds(interval, failures))
        try:
            run_id = await sync.start_run("auto", trigger="scheduled")
        except SyncRefused as exc:
            if exc.code == "gmail_disabled":
                return
            if exc.code in WAITING_FOR_USER:
                failures = 0
            continue  # sync_in_progress / disconnect_in_progress: skip this tick, the backoff is untouched
        except Exception as exc:  # noqa: BLE001 - the loop must survive anything but its own cancellation
            logger.error("gmail periodic sync: could not start a run (%s)", type(exc).__name__)
            failures += 1
            continue
        try:
            await sync.wait_idle()  # no await since start_run returned: this is the run just admitted
            status, code = _outcome(factory, run_id)
        except Exception as exc:  # noqa: BLE001
            logger.error("gmail periodic sync: could not read the run outcome (%s)", type(exc).__name__)
            failures += 1
            continue
        if status == "completed":
            failures = 0
        elif code not in NEUTRAL_CODES:
            failures += 1


def start_periodic(
    settings: Settings, sync: GmailSyncService, factory: "sessionmaker[Session]"
) -> "asyncio.Task[None] | None":
    if not settings.gmail_sync_periodic_enabled:
        return None
    return asyncio.create_task(run_periodic(settings, sync, factory), name="gmail-periodic-sync")


async def stop_periodic(task: "asyncio.Task[None] | None") -> None:
    if task is None:
        return
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
