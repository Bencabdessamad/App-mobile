"""Read and review the stored Gmail messages (J5a). Local database only: no Google call, no Gmail write.

* Tombstones (``gmail_deleted_at IS NOT NULL``) are never returned nor modified: to this module they do not exist.
* Lists are paginated with a stable keyset cursor ``(received_at, id)``, newest first, so a synchronisation inserting
  messages while the client pages never produces a duplicate or a gap in what was already seen.
* A manual correction is written as one conditional UPDATE and is durable: the classifier (J4) only ever writes rows
  that have no category and are not ``manual``, and the synchronisation only touches Gmail-owned fields.
* Nothing here logs, caches or returns anything but the fields of the schemas; no text search exists on purpose (a
  search term in a URL would end up in access logs).
"""
import base64
import binascii
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError
from app.models import Email
from app.models.base import utcnow
from app.models.enums import EmailClassifier

LIST_PREVIEW_CHARS = 200
DETAIL_BODY_CHARS = 4000
DEFAULT_PAGE = 25
MAX_PAGE = 100
MAX_THREAD = 200
MANUAL_EXPLANATION = "Category set manually by the user."
MAX_CURSOR_CHARS = 200


class InvalidCursorError(ValueError):
    """The pagination cursor is malformed. Carries no detail on purpose."""


def truncate(value: str | None, limit: int) -> str | None:
    """At most ``limit`` characters in total (the ellipsis included)."""
    if value is None or len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


def list_preview(value: str | None) -> str | None:
    """One line of at most ``LIST_PREVIEW_CHARS`` characters."""
    return truncate(" ".join(value.split()), LIST_PREVIEW_CHARS) if value else value


def detail_body(value: str | None) -> str | None:
    return truncate(value, DETAIL_BODY_CHARS)


# ------------------------------------------------------------------------------------------------------- cursor
def encode_cursor(received_at: datetime, email_id: uuid.UUID) -> str:
    raw = json.dumps({"r": received_at.astimezone(UTC).isoformat(), "i": str(email_id)}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        if not cursor or len(cursor) > MAX_CURSOR_CHARS:
            raise ValueError
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != {"r", "i"}:
            raise ValueError
        received_at = datetime.fromisoformat(data["r"])
        if received_at.tzinfo is None:
            raise ValueError
        return received_at.astimezone(UTC), uuid.UUID(data["i"])
    except (ValueError, TypeError, binascii.Error, UnicodeDecodeError):
        raise InvalidCursorError from None


# ------------------------------------------------------------------------------------------------------ filters
@dataclass(frozen=True)
class EmailFilters:
    categories: tuple[str, ...] = ()
    classified: bool | None = None  # True: has a category; False: none yet
    classifiers: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()
    direction: str | None = None
    has_attachments: bool | None = None
    application_id: uuid.UUID | None = None
    linked: bool | None = None  # True: attached to an application
    received_after: datetime | None = None  # inclusive
    received_before: datetime | None = None  # exclusive


def _conditions(filters: EmailFilters) -> list[object]:
    conditions: list[object] = [Email.gmail_deleted_at.is_(None)]
    if filters.categories:
        conditions.append(Email.category.in_(filters.categories))
    if filters.classified is not None:
        conditions.append(Email.category.is_not(None) if filters.classified else Email.category.is_(None))
    if filters.classifiers:
        conditions.append(Email.classifier.in_(filters.classifiers))
    if filters.statuses:
        conditions.append(Email.status.in_(filters.statuses))
    if filters.direction is not None:
        conditions.append(Email.direction == filters.direction)
    if filters.has_attachments is not None:
        conditions.append(Email.has_attachments.is_(filters.has_attachments))
    if filters.application_id is not None:
        conditions.append(Email.application_id == filters.application_id)
    if filters.linked is not None:
        conditions.append(Email.application_id.is_not(None) if filters.linked else Email.application_id.is_(None))
    if filters.received_after is not None:
        conditions.append(Email.received_at >= filters.received_after)
    if filters.received_before is not None:
        conditions.append(Email.received_at < filters.received_before)
    return conditions


# --------------------------------------------------------------------------------------------------------- reads
def list_emails(db: Session, filters: EmailFilters, *, limit: int = DEFAULT_PAGE,
                cursor: str | None = None) -> tuple[list[Email], str | None]:
    """One page, newest first, and the cursor of the next page (None on the last one)."""
    limit = max(1, min(int(limit), MAX_PAGE))
    conditions = _conditions(filters)
    if cursor is not None:
        received_at, email_id = decode_cursor(cursor)
        conditions.append(or_(Email.received_at < received_at,
                              and_(Email.received_at == received_at, Email.id < email_id)))
    rows = list(db.scalars(select(Email).where(*conditions)
                           .order_by(Email.received_at.desc(), Email.id.desc()).limit(limit + 1)))
    if len(rows) <= limit:
        return rows, None
    page = rows[:limit]
    return page, encode_cursor(page[-1].received_at, page[-1].id)


def get_email(db: Session, email_id: uuid.UUID) -> Email:
    email = db.scalar(select(Email).where(Email.id == email_id, Email.gmail_deleted_at.is_(None)))
    if email is None:
        raise NotFoundError("Email", email_id)
    return email


def get_thread(db: Session, thread_id: str, *, limit: int = MAX_THREAD) -> tuple[list[Email], bool]:
    """The messages of a thread, oldest first, and whether more exist than ``limit``."""
    limit = max(1, min(int(limit), MAX_THREAD))
    rows = list(db.scalars(select(Email).where(Email.thread_id == thread_id, Email.gmail_deleted_at.is_(None))
                           .order_by(Email.received_at, Email.id).limit(limit + 1)))
    if not rows:
        raise NotFoundError("Thread", thread_id)
    return rows[:limit], len(rows) > limit


# ------------------------------------------------------------------------------------------------------ review
def update_email(db: Session, email_id: uuid.UUID, *, category: str | None = None, status: str | None = None) -> Email:
    """Apply the user's correction. ``category`` -> a durable manual classification; ``status`` -> a local state.

    One conditional UPDATE (the row must still exist and not be a tombstone): a message deleted in Gmail meanwhile
    answers 404 and is not written. A repeated identical call is harmless. Local only: Gmail is never told.
    """
    values: dict[str, object] = {}
    if category is not None:
        values.update(category=category, category_confidence=1.0, classifier=EmailClassifier.MANUAL.value,
                      category_explanation=MANUAL_EXPLANATION, category_indicators=[], classified_at=utcnow())
    if status is not None:
        values["status"] = status
    if not values:
        raise ValueError("nothing to update")
    try:
        written = db.execute(update(Email).where(Email.id == email_id, Email.gmail_deleted_at.is_(None))
                             .values(**values).execution_options(synchronize_session=False)).rowcount
        if written != 1:
            db.rollback()
            raise NotFoundError("Email", email_id)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    db.expire_all()
    return get_email(db, email_id)
