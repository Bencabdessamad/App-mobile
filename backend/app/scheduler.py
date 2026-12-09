"""In-process automatic collection (APScheduler).

LIMITATION: the scheduler lives inside the Python process. With several Uvicorn/Gunicorn
workers each worker would start its own scheduler. Overlap is still prevented through the
`collection_runs` table (one live run at a time, checked in the DB), but runs would fire
once per worker. Enable the scheduler in a single worker/process only.
"""

import logging
from collections.abc import Awaitable, Callable

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.core.config import Settings

log = logging.getLogger(__name__)

JOB_ID = "scheduled-collection"
_active: AsyncIOScheduler | None = None


def build_scheduler(
    settings: Settings, job: Callable[[], Awaitable[object]]
) -> AsyncIOScheduler:
    """Create (not start) a scheduler with the single collection job."""
    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.add_job(
        job,
        "interval",
        minutes=settings.collection_interval_minutes,
        id=JOB_ID,
        max_instances=1,  # never overlap with itself
        coalesce=True,  # collapse missed ticks into one
        misfire_grace_time=300,
        replace_existing=True,
    )
    return scheduler


def start_scheduler(
    settings: Settings, job: Callable[[], Awaitable[object]]
) -> AsyncIOScheduler | None:
    """Start the scheduler if enabled and none is running in this process."""
    global _active
    if not settings.scheduler_enabled:
        log.info("Automatic collection disabled (SCHEDULER_ENABLED=false)")
        return None
    if _active is not None and _active.running:
        log.warning("A scheduler is already running in this process; not starting another")
        return None
    scheduler = build_scheduler(settings, job)
    scheduler.start()  # returns immediately; the first run fires after one interval
    _active = scheduler
    log.info("Automatic collection every %d min", settings.collection_interval_minutes)
    return scheduler


def stop_scheduler(scheduler: AsyncIOScheduler | None) -> None:
    global _active
    if scheduler is None:
        return
    if scheduler.running:
        scheduler.shutdown(wait=False)
    if _active is scheduler:
        _active = None
