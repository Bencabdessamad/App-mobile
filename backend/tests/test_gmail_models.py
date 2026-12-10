"""J1: Gmail data model - constraints, defaults, relations (no OAuth, no Google call)."""
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, inspect, select, text
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.orm import Session

from app.gmail.crypto import TokenCipher, generate_key, parse_key
from app.models import (
    Application,
    Base,
    DraftStatus,
    Email,
    EmailDraft,
    GmailAccount,
    GmailSyncRun,
    Job,
)
from app.services.gmail_data_service import tombstone_email

NOW = datetime(2026, 5, 1, 9, 30, tzinfo=UTC)
FAKE_TOKEN = "1//0g-FAKE-refresh-token-for-tests-only"
ENCRYPTED = "v1.AAAAAAAAAAAAAAAA.Zm9v"  # envelope shape only


def account(**kw: Any) -> GmailAccount:
    base: dict[str, Any] = {
        "google_email": "me@example.com",
        "refresh_token_encrypted": ENCRYPTED,
        "granted_scopes": ["https://www.googleapis.com/auth/gmail.readonly"],
    }
    base.update(kw)
    return GmailAccount(**base)


def email(**kw: Any) -> Email:
    base: dict[str, Any] = {
        "gmail_message_id": uuid.uuid4().hex, "sender": "hr@corp.io", "received_at": NOW,
    }
    base.update(kw)
    return Email(**base)


def job_with_application(db: Session) -> Application:
    job = Job(title="t", company="c", source_url=f"https://x.io/{uuid.uuid4()}")
    app_ = Application()
    job.applications.append(app_)
    db.add(job)
    db.commit()
    return app_


def draft(email_id: uuid.UUID, **kw: Any) -> EmailDraft:
    base: dict[str, Any] = {"email_id": email_id, "to_address": "hr@corp.io", "subject": "Re: x", "body": "b"}
    base.update(kw)
    return EmailDraft(**base)


def commit_fails(db: Session, *objs: Any) -> None:
    db.add_all(objs)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


# ---------------------------------------------------------------- GmailAccount

def test_account_defaults_and_singleton(db: Session) -> None:
    db.add(account())
    db.commit()
    acc = db.scalars(select(GmailAccount)).one()
    assert acc.slot == 1 and acc.status == "connected" and acc.history_id is None
    assert acc.created_at is not None and acc.updated_at is not None
    commit_fails(db, account(google_email="other@example.com"))  # a 2nd account is impossible


def test_account_slot_must_be_one(db: Session) -> None:
    commit_fails(db, account(slot=2))


@pytest.mark.parametrize("token", [FAKE_TOKEN, "", "V1.upper", "v2.x.y", "plain"])
def test_account_refuses_non_envelope_tokens(db: Session, token: str) -> None:
    commit_fails(db, account(refresh_token_encrypted=token))


def test_account_accepts_a_real_encrypted_envelope(db: Session) -> None:
    cipher = TokenCipher(parse_key(generate_key()))
    db.add(account(refresh_token_encrypted=cipher.encrypt(FAKE_TOKEN)))
    db.commit()
    stored = db.scalars(select(GmailAccount)).one().refresh_token_encrypted
    assert stored.startswith("v1.") and FAKE_TOKEN not in stored
    assert cipher.decrypt(stored) == FAKE_TOKEN


@pytest.mark.parametrize("scopes", [{"a": 1}, "gmail.readonly", None])
def test_account_scopes_must_be_a_json_array(db: Session, scopes: Any) -> None:
    commit_fails(db, account(granted_scopes=scopes))


def test_account_status_enum_and_required_fields(db: Session) -> None:
    commit_fails(db, account(status="bogus"))
    commit_fails(db, account(google_email=None))
    db.add(account(status="needs_reauth"))
    db.commit()


def test_account_token_is_deferred_and_never_shown(db: Session) -> None:
    db.add(account(refresh_token_encrypted=ENCRYPTED))
    db.commit()
    db.expunge_all()
    acc = db.scalars(select(GmailAccount)).one()
    assert "refresh_token_encrypted" in inspect(acc).unloaded  # not loaded unless asked
    for rendered in (repr(acc), str(acc), f"{acc!r}"):
        assert ENCRYPTED not in rendered and "me@example.com" not in rendered


def test_account_naive_datetime_rejected(db: Session) -> None:
    db.add(account(connected_at=datetime(2026, 1, 1)))  # noqa: DTZ001
    with pytest.raises(StatementError, match="Naive datetime"):
        db.commit()
    db.rollback()


def test_schema_has_no_multi_tenant_or_access_token_columns(engine: Engine) -> None:
    forbidden = {"account_id", "user_id", "owner_id", "access_token", "access_token_encrypted",
                 "token", "client_secret", "password", "refresh_token"}
    for table in ("gmail_accounts", "gmail_sync_runs", "emails", "email_drafts"):
        cols = {c["name"] for c in inspect(engine).get_columns(table)}
        assert not cols & forbidden, (table, cols & forbidden)
    for table in ("jobs", "applications", "collection_runs"):  # untouched by J1
        assert not {c["name"] for c in inspect(engine).get_columns(table)} & forbidden


# ---------------------------------------------------------------- Email

def test_email_minimal_insert_gets_defaults(db: Session) -> None:
    db.add(Email(gmail_message_id="m1", sender="a@b.c", received_at=NOW))  # same as pre-J1 code
    db.commit()
    e = db.scalars(select(Email)).one()
    assert (e.status, e.direction, e.match_status, e.has_attachments) == (
        "unread", "inbound", "unmatched", False)
    assert e.application_id is None and e.category is None and e.gmail_deleted_at is None
    raw = db.execute(text("SELECT recipients, extracted, label_ids FROM emails")).one()
    assert raw == (None, None, None)  # SQL NULL, not the JSON literal "null"


def test_email_gmail_message_id_is_the_dedupe_key(db: Session) -> None:
    db.add(email(gmail_message_id="dup"))
    db.commit()
    commit_fails(db, email(gmail_message_id="dup", rfc_message_id="<x@y>"))


def test_rfc_message_id_is_not_unique(db: Session) -> None:
    db.add_all([email(rfc_message_id="<same@mail>"), email(rfc_message_id="<same@mail>")])
    db.commit()  # a message sent to oneself legitimately yields two Gmail messages


def test_email_unique_and_indexes_exist(engine: Engine) -> None:
    insp = inspect(engine)
    assert {"uq_emails_gmail_message_id"} <= {u["name"] for u in insp.get_unique_constraints("emails")}
    indexes = {i["name"]: i["column_names"] for i in insp.get_indexes("emails")}
    assert indexes["ix_emails_application_id_received_at"] == ["application_id", "received_at"]
    for name in ("ix_emails_category", "ix_emails_interview_at", "ix_emails_rfc_message_id",
                 "ix_emails_thread_id", "ix_emails_received_at", "ix_emails_status", "ix_emails_sender"):
        assert name in indexes


@pytest.mark.parametrize("kw", [
    {"direction": "sideways"}, {"category": "spam"}, {"classifier": "magic"},
    {"suggested_application_status": "hired"}, {"match_status": "maybe"}, {"status": "bogus"},
    {"category_confidence": 1.01}, {"category_confidence": -0.1},
    {"match_confidence": 2}, {"match_confidence": -1},
    {"recipients": {"a": 1}}, {"label_ids": {"a": 1}}, {"attachments": "x"},
    {"extracted": ["a"]}, {"security_flags": [1]}, {"extracted": "text"},
])
def test_email_check_constraints(db: Session, kw: dict[str, Any]) -> None:
    commit_fails(db, email(**kw))


@pytest.mark.parametrize("kw", [
    {"category": "interview_invitation", "category_confidence": 0.0, "classifier": "rules"},
    {"category": "other", "category_confidence": 1.0, "classifier": "ai"},
    {"suggested_application_status": "interview", "interview_at": NOW},
    {"recipients": ["a@b.c"], "label_ids": ["INBOX"], "attachments": [{"name": "cv.pdf", "size": 3}]},
    {"extracted": {"company": "Acme"}, "security_flags": {"reply_to_mismatch": True}},
    {"direction": "outbound"},
])
def test_email_valid_values_accepted(db: Session, kw: dict[str, Any]) -> None:
    db.add(email(**kw))
    db.commit()


def test_email_naive_datetimes_rejected(db: Session) -> None:
    for field in ("received_at", "interview_at", "synced_at", "gmail_deleted_at"):
        db.add(email(**{field: datetime(2026, 1, 1)}))  # noqa: DTZ001
        with pytest.raises(StatementError, match="Naive datetime"):
            db.commit()
        db.rollback()


def test_unmatched_email_cannot_carry_an_application(db: Session) -> None:
    app_ = job_with_application(db)
    commit_fails(db, email(application_id=app_.id, match_status="unmatched"))
    commit_fails(db, email(application_id=app_.id))  # default is unmatched
    db.add(email(application_id=app_.id, match_status="confirmed", match_confidence=0.9))
    db.commit()


def test_application_foreign_key_is_enforced(db: Session) -> None:
    commit_fails(db, email(application_id=uuid.uuid4(), match_status="confirmed"))


def test_deleting_application_keeps_the_email_and_nulls_the_link(db: Session) -> None:
    app_ = job_with_application(db)
    db.add(email(application_id=app_.id, match_status="confirmed", body_preview="hello"))
    db.commit()
    db.delete(app_)
    db.commit()
    db.expire_all()
    e = db.scalars(select(Email)).one()
    assert e.application_id is None and e.match_status == "confirmed" and e.body_preview == "hello"


def test_deleting_the_job_cascades_to_application_but_keeps_the_email(db: Session) -> None:
    app_ = job_with_application(db)
    job = db.get(Job, app_.job_id)
    db.add(email(application_id=app_.id, match_status="auto"))
    db.commit()
    db.delete(job)
    db.commit()
    db.expire_all()
    assert db.scalars(select(Application)).all() == []
    assert db.scalars(select(Email)).one().application_id is None


def test_application_emails_relationship(db: Session) -> None:
    app_ = job_with_application(db)
    db.add_all([email(application_id=app_.id, match_status="confirmed") for _ in range(2)])
    db.commit()
    db.refresh(app_)
    assert len(app_.emails) == 2 and app_.emails[0].application is app_


# ---------------------------------------------------------------- tombstone

def test_tombstone_wipes_personal_content_and_keeps_chronology(db: Session) -> None:
    app_ = job_with_application(db)
    e = email(
        sender="hr@corp.io", sender_name="Jane HR", subject="Interview", body_preview="secret body",
        thread_id="t1", reply_to="x@y.z", recipients=["me@example.com"], label_ids=["INBOX"],
        has_attachments=True, attachments=[{"name": "a.pdf"}], rfc_message_id="<a@b>", in_reply_to="<c@d>",
        references_header="<c@d>", category="interview_invitation", category_confidence=0.9, classifier="rules",
        interview_at=NOW, extracted={"company": "Acme"}, suggested_application_status="interview",
        security_flags={"x": 1}, history_id="123", application_id=app_.id, match_status="confirmed",
        match_confidence=0.8, match_reason="same thread", direction="inbound", status="processed",
    )
    db.add(e)
    db.commit()
    db.add(draft(e.id, body="draft text"))
    db.commit()

    tombstone_email(db, e)
    db.commit()
    db.expire_all()
    e = db.scalars(select(Email)).one()
    assert e.gmail_deleted_at is not None
    assert (e.sender, e.subject, e.has_attachments) == ("", "", False)
    for col in ("body_preview", "sender_name", "reply_to", "recipients", "label_ids", "attachments",
                "rfc_message_id", "in_reply_to", "references_header", "category",
                "category_confidence", "classifier", "interview_at", "extracted",
                "suggested_application_status", "security_flags", "match_reason", "history_id"):
        assert getattr(e, col) is None, col
    # kept: identity + chronology + link
    assert (e.thread_id, e.received_at, e.direction, e.status) == ("t1", NOW, "inbound", "processed")
    assert e.application_id == app_.id and e.match_status == "confirmed"
    assert db.scalars(select(EmailDraft)).all() == []  # local draft text is personal content too
    dump = "".join(str(v) for row in db.execute(text("SELECT * FROM emails")) for v in row)
    assert "secret body" not in dump and "Jane HR" not in dump


def test_database_refuses_a_half_wiped_tombstone(db: Session) -> None:
    commit_fails(db, email(gmail_deleted_at=NOW, body_preview="still here", sender="", subject=""))
    commit_fails(db, email(gmail_deleted_at=NOW, sender="hr@corp.io", subject=""))
    commit_fails(db, email(gmail_deleted_at=NOW, sender="", subject="", extracted={"a": 1}))
    db.add(email(gmail_deleted_at=NOW, sender="", subject=""))
    db.commit()


# ---------------------------------------------------------------- EmailDraft

def test_draft_defaults_and_relation(db: Session) -> None:
    e = email()
    db.add(e)
    db.commit()
    db.add(draft(e.id))
    db.commit()
    d = db.scalars(select(EmailDraft)).one()
    assert (d.origin, d.status, d.gmail_draft_id, d.confirmed_at) == ("template", "proposed", None, None)
    assert d.email is e and d.updated_at is not None
    db.refresh(e)
    assert e.drafts == [d]


def test_draft_requires_an_email(db: Session) -> None:
    commit_fails(db, draft(uuid.uuid4()))  # FK
    e = email()
    db.add(e)
    db.commit()
    commit_fails(db, EmailDraft(to_address="a@b.c", subject="s", body="b"))  # email_id NOT NULL


def test_draft_has_no_sent_status() -> None:
    assert {s.value for s in DraftStatus} == {"proposed", "created_in_gmail", "discarded"}
    assert not any("sent" in s.value for s in DraftStatus)


def test_draft_sent_status_refused_by_database(db: Session) -> None:
    e = email()
    db.add(e)
    db.commit()
    commit_fails(db, draft(e.id, status="sent"))
    commit_fails(db, draft(e.id, origin="robot"))


def test_created_in_gmail_needs_confirmation_and_gmail_id(db: Session) -> None:
    e = email()
    db.add(e)
    db.commit()
    commit_fails(db, draft(e.id, status="created_in_gmail"))
    commit_fails(db, draft(e.id, status="created_in_gmail", gmail_draft_id="r1"))
    commit_fails(db, draft(e.id, status="created_in_gmail", confirmed_at=NOW))
    db.add(draft(e.id, status="created_in_gmail", gmail_draft_id="r1", confirmed_at=NOW))
    db.commit()


def test_gmail_draft_id_unique_but_many_nulls(db: Session) -> None:
    e = email()
    db.add(e)
    db.commit()
    db.add_all([draft(e.id), draft(e.id), draft(e.id)])  # NULL gmail_draft_id never collides
    db.commit()
    db.add(draft(e.id, status="created_in_gmail", gmail_draft_id="r1", confirmed_at=NOW))
    db.commit()
    commit_fails(db, draft(e.id, status="created_in_gmail", gmail_draft_id="r1", confirmed_at=NOW))


def test_deleting_an_email_removes_only_local_drafts_and_makes_no_google_call(db: Session) -> None:
    """The autouse fixture makes any real HTTP access raise; deleting must not need one."""
    e = email()
    db.add(e)
    db.commit()
    db.add_all([
        draft(e.id),
        draft(e.id, status="created_in_gmail", gmail_draft_id="r-in-gmail", confirmed_at=NOW),
    ])
    db.commit()
    db.delete(e)
    db.commit()
    assert db.scalars(select(EmailDraft)).all() == []  # local rows only


def test_raw_delete_cascades_through_the_foreign_key(db: Session) -> None:
    e = email()
    db.add(e)
    db.commit()
    db.add(draft(e.id))
    db.commit()
    db.execute(text("DELETE FROM emails"))
    db.commit()
    assert db.scalars(select(EmailDraft)).all() == []


def test_local_gmail_code_cannot_call_google() -> None:
    """Static guard: nothing J1 added talks to the network or to Google."""
    root = Path(__file__).resolve().parent.parent / "app"
    files = [root / "services" / "gmail_data_service.py", *(root / "models").glob("*.py")]
    for path in files:
        src = path.read_text()
        for needle in ("httpx", "requests", "googleapis", "oauth2.googleapis", "urllib", "socket"):
            assert needle not in src, (path.name, needle)


# ---------------------------------------------------------------- GmailSyncRun

def test_sync_run_defaults(db: Session) -> None:
    db.add(GmailSyncRun(mode="full", trigger="manual"))
    db.commit()
    r = db.scalars(select(GmailSyncRun)).one()
    assert r.status == "pending" and r.errors_count == 0 and r.messages_listed == 0
    assert r.details is None and r.history_id_start is None


@pytest.mark.parametrize("kw", [
    {"mode": "partial"}, {"trigger": "cron"}, {"status": "weird"},
    {"messages_listed": -1}, {"messages_fetched": -1}, {"messages_created": -1},
    {"messages_updated": -1}, {"messages_skipped_policy": -1}, {"messages_deleted": -1},
    {"errors_count": -1}, {"details": ["x"]}, {"details": "x"},
])
def test_sync_run_constraints(db: Session, kw: dict[str, Any]) -> None:
    base: dict[str, Any] = {"mode": "incremental", "trigger": "scheduled"}
    base.update(kw)
    commit_fails(db, GmailSyncRun(**base))


def test_sync_run_accepts_every_status_and_json_details(db: Session) -> None:
    for status in ("pending", "running", "completed", "failed", "partial"):
        db.add(GmailSyncRun(mode="incremental", trigger="scheduled", status=status,
                            started_at=NOW, details={"pages": 2}, history_id_start="10", history_id_end="20"))
    db.commit()
    assert len(db.scalars(select(GmailSyncRun)).all()) == 5


# ---------------------------------------------------------------- metadata parity

def test_model_check_constraints_all_have_names() -> None:
    for table in Base.metadata.tables.values():
        for c in table.constraints:
            assert c.name, (table.name, c)
