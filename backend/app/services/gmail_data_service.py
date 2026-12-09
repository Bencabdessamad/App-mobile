"""Local Gmail data lifecycle: disconnect purge and tombstones.

This module only touches the local database. It makes **no Google call** and never deletes
anything in Gmail: drafts already created in the user's Gmail stay there, and revoking the
OAuth grant is the job of the (future) disconnect flow, which then calls the purge below.

Physical erasure limits (SQLite): the purge deletes rows in one transaction, then
``reclaim_space`` runs ``VACUUM`` (outside any transaction) so freed pages are rewritten, and
checkpoints/truncates the WAL when the database uses it. That removes the text from the live
database file and WAL, but it cannot reach: filesystem snapshots, backups or copies of
``app.db``, the rollback journal pre-images already freed by the filesystem, SSD wear-levelling
or journaling remnants, or swap. Keep ``data/`` on an encrypted disk for stronger guarantees.
"""
import logging
from dataclasses import dataclass

from sqlalchemy import Engine, delete, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models import Email, EmailDraft, GmailAccount, GmailSyncRun
from app.models.base import utcnow
from app.models.email import TOMBSTONE_WIPED_NULL

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PurgeReport:
    """Number of rows removed per table. Contains no content."""

    gmail_accounts: int = 0
    gmail_sync_runs: int = 0
    emails: int = 0
    email_drafts: int = 0


@dataclass(frozen=True)
class SpaceReclaimReport:
    vacuumed: bool
    journal_mode: str | None = None
    wal_truncated: bool = False
    error: str | None = None  # exception class name only, never a message


def purge_gmail_data(db: Session) -> PurgeReport:
    """Delete every Gmail-derived row in ONE transaction; jobs and applications are untouched.

    Idempotent (an empty database yields an all-zero report). On any error the whole purge is
    rolled back. Call ``reclaim_space`` afterwards, once the commit has happened.
    """
    try:
        counts = {
            model.__tablename__: db.scalar(select(func.count()).select_from(model)) or 0
            for model in (GmailAccount, GmailSyncRun, Email, EmailDraft)
        }
        # Children first, although the FK CASCADE would also do it.
        db.execute(delete(EmailDraft))
        db.execute(delete(Email))
        db.execute(delete(GmailSyncRun))
        db.execute(delete(GmailAccount))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return PurgeReport(**counts)


def reclaim_space(engine: Engine) -> SpaceReclaimReport:
    """VACUUM (never inside a transaction) and truncate the WAL. Call after ``purge_gmail_data``.

    Never raises: the purge is already committed, a failure here (e.g. a concurrent reader
    holding the database) only leaves freed pages un-rewritten, and is reported to the caller.
    """
    if engine.dialect.name != "sqlite":
        return SpaceReclaimReport(vacuumed=False, error="unsupported_dialect")
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            mode = str(conn.exec_driver_sql("PRAGMA journal_mode").scalar() or "").lower()
            conn.exec_driver_sql("VACUUM")
            truncated = False
            if mode == "wal":
                row = conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                truncated = bool(row) and row[0] == 0  # 0 = not blocked by another connection
        return SpaceReclaimReport(vacuumed=True, journal_mode=mode, wal_truncated=truncated)
    except SQLAlchemyError as exc:
        logger.warning("VACUUM after Gmail purge failed: %s", type(exc).__name__)
        return SpaceReclaimReport(vacuumed=False, error=type(exc).__name__)


def tombstone_email(db: Session, email: Email) -> Email:
    """Reduce an e-mail deleted in Gmail to a tombstone (identity + chronology only).

    Wipes personal content and every derived datum (preview, sender, subject, recipients,
    classification, extracted fields...). Keeps ``gmail_message_id``, ``thread_id``,
    ``received_at``, ``direction``, ``status`` and the application link so the history stays
    coherent. Local drafts of that e-mail are removed; drafts already created in Gmail are not
    touched (no Google call). The ``ck_emails_tombstone_is_wiped`` CHECK enforces this wipe.
    Does not commit.
    """
    db.execute(delete(EmailDraft).where(EmailDraft.email_id == email.id))
    db.expire(email, ["drafts"])
    email.sender = ""
    email.subject = ""
    email.has_attachments = False
    for column in TOMBSTONE_WIPED_NULL:
        setattr(email, column, None)
    email.gmail_deleted_at = utcnow()
    db.flush()
    return email
