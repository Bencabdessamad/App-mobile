"""Gmail connection endpoints that REQUIRE the personal API token (mounted on the protected ``api_router``).

The OAuth callback is NOT here: it is the only other public route and lives in ``gmail_callback``.
"""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from app.api.deps import DbSession, get_gmail_service, get_gmail_sync_service
from app.core.config import get_settings
from app.schemas.email import ClassifyRequest, ClassifyResponse
from app.schemas.gmail import (
    DisconnectResponse,
    GmailStatus,
    PurgedCounts,
    StartRequest,
    StartResponse,
)
from app.services.email_classification_service import classify_pending
from app.services.gmail_connection_service import (
    AlreadyConnectedError,
    GmailConnectionService,
    GmailDisabledError,
)
from app.services.gmail_sync_service import (
    GmailSyncService,
    ServiceClosedError,
    SyncStillRunningError,
)

router = APIRouter(prefix="/gmail", tags=["gmail"])
Service = Annotated[GmailConnectionService, Depends(get_gmail_service)]
Sync = Annotated[GmailSyncService, Depends(get_gmail_sync_service)]


@router.post("/oauth/start", response_model=StartResponse)
def start_oauth(db: DbSession, service: Service, body: StartRequest | None = None) -> StartResponse:
    """Start (or restart: a pending flow is replaced) the Google consent flow.

    Open the returned ``authorization_url`` in the browser of the machine hosting the backend.
    """
    try:
        flow = service.start(db)
    except GmailDisabledError:
        raise HTTPException(status_code=503, detail="gmail_disabled") from None
    except AlreadyConnectedError:
        raise HTTPException(status_code=409, detail="already_connected") from None
    return StartResponse(
        authorization_url=service.authorization_url(flow), expires_at=flow.expires_at,
        redirect_uri=flow.redirect_uri,
    )


@router.get("/status", response_model=GmailStatus)
def gmail_status(db: DbSession, service: Service, sync: Sync) -> GmailStatus:
    """Connection state and, in ``sync``, what the synchronisation has done. Read-only, no call to Google."""
    return GmailStatus.model_validate(service.status(db, sync.active_run_id))


@router.post("/disconnect", response_model=DisconnectResponse)
async def disconnect(db: DbSession, service: Service) -> JSONResponse:
    """Revoke the Google grant and delete every local Gmail row. Jobs and applications are kept.

    200 when the local purge succeeded (check ``complete`` and ``warnings`` for the Google side),
    500 when the local purge itself failed (``complete`` is then false).
    409 ``sync_still_running`` when a running synchronisation could not be stopped in time: nothing was done.
    503 ``shutting_down`` when the application is stopping: nothing was done.
    """
    try:
        outcome = await service.disconnect(db)
    except ServiceClosedError:
        # The application is shutting down (or has shut down): refused before any revocation or purge.
        raise HTTPException(status_code=503, detail="shutting_down") from None
    except SyncStillRunningError:
        # A synchronisation could not be stopped in time: nothing was revoked, nothing was purged.
        raise HTTPException(status_code=409, detail="sync_still_running") from None
    body = DisconnectResponse(
        complete=outcome.complete, local_data_purged=outcome.local_data_purged,
        revocation=outcome.revocation,  # type: ignore[arg-type]
        purged=None if outcome.purged is None else PurgedCounts(
            gmail_accounts=outcome.purged.gmail_accounts, gmail_sync_runs=outcome.purged.gmail_sync_runs,
            emails=outcome.purged.emails, email_drafts=outcome.purged.email_drafts,
        ),
        physically_reclaimed=outcome.physically_reclaimed, warnings=outcome.warnings,
    )
    return JSONResponse(status_code=200 if outcome.local_data_purged else 500, content=body.model_dump(mode="json"))


@router.post("/emails/classify", response_model=ClassifyResponse)
def classify_emails(db: DbSession, body: ClassifyRequest | None = None) -> ClassifyResponse:
    """Classify previously synchronised e-mails that have no category yet (newest first), at most ``limit`` per call.

    Local only: it reads the stored fields, calls neither Gmail nor any AI service, and never rewrites a message that
    already has a category (in particular one set by the user). Repeat the call until ``remaining`` is 0. The answer
    holds counts only, never the content of a message.
    """
    if not get_settings().gmail_enabled:
        raise HTTPException(status_code=503, detail="gmail_disabled")
    result = classify_pending(db, (body or ClassifyRequest()).limit)
    return ClassifyResponse(processed=result.processed, classified=result.classified, skipped=result.skipped,
                            remaining=result.remaining)
