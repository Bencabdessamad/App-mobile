"""Persistence of the e-mail classification (J4): stored fields only, no Gmail access.

* A message is *eligible* while it has no category, is not a Gmail tombstone and is not marked ``manual``. Anything that
  already has a category (``rules`` or ``manual``) is never rewritten, by the synchronisation or by a batch.
* Writing a result is a conditional UPDATE on that very eligibility: if the row was classified, reviewed by the user or
  deleted in Gmail in the meantime, nothing is written.
"""
import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Select, and_, func, or_, select, update
from sqlalchemy.orm import Session

from app.models import Email
from app.models.base import utcnow
from app.models.enums import EmailClassifier

from .email_classifier import CATEGORIES, Classification, classify

logger = logging.getLogger(__name__)

MAX_BATCH = 500
DEFAULT_BATCH = 100


def eligible_condition():
    return and_(
        Email.category.is_(None),
        Email.gmail_deleted_at.is_(None),
        or_(Email.classifier.is_(None), Email.classifier != EmailClassifier.MANUAL.value),
    )


def eligible_ids(limit: int) -> Select:
    return select(Email.id).where(eligible_condition()).order_by(Email.received_at.desc(), Email.id).limit(limit)


def classify_email(email: Email) -> Classification:
    return classify(sender=email.sender, sender_name=email.sender_name, subject=email.subject,
                    body=email.body_preview, direction=email.direction)


def _fields(result: Classification, now: datetime) -> dict[str, object]:
    return {
        "category": result.category, "category_confidence": result.confidence,
        "classifier": EmailClassifier.RULES.value, "category_explanation": result.explanation[:500],
        "category_indicators": list(result.indicators), "classified_at": now,
    }


def classify_in_place(email: Email, now: datetime) -> bool:
    """Classify an already loaded row inside the caller's transaction (the synchronisation). Never raises.

    Returns whether a classification was written. An unexpected failure leaves the row unclassified: the batch
    endpoint will pick it up later.
    """
    if email.category is not None or email.gmail_deleted_at is not None \
            or email.classifier == EmailClassifier.MANUAL.value:
        return False
    try:
        result = classify_email(email)
    except Exception as exc:  # noqa: BLE001 - classification must never make a synchronisation fail
        logger.error("email classification failed (%s)", type(exc).__name__)
        return False
    for name, value in _fields(result, now).items():
        setattr(email, name, value)
    return True


@dataclass
class BatchResult:
    processed: int
    classified: dict[str, int]
    skipped: int  # selected but no longer eligible when written (classified / reviewed / deleted meanwhile)
    remaining: int


def pending_count(db: Session) -> int:
    return db.execute(select(func.count()).select_from(Email).where(eligible_condition())).scalar_one()


def classify_pending(db: Session, limit: int = DEFAULT_BATCH) -> BatchResult:
    """Classify at most ``limit`` eligible messages (newest first) in one transaction."""
    limit = max(1, min(int(limit), MAX_BATCH))
    now = utcnow()
    counts = dict.fromkeys(CATEGORIES, 0)
    processed = skipped = 0
    rows = db.execute(select(Email).where(Email.id.in_(eligible_ids(limit)))
                      .order_by(Email.received_at.desc(), Email.id)).scalars().all()
    for email in rows:
        processed += 1
        try:
            result = classify_email(email)
        except Exception as exc:  # noqa: BLE001
            logger.error("email classification failed (%s)", type(exc).__name__)
            skipped += 1
            continue
        written = db.execute(
            update(Email).where(Email.id == email.id, eligible_condition()).values(**_fields(result, now))
            .execution_options(synchronize_session=False)
        ).rowcount
        if written == 1:
            counts[result.category] += 1
        else:
            skipped += 1
    db.commit()
    return BatchResult(processed, counts, skipped, pending_count(db))
