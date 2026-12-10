"""Manual Gmail synchronisation (J3b). Mounted on the protected ``api_router``: the personal API token is required.

* ``POST /gmail/sync``              starts a run and answers **202** at once; the run goes on in the background.
* ``GET  /gmail/sync/runs/{id}``    status and results of one run (poll it).
* ``GET  /gmail/sync/runs``         the most recent runs.

A run is a repeatable, de-duplicated synchronisation, NOT an idempotent request: retrying a POST whose response was lost
may start a second run if the first has already finished. No message is stored twice and the cursor only moves forward
on a complete run, but Gmail may be called again. There is deliberately no idempotency key.

The GET routes never wait for the synchronisation lock (they do not use it). They read SQLite through their own
session, so a read can only be delayed for the instant a write batch is being committed.
"""
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select

from app.api.deps import DbSession, get_gmail_sync_service
from app.models import GmailSyncRun
from app.models.enums import GmailSyncRunStatus
from app.schemas.gmail_sync import (
    GmailSyncRunList,
    GmailSyncRunRead,
    SyncStartRequest,
    to_read,
    to_summary,
)
from app.services.gmail_sync_service import GmailSyncService, SyncRefused

POLL_HINT_SECONDS = "2"
NO_STORE = {"Cache-Control": "no-store"}


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/gmail/sync", tags=["gmail-sync"], dependencies=[Depends(_no_store)])
Sync = Annotated[GmailSyncService, Depends(get_gmail_sync_service)]


@router.post("", response_model=GmailSyncRunRead, status_code=202)
async def start_sync(
    response: Response, db: DbSession, sync: Sync, body: SyncStartRequest | None = None
) -> GmailSyncRunRead | JSONResponse:
    """Start a synchronisation. 202 + the run (``pending``); poll ``GET /gmail/sync/runs/{id}``.

    409: ``not_connected`` | ``needs_reauth`` | ``scope_mismatch`` | ``disconnect_in_progress`` |
    ``sync_in_progress`` (then ``active_run_id`` names the run to poll). 503: ``gmail_disabled``.
    """
    body = body or SyncStartRequest()
    try:
        run_id = await sync.start_run(body.mode, body.max_messages)
    except SyncRefused as refused:
        if refused.code == "gmail_disabled":
            raise HTTPException(status_code=503, detail="gmail_disabled") from None
        content: dict[str, object] = {"detail": refused.code}
        if refused.code == "sync_in_progress" and sync.active_run_id is not None:
            content["active_run_id"] = str(sync.active_run_id)
        return JSONResponse(status_code=409, content=content, headers=NO_STORE)
    # No `await` since start_run returned: the task has not run a single step yet, so the row is still `pending`.
    run = db.get(GmailSyncRun, run_id)
    assert run is not None
    result = to_read(run, sync.active_run_id)
    db.rollback()  # leave no open read transaction behind
    response.headers["Location"] = f"/api/v1/gmail/sync/runs/{run_id}"
    response.headers["Retry-After"] = POLL_HINT_SECONDS
    return result


@router.get("/runs", response_model=GmailSyncRunList)
def list_runs(
    db: DbSession, sync: Sync,
    status: GmailSyncRunStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> GmailSyncRunList:
    """The most recent runs, newest first, with the run executing right now (if any)."""
    stmt = select(GmailSyncRun)
    if status is not None:
        stmt = stmt.where(GmailSyncRun.status == status.value)
    stmt = stmt.order_by(GmailSyncRun.created_at.desc(), GmailSyncRun.id).limit(limit)
    active = sync.active_run_id
    return GmailSyncRunList(items=[to_summary(r, active) for r in db.scalars(stmt)], active_run_id=active)


@router.get("/runs/{run_id}", response_model=GmailSyncRunRead)
def get_run(run_id: uuid.UUID, db: DbSession, sync: Sync, response: Response) -> GmailSyncRunRead:
    run = db.get(GmailSyncRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="sync_run_not_found")
    if run.status in (GmailSyncRunStatus.PENDING.value, GmailSyncRunStatus.RUNNING.value):
        response.headers["Retry-After"] = POLL_HINT_SECONDS
    return to_read(run, sync.active_run_id)
