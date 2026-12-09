import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from app.core.config import get_settings

BACKEND = Path(__file__).resolve().parent.parent


@pytest.fixture()
def alembic_cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    db = tmp_path / "migrate.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db}")
    get_settings.cache_clear()
    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "alembic"))
    cfg.attributes["db_path"] = db
    yield cfg
    get_settings.cache_clear()


def _insert_job(db: Path, jid: str, url: str | None) -> None:
    con = sqlite3.connect(db)
    try:
        con.execute(
            "INSERT INTO jobs (id, title, company, source, source_url, status, is_favorite,"
            " created_at, updated_at) VALUES (?, 't', 'c', 'manual', ?, 'new', 0,"
            " '2026-01-01 10:00:00.000000', '2026-01-01 10:00:00.000000')",
            (jid, url),
        )
        con.commit()
    finally:
        con.close()


def test_fresh_upgrade_allows_null_urls_but_unique_urls(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, "head")
    db: Path = alembic_cfg.attributes["db_path"]
    _insert_job(db, "a" * 32, None)
    _insert_job(db, "b" * 32, None)
    _insert_job(db, "c" * 32, "https://example.com/x")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_job(db, "d" * 32, "https://example.com/x")


def test_upgrade_from_0001_keeps_data_and_downgrade_is_safe(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, "0001")
    db: Path = alembic_cfg.attributes["db_path"]
    _insert_job(db, "a" * 32, "https://example.com/old")
    command.upgrade(alembic_cfg, "head")
    _insert_job(db, "b" * 32, None)
    command.downgrade(alembic_cfg, "0001")
    con = sqlite3.connect(db)
    urls = {r[0] for r in con.execute("SELECT source_url FROM jobs")}
    con.close()
    assert "https://example.com/old" in urls
    assert any(u.startswith("manual:") for u in urls)


def _insert_provider_job(db: Path, jid: str, source: str, external_id: str | None) -> None:
    con = sqlite3.connect(db)
    try:  # always close, even when the INSERT violates a constraint
        con.execute(
            "INSERT INTO jobs (id, title, company, source, external_id, status, is_favorite,"
            " created_at, updated_at) VALUES (?, 't', 'c', ?, ?, 'new', 0,"
            " '2026-01-01 10:00:00.000000', '2026-01-01 10:00:00.000000')",
            (jid, source, external_id),
        )
        con.commit()
    finally:
        con.close()


def test_0003_adds_provider_identity_and_collection_runs(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, "0002")
    db: Path = alembic_cfg.attributes["db_path"]
    _insert_job(db, "a" * 32, None)  # pre-existing row (schema 0002) survives
    command.upgrade(alembic_cfg, "head")

    _insert_provider_job(db, "b" * 32, "manual", None)  # NULL external_id never collides
    _insert_provider_job(db, "c" * 32, "remotive", "1")
    _insert_provider_job(db, "d" * 32, "other", "1")  # same id, different provider: fine
    with pytest.raises(sqlite3.IntegrityError):
        _insert_provider_job(db, "e" * 32, "remotive", "1")

    con = sqlite3.connect(db)
    assert con.execute("SELECT count(*) FROM jobs").fetchone()[0] == 4
    cols = {r[1] for r in con.execute("PRAGMA table_info(collection_runs)")}
    assert {"source", "status", "started_at", "finished_at", "jobs_found", "jobs_created",
            "jobs_updated", "jobs_skipped", "error_message"} <= cols
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("INSERT INTO collection_runs (id, source, status, jobs_found, jobs_created,"
                    " jobs_updated, jobs_skipped, created_at) VALUES ('x','s','bogus',0,0,0,0,'2026-01-01')")
    con.close()

    command.downgrade(alembic_cfg, "0002")
    con = sqlite3.connect(db)
    assert con.execute("SELECT count(*) FROM jobs").fetchone()[0] == 4
    assert not {r[1] for r in con.execute("PRAGMA table_info(jobs)")} & {"external_id", "published_at"}
    con.close()


def test_0004_adds_scoring_columns_and_keeps_existing_scores(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, "0003")
    db: Path = alembic_cfg.attributes["db_path"]
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO jobs (id, title, company, source, score, score_reason, status, is_favorite,"
        " created_at, updated_at) VALUES ('a', 't', 'c', 'manual', 77, 'mine', 'applied', 1,"
        " '2026-01-01 10:00:00.000000', '2026-01-01 10:00:00.000000')"
    )
    con.commit()
    con.close()

    command.upgrade(alembic_cfg, "head")
    con = sqlite3.connect(db)
    cols = {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
    assert {"scoring_details", "scoring_provider", "scored_at"} <= cols
    row = con.execute("SELECT score, score_reason, status, is_favorite, scored_at, scoring_provider"
                      " FROM jobs WHERE id='a'").fetchone()
    assert row == (77, "mine", "applied", 1, None, None)  # user data untouched; recognised as manual
    con.close()

    command.downgrade(alembic_cfg, "0003")
    con = sqlite3.connect(db)
    assert "scored_at" not in {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
    assert con.execute("SELECT score, is_favorite FROM jobs WHERE id='a'").fetchone() == (77, 1)
    con.close()
