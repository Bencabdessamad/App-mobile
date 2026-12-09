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
    con.execute(
        "INSERT INTO jobs (id, title, company, source, source_url, status, is_favorite,"
        " created_at, updated_at) VALUES (?, 't', 'c', 'manual', ?, 'new', 0,"
        " '2026-01-01 10:00:00.000000', '2026-01-01 10:00:00.000000')",
        (jid, url),
    )
    con.commit()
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
