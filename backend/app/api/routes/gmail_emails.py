"""Read and review the synchronised e-mails (J5a). Mounted on the protected ``api_router``: the API token is required.

Local only: nothing here calls Google, writes to Gmail or sends anything. Tombstones are never exposed. Every answer
carries ``Cache-Control: no-store`` (it holds mail metadata and text). Route order matters: the fixed paths
(``/thread/...``) are declared before ``/{email_id}``; ``POST /gmail/emails/classify`` lives in ``gmail.py`` and is a
different method.
"""
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from sqlalchemy.exc import OperationalError

from app.api.deps import DbSession
from app.core.config import get_settings
from app.models.enums import EmailCategory, EmailClassifier, EmailDirection, EmailStatus
from app.schemas.common import UTCDatetime
from app.schemas.email import (
    EmailDetail,
    EmailListItem,
    EmailPage,
    EmailPatch,
    EmailThread,
)
from app.services import email_service
from app.services.email_service import EmailFilters, InvalidCursorError


def _require_gmail_enabled() -> None:
    if not get_settings().gmail_enabled:
        raise HTTPException(status_code=503, detail="gmail_disabled")


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/gmail/emails", tags=["gmail-emails"],
                   dependencies=[Depends(_require_gmail_enabled), Depends(_no_store)])
ThreadId = Annotated[str, Path(min_length=1, max_length=255, pattern=r"^[A-Za-z0-9_.:-]+$")]


@router.get("", response_model=EmailPage)
def list_emails(
    db: DbSession,
    category: Annotated[list[EmailCategory] | None, Query(description="Repeat to accept several")] = None,
    classified: Annotated[bool | None, Query(description="true: has a category, false: none yet")] = None,
    classifier: Annotated[list[EmailClassifier] | None, Query()] = None,
    status: Annotated[list[EmailStatus] | None, Query()] = None,
    direction: EmailDirection | None = None,
    has_attachments: bool | None = None,
    application_id: uuid.UUID | None = None,
    linked: Annotated[bool | None, Query(description="true: attached to an application")] = None,
    received_after: Annotated[UTCDatetime | None, Query(description="Inclusive, timezone required")] = None,
    received_before: Annotated[UTCDatetime | None, Query(description="Exclusive, timezone required")] = None,
    limit: Annotated[int, Query(ge=1, le=email_service.MAX_PAGE)] = email_service.DEFAULT_PAGE,
    cursor: Annotated[str | None, Query(max_length=email_service.MAX_CURSOR_CHARS)] = None,
) -> EmailPage:
    """Newest first. ``next_cursor`` (opaque) continues the listing exactly where it stopped, even if new mail arrives.

    Filters are structured only: there is deliberately no free-text search (a search term in a URL reaches access logs).
    """
    filters = EmailFilters(
        categories=tuple(c.value for c in category or ()), classified=classified,
        classifiers=tuple(c.value for c in classifier or ()), statuses=tuple(s.value for s in status or ()),
        direction=direction.value if direction else None, has_attachments=has_attachments,
        application_id=application_id, linked=linked, received_after=received_after, received_before=received_before,
    )
    try:
        rows, next_cursor = email_service.list_emails(db, filters, limit=limit, cursor=cursor)
    except InvalidCursorError:
        raise HTTPException(status_code=422, detail="invalid_cursor") from None
    return EmailPage(items=[EmailListItem.from_email(e) for e in rows], next_cursor=next_cursor)


@router.get("/thread/{thread_id}", response_model=EmailThread)
def get_thread(thread_id: ThreadId, db: DbSession) -> EmailThread:
    """The messages of one Gmail thread, oldest first (at most 200). 404 when none is available."""
    rows, has_more = email_service.get_thread(db, thread_id)
    return EmailThread(thread_id=thread_id, items=[EmailListItem.from_email(e) for e in rows], has_more=has_more)


@router.get("/{email_id}", response_model=EmailDetail)
def get_email(email_id: uuid.UUID, db: DbSession) -> EmailDetail:
    """One message with its stored text (at most 4000 characters) and the explanation of its category."""
    return EmailDetail.from_email(email_service.get_email(db, email_id))


@router.patch("/{email_id}", response_model=EmailDetail)
def patch_email(email_id: uuid.UUID, body: EmailPatch, db: DbSession) -> EmailDetail:
    """Correct the category (a durable, manual classification) and/or set the local reading state.

    Local only: Gmail is not told. 404 for an unknown message or one deleted in Gmail. 503 ``database_busy`` when the
    database stayed locked (retry).
    """
    try:
        email = email_service.update_email(
            db, email_id, category=body.category.value if body.category else None,
            status=body.status.value if body.status else None)
    except OperationalError:  # e.g. "database is locked": nothing was written; never log the statement
        raise HTTPException(status_code=503, detail="database_busy", headers={"Retry-After": "2"}) from None
    return EmailDetail.from_email(email)
