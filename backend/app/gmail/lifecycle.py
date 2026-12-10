"""Startup and shutdown of the Gmail synchronisation inside the FastAPI lifespan (J3b).

Order matters and is enforced here:

* startup: acquire the single-worker lock FIRST, only then mark the runs left ``pending``/``running`` by a dead process
  as ``interrupted``. Sweeping before owning the lock could "interrupt" the live run of another process.
* shutdown: the lock is released ONLY when the service reports a really clean end (no run, no exclusive operation, no
  open connection). Otherwise it is kept (the OS drops it when the process exits) and the failure is logged.

``engine.dispose()`` is deliberately never called: nothing here may pull a connection from under a task that could
still be writing.
"""
import asyncio
import logging
from typing import Protocol

from app.services.gmail_sync_service import GmailSyncService

logger = logging.getLogger(__name__)


class Guard(Protocol):
    def acquire(self) -> None: ...

    def release(self) -> None: ...


def start_gmail(guard: Guard, sync: GmailSyncService) -> None:
    """Take the single-worker lock (raises when another process holds it), then sweep the orphan runs."""
    guard.acquire()  # may raise SingleWorkerError: nothing is touched then
    try:
        sync.sweep_orphans()
    except Exception as exc:  # noqa: BLE001 - never fatal: the next admission sweeps again
        logger.error("gmail sync: orphan-run sweep failed at startup (%s)", type(exc).__name__)


async def stop_gmail(guard: Guard, sync: GmailSyncService, grace: float | None = None) -> bool:
    """Shut the service down; release the lock only if that was clean. Returns whether it was clean."""
    try:
        clean = await sync.shutdown(grace)
    except asyncio.CancelledError:
        logger.error("gmail sync: shutdown cancelled before completion: the single-worker lock is NOT released")
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("gmail sync: shutdown failed (%s): the single-worker lock is NOT released", type(exc).__name__)
        return False
    if not clean:
        logger.error("gmail sync: shutdown NOT clean: the single-worker lock is NOT released")
        return False
    guard.release()
    return True
