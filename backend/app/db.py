import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from .config import get_settings
from .models import EmailMessage, EmailOut, Job, JobOut

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT NOT NULL,
    company TEXT NOT NULL,
    location TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL DEFAULT '',
    UNIQUE (source, external_id)
);
CREATE TABLE IF NOT EXISTS emails (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    gmail_id TEXT NOT NULL UNIQUE,
    sender TEXT NOT NULL,
    subject TEXT NOT NULL,
    snippet TEXT NOT NULL,
    received_at TEXT NOT NULL,
    category TEXT NOT NULL
);
"""


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    path = get_settings().db_path
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


def save_jobs(jobs: list[Job]) -> int:
    """Insert new jobs, ignoring duplicates. Returns the number of new rows."""
    inserted = 0
    with connect() as conn:
        for j in jobs:
            cur = conn.execute(
                "INSERT OR IGNORE INTO jobs (source, external_id, title, company, location,"
                " url, description, published_at) VALUES (?,?,?,?,?,?,?,?)",
                (j.source, j.external_id, j.title, j.company, j.location, j.url,
                 j.description, j.published_at),
            )
            inserted += cur.rowcount
    return inserted


def list_jobs(limit: int = 50) -> list[JobOut]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [JobOut(**dict(r)) for r in rows]


def get_job(job_id: int) -> JobOut | None:
    with connect() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return JobOut(**dict(row)) if row else None


def save_emails(emails: list[EmailMessage]) -> int:
    inserted = 0
    with connect() as conn:
        for e in emails:
            cur = conn.execute(
                "INSERT OR IGNORE INTO emails (gmail_id, sender, subject, snippet, received_at,"
                " category) VALUES (?,?,?,?,?,?)",
                (e.gmail_id, e.sender, e.subject, e.snippet, e.received_at, e.category),
            )
            inserted += cur.rowcount
    return inserted


def list_emails(limit: int = 50) -> list[EmailOut]:
    with connect() as conn:
        rows = conn.execute("SELECT * FROM emails ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [EmailOut(**dict(r)) for r in rows]
