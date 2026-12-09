"""J1: disconnect purge keeps jobs/applications, is atomic and idempotent; VACUUM/WAL behaviour."""
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, event, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import create_db_engine
from app.models import (
    Application,
    Base,
    CollectionRun,
    Email,
    EmailDraft,
    GmailAccount,
    GmailSyncRun,
    Job,
)
from app.services.gmail_data_service import PurgeReport, purge_gmail_data, reclaim_space

NOW = datetime(2026, 5, 1, 9, 30, tzinfo=UTC)
SECRET_TEXT = "ZZ-UNIQUE-PREVIEW-TEXT-ZZ"


def seed(db: Session, preview: str = SECRET_TEXT) -> dict[str, Any]:
    job = Job(title="Backend dev", company="Acme", source_url="https://x.io/1", score=77,
              score_reason="mine", is_favorite=True, status="applied")
    app_ = Application(status="applied", cover_letter="my letter", applied_at=NOW)
    job.applications.append(app_)
    db.add_all([job, CollectionRun(source="remotive", status="completed")])
    db.commit()
    db.add(GmailAccount(google_email="me@example.com", refresh_token_encrypted="v1.AAAA.BBBB",
                        granted_scopes=["https://www.googleapis.com/auth/gmail.readonly"],
                        history_id="999"))
    db.add(GmailSyncRun(mode="full", trigger="manual", status="completed"))
    emails = [
        Email(gmail_message_id=f"m{i}", sender="hr@corp.io", subject=f"subj {i}", body_preview=preview,
              received_at=NOW, application_id=app_.id if i == 0 else None,
              match_status="confirmed" if i == 0 else "unmatched")
        for i in range(3)
    ]
    db.add_all(emails)
    db.commit()
    db.add_all([
        EmailDraft(email_id=emails[0].id, to_address="hr@corp.io", subject="Re", body=preview),
        EmailDraft(email_id=emails[0].id, to_address="hr@corp.io", subject="Re2", body="b",
                   status="created_in_gmail", gmail_draft_id="r1", confirmed_at=NOW),
    ])
    db.commit()
    return {"job_id": job.id, "app_id": app_.id}


def snapshot(db: Session, table: str) -> list[tuple[Any, ...]]:
    return sorted(tuple(r) for r in db.execute(text(f"SELECT * FROM {table} ORDER BY id")))


def counts(db: Session) -> dict[str, int]:
    return {t: db.execute(text(f"SELECT count(*) FROM {t}")).scalar_one()
            for t in ("gmail_accounts", "gmail_sync_runs", "emails", "email_drafts",
                      "jobs", "applications", "collection_runs")}


def test_purge_removes_gmail_data_and_keeps_jobs_and_applications(db: Session) -> None:
    seed(db)
    before = {t: snapshot(db, t) for t in ("jobs", "applications", "collection_runs")}
    report = purge_gmail_data(db)
    assert report == PurgeReport(gmail_accounts=1, gmail_sync_runs=1, emails=3, email_drafts=2)
    c = counts(db)
    assert (c["gmail_accounts"], c["gmail_sync_runs"], c["emails"], c["email_drafts"]) == (0, 0, 0, 0)
    assert (c["jobs"], c["applications"], c["collection_runs"]) == (1, 1, 1)
    assert {t: snapshot(db, t) for t in before} == before  # byte-for-byte identical rows
    job = db.scalars(select(Job)).one()
    assert (job.score, job.is_favorite, job.status) == (77, True, "applied")


def test_purge_is_idempotent_and_safe_on_an_empty_database(db: Session) -> None:
    assert purge_gmail_data(db) == PurgeReport()
    seed(db)
    purge_gmail_data(db)
    assert purge_gmail_data(db) == PurgeReport()
    assert counts(db)["jobs"] == 1


def test_purge_is_atomic(engine: Engine, db: Session) -> None:
    """A failure after the first DELETEs rolls everything back: nothing is half-purged."""
    seed(db)
    before = counts(db)

    @event.listens_for(engine, "before_cursor_execute")
    def boom(conn: Any, cursor: Any, statement: str, *a: Any) -> None:
        if statement.startswith("DELETE FROM gmail_accounts"):
            raise RuntimeError("simulated crash mid-purge")

    try:
        with pytest.raises(Exception, match="simulated crash"):
            purge_gmail_data(db)
    finally:
        event.remove(engine, "before_cursor_execute", boom)
    assert counts(db) == before
    purge_gmail_data(db)  # and a retry then succeeds
    assert counts(db)["emails"] == 0


def test_purge_is_not_a_google_call_and_leaves_gmail_drafts_alone(db: Session) -> None:
    """Network is blocked by the autouse fixture: reaching Google would raise AssertionError."""
    seed(db)
    purge_gmail_data(db)  # only passes without any HTTP access


# ---------------------------------------------------------------- physical erasure (file DB)

def file_engine(path: Path, wal: bool) -> Engine:
    eng = create_db_engine(f"sqlite:///{path}")
    if wal:
        with eng.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
            assert c.exec_driver_sql("PRAGMA journal_mode=WAL").scalar() == "wal"
    Base.metadata.create_all(eng)
    return eng


def all_bytes(path: Path) -> bytes:
    return b"".join(p.read_bytes() for p in path.parent.glob(path.name + "*") if p.is_file())


@pytest.mark.parametrize("wal", [False, True])
def test_vacuum_removes_deleted_text_from_the_files(tmp_path: Path, wal: bool) -> None:
    path = tmp_path / "app.db"
    eng = file_engine(path, wal)
    db = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)()
    seed(db, preview=SECRET_TEXT * 40)
    db.close()
    assert SECRET_TEXT.encode() in all_bytes(path)  # sanity: really on disk (db or WAL)

    db = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)()
    purge_gmail_data(db)
    db.close()
    # Before VACUUM, deleted text typically still lives in free pages / the WAL.
    report = reclaim_space(eng)
    assert report.vacuumed and report.error is None
    assert report.journal_mode == ("wal" if wal else "delete")
    assert report.wal_truncated is wal
    assert SECRET_TEXT.encode() not in all_bytes(path)
    if wal:
        wal_file = Path(str(path) + "-wal")
        assert not wal_file.exists() or wal_file.stat().st_size == 0
    # jobs survived the whole procedure
    with eng.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM jobs")).scalar_one() == 1
        assert conn.execute(text("PRAGMA integrity_check")).scalar_one() == "ok"
    eng.dispose()


def test_without_vacuum_the_text_can_remain_which_is_why_it_exists(tmp_path: Path) -> None:
    path = tmp_path / "app.db"
    eng = file_engine(path, wal=False)
    db = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False)()
    seed(db, preview=SECRET_TEXT * 40)
    purge_gmail_data(db)
    db.close()
    assert SECRET_TEXT.encode() in all_bytes(path)  # rows are gone, bytes are not (documented limit)
    reclaim_space(eng)
    assert SECRET_TEXT.encode() not in all_bytes(path)
    eng.dispose()


def test_vacuum_runs_outside_a_transaction(tmp_path: Path) -> None:
    """VACUUM inside a transaction fails in SQLite; reclaim_space must succeed and report it."""
    eng = file_engine(tmp_path / "app.db", wal=False)
    statements: list[str] = []

    @event.listens_for(eng, "before_cursor_execute")
    def spy(conn: Any, cursor: Any, statement: str, *a: Any) -> None:
        statements.append(statement)

    assert reclaim_space(eng).vacuumed
    assert "VACUUM" in statements
    eng.dispose()
    con = sqlite3.connect(tmp_path / "app.db", isolation_level=None)
    con.execute("BEGIN")
    con.execute("INSERT INTO collection_runs (id, source, status, jobs_found, jobs_created,"
                " jobs_updated, jobs_skipped, created_at) VALUES ('x','s','pending',0,0,0,0,'2026-01-01')")
    with pytest.raises(sqlite3.OperationalError, match="within a transaction"):
        con.execute("VACUUM")  # proves the constraint reclaim_space has to respect
    con.close()


def test_reclaim_space_never_raises_when_the_database_is_busy(tmp_path: Path) -> None:
    eng = file_engine(tmp_path / "app.db", wal=False)
    blocker = sqlite3.connect(tmp_path / "app.db", isolation_level=None)
    blocker.execute("BEGIN EXCLUSIVE")  # another connection holds the database
    other = create_db_engine(f"sqlite:///{tmp_path / 'app.db'}", connect_args={"timeout": 0.1})
    report = reclaim_space(other)
    other.dispose()
    blocker.execute("ROLLBACK")
    blocker.close()
    assert report.vacuumed is False and report.error  # reported, not raised, class name only
    eng.dispose()


def test_reclaim_space_on_non_sqlite_is_a_noop() -> None:
    class Fake:
        class dialect:
            name = "postgresql"

    assert reclaim_space(Fake()).vacuumed is False  # type: ignore[arg-type]
