"""0006 (J4): the e-mail taxonomy changes, the rows and the rest of the schema stay."""
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import event
from sqlalchemy.engine import Engine

from alembic import command

from .test_migrations import (  # noqa: F401  (fixture)
    T,
    _schema,
    _seed_0004,
    alembic_cfg,
)

OLD_TO_NEW = {
    "interview": "interview_invitation", "rejection": "rejection", "request_for_information": "recruiter_response",
    "follow_up": "recruiter_response", "application_confirmation": "recruiter_response", "other": "other",
}
J4_COLUMNS = {"category_explanation", "category_indicators", "classified_at"}


def _seed_0005(db: Path) -> None:
    con = sqlite3.connect(db)
    for i, (old, _) in enumerate(OLD_TO_NEW.items()):
        con.execute("INSERT INTO emails (id, gmail_message_id, sender, subject, received_at, status, created_at, category,"
                    " classifier, category_confidence) VALUES (?, ?, 's@x.y', 'subj', " + T + ", 'read', " + T +
                    ", ?, ?, 0.5)", (f"e{i}", f"gm{i}", old, "ai" if i % 2 else "rules"))
    con.execute("INSERT INTO emails (id, gmail_message_id, sender, subject, received_at, status, created_at) "
                "VALUES ('plain', 'gmp', 'p@x.y', 'plain', " + T + ", 'unread', " + T + ")")
    con.commit()
    con.close()


def _columns(db: Path) -> set[str]:
    con = sqlite3.connect(db)
    try:
        return {r[1] for r in con.execute("PRAGMA table_info(emails)")}
    finally:
        con.close()


def test_upgrade_converts_the_previous_categories_and_adds_the_j4_columns(alembic_cfg: Config) -> None:  # noqa: F811
    command.upgrade(alembic_cfg, "0005")
    db: Path = alembic_cfg.attributes["db_path"]
    _seed_0005(db)
    assert not J4_COLUMNS & _columns(db)

    command.upgrade(alembic_cfg, "0006")
    con = sqlite3.connect(db)
    rows = {r[0]: r[1:] for r in con.execute("SELECT id, category, classifier, category_confidence, "
                                              "category_explanation, category_indicators, classified_at FROM emails")}
    assert J4_COLUMNS <= _columns(db)
    for i, (_, new) in enumerate(OLD_TO_NEW.items()):
        assert rows[f"e{i}"][0] == new and rows[f"e{i}"][2] == 0.5 and rows[f"e{i}"][3:] == (None, None, None)
        assert rows[f"e{i}"][1] == ("ai" if i % 2 else "rules")  # who decided is kept
    assert rows["plain"] == (None, None, None, None, None, None)
    assert con.execute("SELECT count(*) FROM emails").fetchone()[0] == len(OLD_TO_NEW) + 1

    # the new CHECKs
    def insert(**cols):
        values = {"id": "x", "gmail_message_id": "gmx", "sender": "a@b.c", "subject": "", "received_at": "2026-01-01 10:00:00.000000",
                  "status": "read", "created_at": "2026-01-01 10:00:00.000000", **cols}
        con.execute(f"INSERT INTO emails ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", list(values.values()))

    insert(category="job_offer", classifier="manual")
    con.execute("DELETE FROM emails WHERE id='x'")
    for bad in ({"category": "interview"}, {"category": "spam"}, {"classifier": "human"},
                {"category_indicators": '{"a": 1}'}):
        with pytest.raises(sqlite3.IntegrityError):
            insert(**bad)
    with pytest.raises(sqlite3.IntegrityError):  # a tombstone must have the J4 columns wiped too
        insert(sender="", gmail_deleted_at="2026-01-01 10:00:00.000000", category_explanation="kept")
    con.close()


def test_downgrade_restores_the_exact_0005_schema_and_keeps_the_rows(alembic_cfg: Config) -> None:  # noqa: F811
    command.upgrade(alembic_cfg, "0005")
    db: Path = alembic_cfg.attributes["db_path"]
    schema_0005 = _schema(db)
    _seed_0005(db)
    command.upgrade(alembic_cfg, "0006")
    con = sqlite3.connect(db)
    con.execute("UPDATE emails SET category='job_offer', classifier='manual', category_explanation='x', "
                "category_indicators='[\"a\"]' WHERE id='e0'")
    con.execute("UPDATE emails SET category='newsletter' WHERE id='e1'")
    con.execute("UPDATE emails SET category='recruiter_response' WHERE id='e2'")
    con.commit()
    con.close()

    command.downgrade(alembic_cfg, "0005")
    assert _schema(db) == schema_0005
    con = sqlite3.connect(db)
    got = dict(con.execute("SELECT id, category FROM emails WHERE id IN ('e0','e1','e2','plain')"))
    assert got == {"e0": "other", "e1": "other", "e2": "follow_up", "plain": None}
    assert con.execute("SELECT classifier FROM emails WHERE id='e0'").fetchone()[0] == "rules"  # manual is unknown to 0005
    assert con.execute("SELECT count(*) FROM emails").fetchone()[0] == len(OLD_TO_NEW) + 1
    con.close()

    command.upgrade(alembic_cfg, "head")  # and it goes back up
    assert J4_COLUMNS <= _columns(db)


def _index_props(db: Path) -> list[tuple]:
    """Every index of ``emails`` and ``email_drafts`` with its real properties: columns, uniqueness, origin (created /
    unique constraint / primary key), partial flag and the CREATE statement (predicate, order). SQLite's automatic index
    names carry a rank that may change when a table is rebuilt, so they are compared by their properties only."""
    con = sqlite3.connect(db)
    try:
        out = []
        for table in ("emails", "email_drafts"):
            for _, name, unique, origin, partial in con.execute(f"PRAGMA index_list({table})").fetchall():
                cols = tuple(r[2] for r in con.execute(f"PRAGMA index_info({name})"))
                sql = con.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone()
                out.append((table, name if origin == "c" else f"<{origin}>", bool(unique), origin, bool(partial), cols,
                            " ".join(sql[0].split()) if sql and sql[0] else None))
        return sorted(out, key=str)
    finally:
        con.close()


@contextmanager
def _foreign_keys_enforced():
    """Make EVERY SQLAlchemy connection enforce foreign keys, including the one Alembic's env.py opens itself.

    ``env.py`` creates its own engine (``engine_from_config``), out of the test's reach, so the only way to have the real
    migration connection enforce foreign keys is a connect listener on the ``Engine`` class. ``seen`` records the value
    of ``PRAGMA foreign_keys`` read back on each connection, so the test can prove the scenario was really exercised.
    """
    seen: list[int] = []

    def on_connect(dbapi_connection, _record):
        dbapi_connection.execute("PRAGMA foreign_keys=ON")
        seen.append(dbapi_connection.execute("PRAGMA foreign_keys").fetchone()[0])

    event.listen(Engine, "connect", on_connect)
    try:
        yield seen
    finally:
        event.remove(Engine, "connect", on_connect)


def _seed_0005_with_a_draft(alembic_cfg: Config) -> Path:  # noqa: F811
    command.upgrade(alembic_cfg, "0004")
    db: Path = alembic_cfg.attributes["db_path"]
    _seed_0004(db)
    command.upgrade(alembic_cfg, "0005")
    con = sqlite3.connect(db)  # plain connection: foreign keys are OFF (SQLite's default), like the seeding of the other tests
    con.executescript(f"""
    UPDATE emails SET application_id='a1', match_status='confirmed', match_confidence=0.9, match_reason='manual',
                      category='interview', classifier='rules', category_confidence=0.7,
                      extracted='{{"company": "Acme"}}' WHERE id='e1';
    INSERT INTO email_drafts (id, email_id, to_address, subject, body, updated_at, created_at)
      VALUES ('d1','e1','hr@corp.io','Re: interview','my reply',{T},{T});
    """)
    con.commit()
    con.close()
    return db


E1 = ("a1", "confirmed", 0.9, "manual", "interview_invitation", "rules", '{"company": "Acme"}')
E1_SQL = ("SELECT application_id, match_status, match_confidence, match_reason, category, classifier, extracted "
          "FROM emails WHERE id='e1'")
DRAFT = [("d1", "e1", "hr@corp.io", "Re: interview", "my reply")]
DRAFT_SQL = "SELECT id, email_id, to_address, subject, body FROM email_drafts"


def test_the_index_comparison_is_meaningful(alembic_cfg: Config) -> None:  # noqa: F811
    command.upgrade(alembic_cfg, "head")
    props = _index_props(alembic_cfg.attributes["db_path"])
    assert (("emails", "ix_emails_application_id_received_at", False, "c", False, ("application_id", "received_at"))
            == props[[p[1] for p in props].index("ix_emails_application_id_received_at")][:6])
    assert any(p[0] == "emails" and p[2] and p[5] == ("gmail_message_id",) for p in props)  # a UNIQUE constraint
    assert any(p[0] == "email_drafts" and p[2] and p[5] == ("gmail_draft_id",) for p in props)
    assert any(p[3] == "pk" for p in props) and all(p[6] is not None for p in props if p[3] == "c")


def test_upgrade_keeps_drafts_links_and_indexes_even_when_foreign_keys_are_enforced(alembic_cfg: Config) -> None:  # noqa: F811
    """Alembic's OWN connection enforces foreign keys here. Without ``PRAGMA foreign_keys=OFF`` in the migration, the
    rebuild of ``emails`` cascades to ``email_drafts`` and silently deletes every draft."""
    db = _seed_0005_with_a_draft(alembic_cfg)
    indexes_0005 = _index_props(db)
    con = sqlite3.connect(db)
    emails_before = con.execute("SELECT count(*) FROM emails").fetchone()[0]
    con.close()
    with _foreign_keys_enforced() as seen:
        command.upgrade(alembic_cfg, "0006")
    assert seen and set(seen) == {1}  # the migration connection really enforced foreign keys

    con = sqlite3.connect(db)
    assert con.execute(DRAFT_SQL).fetchall() == DRAFT  # the draft survived
    assert con.execute(E1_SQL).fetchone() == E1
    assert con.execute("SELECT count(*) FROM emails").fetchone()[0] == emails_before
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    con.close()
    assert _index_props(db) == indexes_0005  # columns, uniqueness, origin, partial flag and statement: all unchanged


def test_upgrade_with_foreign_keys_off_gives_the_same_result(alembic_cfg: Config) -> None:  # noqa: F811
    db = _seed_0005_with_a_draft(alembic_cfg)
    indexes_0005 = _index_props(db)
    command.upgrade(alembic_cfg, "0006")  # env.py's default: foreign keys not enforced
    con = sqlite3.connect(db)
    assert con.execute(DRAFT_SQL).fetchall() == DRAFT and con.execute(E1_SQL).fetchone() == E1
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    con.close()
    assert _index_props(db) == indexes_0005


def test_downgrade_with_a_draft_still_present_keeps_it_and_the_links(alembic_cfg: Config) -> None:  # noqa: F811
    db = _seed_0005_with_a_draft(alembic_cfg)
    indexes_0005 = _index_props(db)
    schema_0005 = _schema(db)
    command.upgrade(alembic_cfg, "0006")
    con = sqlite3.connect(db)
    con.execute("UPDATE emails SET category='job_offer', classifier='manual' WHERE id='e1'")
    con.commit()
    assert con.execute(DRAFT_SQL).fetchall() == DRAFT  # still present when the downgrade starts
    con.close()

    with _foreign_keys_enforced() as seen:  # the worst case: Alembic's connection enforces foreign keys
        command.downgrade(alembic_cfg, "0005")
    assert seen and set(seen) == {1}
    con = sqlite3.connect(db)
    assert con.execute(DRAFT_SQL).fetchall() == DRAFT
    assert con.execute(E1_SQL).fetchone() == (
        "a1", "confirmed", 0.9, "manual", "other", "rules", '{"company": "Acme"}')  # lossy mapping, link and match kept
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    con.close()
    assert _schema(db) == schema_0005 and _index_props(db) == indexes_0005


def test_the_migration_turns_foreign_keys_off_first(alembic_cfg: Config) -> None:  # noqa: F811
    """The limit of the two tests above, stated plainly: they prove the data survives; this one pins the reason."""
    text = (Path(__file__).parent.parent / "alembic" / "versions" / "0006_email_classification.py").read_text()
    assert text.count('op.execute("PRAGMA foreign_keys=OFF")') == 1
    assert text.index("_foreign_keys_off()") < text.index("batch_alter_table", text.index("def upgrade"))
    assert text.index("_foreign_keys_off()", text.index("def downgrade")) < text.index("batch_alter_table",
                                                                                       text.index("def downgrade"))


def test_the_destructive_downgrade_conversions_are_explicit_and_documented(alembic_cfg: Config) -> None:  # noqa: F811
    """Downgrading 0006 -> 0005 is lossy BY DESIGN. This test is the executable statement of what is lost."""
    doc = (Path(__file__).parent.parent / "alembic" / "versions" / "0006_email_classification.py").read_text()
    for stated in ("job_offer", "newsletter", "become ``other``", "explanation columns are dropped"):
        assert stated in doc  # the migration itself tells the operator what the downgrade destroys

    command.upgrade(alembic_cfg, "0005")
    db: Path = alembic_cfg.attributes["db_path"]
    _seed_0005(db)  # e0 interview, e1 rejection, e2 request_for_information, e3 follow_up, e4 application_confirmation, e5 other
    command.upgrade(alembic_cfg, "0006")
    con = sqlite3.connect(db)
    con.execute("UPDATE emails SET category='job_offer', classifier='manual', category_explanation='why', "
                "category_indicators='[\"a@body\"]', classified_at='2026-01-01 10:00:00.000000' WHERE id='plain'")
    con.execute("UPDATE emails SET category='newsletter' WHERE id='e5'")
    con.commit()
    up_state = dict(con.execute("SELECT id, category FROM emails"))
    con.close()
    assert up_state["e2"] == up_state["e3"] == up_state["e4"] == "recruiter_response"  # three old values merged

    command.downgrade(alembic_cfg, "0005")
    con = sqlite3.connect(db)
    down = dict(con.execute("SELECT id, category FROM emails"))
    assert down["e0"] == "interview"                       # interview_invitation -> interview
    assert down["e1"] == "rejection"                       # unchanged
    assert down["e2"] == down["e3"] == down["e4"] == "follow_up"  # request_for_information / application_confirmation are NOT restored
    assert down["plain"] == "other" and down["e5"] == "other"     # job_offer, newsletter -> other
    assert con.execute("SELECT classifier FROM emails WHERE id='plain'").fetchone() == ("rules",)  # manual -> rules
    assert not J4_COLUMNS & _columns(db)                   # explanation, indicators, classified_at are gone
    con.close()

    command.upgrade(alembic_cfg, "0006")                   # up -> down -> up is therefore NOT the identity
    con = sqlite3.connect(db)
    again = dict(con.execute("SELECT id, category FROM emails"))
    assert again["plain"] == "other" and again["plain"] != up_state["plain"]
    assert again["e5"] == "other" and again["e5"] != up_state["e5"]
    assert con.execute("SELECT category_explanation, category_indicators, classified_at FROM emails WHERE id='plain'"
                       ).fetchone() == (None, None, None)
    con.close()
