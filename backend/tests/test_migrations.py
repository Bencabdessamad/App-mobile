import sqlite3
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect

from app.core.config import get_settings
from app.models import Base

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


# ------------------------------------------------------------------ 0005: Gmail data model (J1)

GMAIL_TABLES = {"gmail_accounts", "gmail_sync_runs", "email_drafts"}
NEW_EMAIL_COLUMNS = {
    "history_id", "rfc_message_id", "in_reply_to", "references_header", "gmail_deleted_at",
    "sender_name", "reply_to", "recipients", "direction", "label_ids", "has_attachments",
    "attachments", "synced_at", "category", "category_confidence", "classifier", "interview_at",
    "extracted", "suggested_application_status", "security_flags", "application_id",
    "match_status", "match_confidence", "match_reason",
}
HISTORICAL_TABLES = ("jobs", "applications", "collection_runs", "emails")
T = "'2026-01-01 10:00:00.000000'"


def _schema(db: Path, *, ordered: bool = True) -> dict[str, dict]:
    """Normalised structural description of every table (columns, indexes, uniques, FKs, CHECKs)."""
    eng = create_engine(f"sqlite:///{db}")
    insp = inspect(eng)
    out: dict[str, dict] = {}
    for t in sorted(insp.get_table_names()):
        if t == "alembic_version":
            continue
        cols = [(c["name"], str(c["type"]), c["nullable"], str(c["default"])) for c in insp.get_columns(t)]
        out[t] = {
            "columns": sorted(cols) if not ordered else cols,
            "indexes": sorted((i["name"], tuple(i["column_names"]), bool(i["unique"]))
                              for i in insp.get_indexes(t)),
            "uniques": sorted((u["name"], tuple(u["column_names"])) for u in insp.get_unique_constraints(t)),
            "fks": sorted((f["name"], tuple(f["constrained_columns"]), f["referred_table"],
                           f["options"].get("ondelete")) for f in insp.get_foreign_keys(t)),
            "checks": sorted((c["name"], " ".join(c["sqltext"].split()))
                             for c in insp.get_check_constraints(t)),
            "pk": insp.get_pk_constraint(t)["constrained_columns"],
        }
    eng.dispose()
    return out


def _seed_0004(db: Path) -> None:
    """Representative pre-Gmail data: jobs (scored, favourite), applications, runs, base e-mails."""
    con = sqlite3.connect(db)
    con.executescript(f"""
    INSERT INTO jobs (id, title, company, source, source_url, score, score_reason, status, is_favorite,
                      scoring_details, scoring_provider, created_at, updated_at)
      VALUES ('j1','Dev','Acme','manual','https://x.io/1',88,'mine','applied',1,'{{"v": 2}}','rules',{T},{T}),
             ('j2','Ops','Beta','remotive',NULL,NULL,NULL,'new',0,NULL,NULL,{T},{T});
    INSERT INTO applications (id, job_id, cover_letter, status, applied_at, created_at)
      VALUES ('a1','j1','my letter','applied',{T},{T});
    INSERT INTO collection_runs (id, source, status, jobs_found, jobs_created, jobs_updated,
                                 jobs_skipped, details, created_at)
      VALUES ('c1','remotive','completed',5,3,1,1,'{{"remotive": {{"found": 5}}}}',{T});
    INSERT INTO emails (id, gmail_message_id, thread_id, sender, subject, body_preview, received_at,
                        status, created_at)
      VALUES ('e1','gm1','t1','hr@corp.io','Hello','preview one',{T},'read',{T}),
             ('e2','gm2',NULL,'x@y.z','',NULL,{T},'unread',{T});
    """)
    con.commit()
    con.close()


def _rows(db: Path, table: str, columns: str = "*") -> list[tuple]:
    con = sqlite3.connect(db)
    try:
        return sorted(con.execute(f"SELECT {columns} FROM {table} ORDER BY id").fetchall())
    finally:
        con.close()


def test_0005_fresh_upgrade_creates_gmail_schema(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, "head")
    db: Path = alembic_cfg.attributes["db_path"]
    schema = _schema(db)
    assert GMAIL_TABLES <= set(schema)
    assert NEW_EMAIL_COLUMNS <= {c[0] for c in schema["emails"]["columns"]}
    assert ("uq_emails_gmail_message_id", ("gmail_message_id",)) in schema["emails"]["uniques"]
    assert ("fk_emails_application_id_applications", ("application_id",), "applications", "SET NULL") \
        in schema["emails"]["fks"]
    assert ("fk_email_drafts_email_id_emails", ("email_id",), "emails", "CASCADE") \
        in schema["email_drafts"]["fks"]
    assert schema["gmail_accounts"]["fks"] == [] and schema["gmail_sync_runs"]["fks"] == []
    assert ("uq_gmail_accounts_slot", ("slot",)) in schema["gmail_accounts"]["uniques"]
    assert ("uq_email_drafts_gmail_draft_id", ("gmail_draft_id",)) in schema["email_drafts"]["uniques"]
    # no multi-tenant / access-token columns anywhere
    for table, desc in schema.items():
        names = {c[0] for c in desc["columns"]}
        assert not names & {"account_id", "user_id", "access_token", "client_secret"}, table
    # the constraints really are enforced by the migrated database
    con = sqlite3.connect(db)
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("INSERT INTO gmail_accounts (id, slot, google_email, status, refresh_token_encrypted,"
                    " granted_scopes, connected_at, token_updated_at, updated_at, created_at)"
                    f" VALUES ('g','1','a@b.c','connected','1//plain-token','[]',{T},{T},{T},{T})")
    con.close()


def test_0005_models_and_migrated_schema_are_identical(alembic_cfg: Config, tmp_path: Path) -> None:
    """Guards drift between app/models and the hand-written migration, CHECK constraints included."""
    command.upgrade(alembic_cfg, "head")
    migrated = _schema(alembic_cfg.attributes["db_path"], ordered=False)  # ALTERs append columns

    eng = create_engine(f"sqlite:///{tmp_path / 'models.db'}")
    Base.metadata.create_all(eng)
    eng.dispose()
    assert _schema(tmp_path / "models.db", ordered=False) == migrated

    eng = create_engine(f"sqlite:///{alembic_cfg.attributes['db_path']}")
    with eng.connect() as conn:
        diffs = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    eng.dispose()
    assert diffs == []  # what `alembic check` verifies


def test_0005_upgrade_from_0004_preserves_existing_data(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, "0004")
    db: Path = alembic_cfg.attributes["db_path"]
    _seed_0004(db)
    before = {t: _rows(db, t) for t in ("jobs", "applications", "collection_runs")}
    old_cols = "id, gmail_message_id, thread_id, sender, subject, body_preview, received_at, status, created_at"
    before["emails"] = _rows(db, "emails", old_cols)

    command.upgrade(alembic_cfg, "0005")

    for t in ("jobs", "applications", "collection_runs"):
        assert _rows(db, t) == before[t], t  # untouched, value for value
    assert _rows(db, "emails", old_cols) == before["emails"]
    # new columns hold the documented defaults on legacy rows
    con = sqlite3.connect(db)
    rows = con.execute("SELECT direction, match_status, has_attachments, application_id, category,"
                       " recipients, extracted, gmail_deleted_at FROM emails").fetchall()
    con.close()
    assert rows == [("inbound", "unmatched", 0, None, None, None, None, None)] * 2
    assert _schema(db)["emails"]["pk"] == ["id"]


def test_0005_downgrade_restores_exact_0004_schema_and_keeps_historical_rows(alembic_cfg: Config, tmp_path: Path) -> None:
    command.upgrade(alembic_cfg, "0004")
    db: Path = alembic_cfg.attributes["db_path"]
    schema_0004 = _schema(db)
    _seed_0004(db)
    old_cols = "id, gmail_message_id, thread_id, sender, subject, body_preview, received_at, status, created_at"
    before = {t: _rows(db, t) for t in ("jobs", "applications", "collection_runs")}
    before["emails"] = _rows(db, "emails", old_cols)

    command.upgrade(alembic_cfg, "0005")
    con = sqlite3.connect(db)
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(f"""
    UPDATE emails SET application_id='a1', match_status='confirmed', category='interview',
                      extracted='{{"company": "Acme"}}', body_preview='edited after 0005' WHERE id='e1';
    INSERT INTO emails (id, gmail_message_id, sender, subject, received_at, status, created_at)
      VALUES ('e3','gm3','new@x.y','created at 0005',{T},'unread',{T});
    INSERT INTO email_drafts (id, email_id, to_address, subject, body, updated_at, created_at)
      VALUES ('d1','e1','hr@corp.io','Re','b',{T},{T});
    INSERT INTO gmail_accounts (id, google_email, refresh_token_encrypted, granted_scopes, connected_at,
                                token_updated_at, updated_at, created_at)
      VALUES ('g1','me@x.y','v1.AAAA.BBBB','[]',{T},{T},{T},{T});
    INSERT INTO gmail_sync_runs (id, mode, trigger, status, created_at) VALUES ('s1','full','manual','completed',{T});
    """)
    con.commit()
    con.close()

    command.downgrade(alembic_cfg, "0004")

    assert _schema(db) == schema_0004  # structurally identical to the original 0004
    tables = set(_schema(db))
    assert not GMAIL_TABLES & tables
    for t in ("jobs", "applications", "collection_runs"):
        assert _rows(db, t) == before[t], t
    emails = {r[0]: r for r in _rows(db, "emails", old_cols)}
    assert set(emails) == {"e1", "e2", "e3"}  # nothing lost, the mail created at 0005 survives
    assert emails["e2"] == next(r for r in before["emails"] if r[0] == "e2")
    assert emails["e1"][:5] == next(r for r in before["emails"] if r[0] == "e1")[:5]  # identity kept
    assert emails["e1"][5] == "edited after 0005"  # base columns reflect later edits, not reverted
    con = sqlite3.connect(db)
    assert not NEW_EMAIL_COLUMNS & {r[1] for r in con.execute("PRAGMA table_info(emails)")}
    con.close()


def test_0005_up_down_up_roundtrip(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, "0004")
    db: Path = alembic_cfg.attributes["db_path"]
    _seed_0004(db)
    before = {t: _rows(db, t) for t in ("jobs", "applications", "collection_runs")}

    command.upgrade(alembic_cfg, "head")
    schema_head = _schema(db)
    command.downgrade(alembic_cfg, "0004")
    command.upgrade(alembic_cfg, "head")

    assert _schema(db) == schema_head
    assert {t: _rows(db, t) for t in before} == before
    assert len(_rows(db, "emails")) == 2
    con = sqlite3.connect(db)  # and the schema is functional again
    con.execute(f"INSERT INTO gmail_sync_runs (id, mode, trigger, status, created_at) VALUES ('s','full','manual','pending',{T})")
    con.commit()
    con.close()


def test_0005_foreign_keys_behave_in_the_migrated_database(alembic_cfg: Config) -> None:
    command.upgrade(alembic_cfg, "0004")
    db: Path = alembic_cfg.attributes["db_path"]
    _seed_0004(db)
    command.upgrade(alembic_cfg, "head")
    con = sqlite3.connect(db)
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("UPDATE emails SET application_id='a1', match_status='confirmed' WHERE id='e1'")
    con.execute(f"INSERT INTO email_drafts (id, email_id, to_address, subject, body, updated_at, created_at)"
                f" VALUES ('d1','e1','a@b.c','s','b',{T},{T})")
    con.execute("DELETE FROM jobs WHERE id='j1'")  # cascades to applications, then SET NULL on emails
    con.commit()
    assert con.execute("SELECT application_id, match_status FROM emails WHERE id='e1'").fetchone() == (
        None, "confirmed")
    assert con.execute("SELECT count(*) FROM applications").fetchone()[0] == 0
    con.execute("DELETE FROM emails WHERE id='e1'")
    con.commit()
    assert con.execute("SELECT count(*) FROM email_drafts").fetchone()[0] == 0
    con.close()
