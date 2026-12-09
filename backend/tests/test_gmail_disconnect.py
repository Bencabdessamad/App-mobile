"""J2: disconnection = Google revocation, then a local purge that is attempted whatever Google answers."""
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.gmail.crypto import TokenCipher, generate_key
from app.gmail.oauth import REVOKE_URL
from app.models import Application, Email, EmailDraft, GmailSyncRun, Job
from app.services.gmail_data_service import SpaceReclaimReport

from .fakes_google import REFRESH_TOKEN, FakeGoogle
from .gmail_helpers import account, connect, start

NOW = datetime(2026, 5, 1, 9, 30, tzinfo=UTC)
URL = "/api/v1/gmail/disconnect"


def seed_business_data(db: Session) -> None:
    job = Job(title="Dev", company="Acme", source_url="https://x.io/1", score=77, status="applied")
    job.applications.append(Application(status="applied", cover_letter="my letter"))
    db.add(job)
    db.commit()
    mail = Email(gmail_message_id="m1", sender="hr@corp.io", subject="Hi", body_preview="SECRET-PREVIEW",
                 received_at=NOW)
    db.add_all([mail, GmailSyncRun(mode="full", trigger="manual", status="completed")])
    db.commit()
    db.add(EmailDraft(email_id=mail.id, to_address="hr@corp.io", subject="Re", body="draft"))
    db.commit()


def counts(db: Session) -> dict[str, int]:
    return {t: db.execute(text(f"SELECT count(*) FROM {t}")).scalar_one()
            for t in ("gmail_accounts", "gmail_sync_runs", "emails", "email_drafts", "jobs", "applications")}


def test_disconnect_revokes_then_purges_and_keeps_jobs_and_applications(
    api: TestClient, browser: TestClient, google: FakeGoogle, db: Session
) -> None:
    connect(api, browser)
    seed_business_data(db)
    r = api.post(URL)
    assert r.status_code == 200
    body = r.json()
    assert body["complete"] is True and body["local_data_purged"] is True and body["revocation"] == "revoked"
    assert body["purged"] == {"gmail_accounts": 1, "gmail_sync_runs": 1, "emails": 1, "email_drafts": 1}
    assert body["physically_reclaimed"] is True and body["warnings"] == []
    assert counts(db) == {"gmail_accounts": 0, "gmail_sync_runs": 0, "emails": 0, "email_drafts": 0,
                          "jobs": 1, "applications": 1}
    # the revocation: ONE call, token in the POST body (never in the URL), no Authorization header
    (revoke,) = google.calls("revoke")
    assert revoke.method == "POST" and str(revoke.url) == REVOKE_URL and urlsplit(str(revoke.url)).query == ""
    assert google.form(revoke) == {"token": REFRESH_TOKEN}
    assert "authorization" not in revoke.headers
    assert api.get("/api/v1/gmail/status").json()["state"] == "disconnected"
    assert [q.method for q in google.requests].count("GET") == 1  # only the profile call of the connection


def test_disconnect_clears_a_pending_flow(api: TestClient, google: FakeGoogle) -> None:
    start(api)
    assert api.get("/api/v1/gmail/status").json()["pending_flow"]["active"] is True
    body = api.post(URL).json()
    assert body["revocation"] == "not_needed" and body["complete"] is True
    assert api.get("/api/v1/gmail/status").json()["pending_flow"]["active"] is False


def test_disconnect_with_nothing_connected_is_idempotent(api: TestClient, google: FakeGoogle, db: Session) -> None:
    for _ in range(2):
        r = api.post(URL)
        assert r.status_code == 200 and r.json()["complete"] is True and r.json()["revocation"] == "not_needed"
    assert google.requests == []


def test_orphan_gmail_rows_are_purged_even_without_an_account(api: TestClient, google: FakeGoogle, db: Session) -> None:
    seed_business_data(db)
    assert api.post(URL).json()["purged"]["emails"] == 1
    assert counts(db)["emails"] == 0 and counts(db)["jobs"] == 1


# ------------------------------------------------------------------------------- revocation failures
@pytest.mark.parametrize("setup", [
    lambda g: setattr(g, "revoke_status", 500),
    lambda g: setattr(g, "revoke_status", 503),
    lambda g: setattr(g, "revoke_status", 429),
    lambda g: (setattr(g, "revoke_status", 400), setattr(g, "revoke_json", {"error": "invalid_request"})),
    lambda g: g.raise_on.update(revoke=httpx.ConnectTimeout("timeout")),
    lambda g: g.raise_on.update(revoke=httpx.ConnectError("down")),
])
def test_a_failed_revocation_still_purges_and_says_so(
    api: TestClient, browser: TestClient, google: FakeGoogle, db: Session, setup: Any
) -> None:
    connect(api, browser)
    seed_business_data(db)
    setup(google)
    r = api.post(URL)
    assert r.status_code == 200
    body = r.json()
    assert body["revocation"] == "failed"
    assert body["local_data_purged"] is True
    assert body["complete"] is False  # the Google grant may still be active
    assert any("myaccount.google.com/permissions" in w for w in body["warnings"])
    assert counts(db)["gmail_accounts"] == 0 and counts(db)["emails"] == 0 and counts(db)["jobs"] == 1


def test_an_already_revoked_grant_counts_as_revoked(
    api: TestClient, browser: TestClient, google: FakeGoogle, db: Session
) -> None:
    connect(api, browser)
    google.revoke_status, google.revoke_json = 400, {"error": "invalid_token", "error_description": "Token expired"}
    body = api.post(URL).json()
    assert body["revocation"] == "already_invalid" and body["complete"] is True and body["warnings"] == []
    assert account(db) is None


def test_an_unreadable_token_skips_revocation_but_purges(
    api: TestClient, browser: TestClient, google: FakeGoogle, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect(api, browser)
    monkeypatch.setenv("GMAIL_TOKEN_ENCRYPTION_KEY", generate_key())  # the key was changed since the connection
    get_settings.cache_clear()
    body = api.post(URL).json()
    assert body["revocation"] == "skipped_undecryptable" and body["complete"] is False
    assert body["local_data_purged"] is True and google.calls("revoke") == []
    assert any("permissions" in w for w in body["warnings"])
    assert account(db) is None


def test_disconnect_works_when_gmail_is_disabled_to_clean_leftovers(
    client: TestClient, db: Session, google: FakeGoogle
) -> None:
    """GMAIL_ENABLED=false (and no key): leftover rows can still be deleted."""
    seed_business_data(db)
    cipher = TokenCipher.from_encoded_key(generate_key())
    db.execute(text(
        "INSERT INTO gmail_accounts (id, slot, google_email, status, refresh_token_encrypted, granted_scopes,"
        " connected_at, token_updated_at, updated_at, created_at) VALUES (:id, 1, 'me@x.y', 'connected', :t,"
        " '[]', '2026-01-01', '2026-01-01', '2026-01-01', '2026-01-01')"), {"id": uuid.uuid4().hex, "t": cipher.encrypt(REFRESH_TOKEN)})
    db.commit()
    r = client.post(URL)
    assert r.status_code == 200 and r.json()["local_data_purged"] is True
    assert r.json()["revocation"] == "skipped_undecryptable" and r.json()["complete"] is False
    assert counts(db)["gmail_accounts"] == 0 and counts(db)["jobs"] == 1


# ------------------------------------------------------------------------------------- purge failures
def test_a_failed_purge_is_reported_never_as_complete_and_can_be_retried(
    api: TestClient, browser: TestClient, google: FakeGoogle, db: Session, engine: Engine
) -> None:
    connect(api, browser)
    seed_business_data(db)

    @event.listens_for(engine, "before_cursor_execute")
    def boom(conn: Any, cursor: Any, statement: str, *a: Any) -> None:
        if statement.startswith("DELETE FROM gmail_accounts"):
            raise RuntimeError("disk on fire")

    try:
        r = api.post(URL)
    finally:
        event.remove(engine, "before_cursor_execute", boom)
    assert r.status_code == 500
    body = r.json()
    assert body["complete"] is False and body["local_data_purged"] is False and body["purged"] is None
    assert body["revocation"] == "revoked"  # Google was still told
    assert any("NOT be deleted" in w for w in body["warnings"])
    assert "disk on fire" not in r.text
    assert counts(db)["gmail_accounts"] == 1 and counts(db)["emails"] == 1  # atomic: nothing half-deleted
    assert counts(db)["jobs"] == 1

    google.revoke_status, google.revoke_json = 400, {"error": "invalid_token"}  # the retry finds it already revoked
    retry = api.post(URL)
    assert retry.status_code == 200 and retry.json()["complete"] is True
    assert retry.json()["revocation"] == "already_invalid"
    assert counts(db)["gmail_accounts"] == 0 and counts(db)["emails"] == 0 and counts(db)["jobs"] == 1


def test_a_failed_purge_with_a_failed_revocation_is_doubly_flagged(
    api: TestClient, browser: TestClient, google: FakeGoogle, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect(api, browser)
    google.revoke_status = 500

    def broken(_: Session) -> None:
        raise RuntimeError("nope")

    monkeypatch.setattr("app.services.gmail_connection_service.purge_gmail_data", broken)
    r = api.post(URL)
    body = r.json()
    assert r.status_code == 500 and body["complete"] is False and body["local_data_purged"] is False
    assert body["revocation"] == "failed" and len(body["warnings"]) == 2


def test_a_failed_vacuum_is_not_complete(
    api: TestClient, browser: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    connect(api, browser)
    monkeypatch.setattr("app.services.gmail_connection_service.reclaim_space",
                        lambda engine: SpaceReclaimReport(vacuumed=False, error="OperationalError"))
    r = api.post(URL)
    body = r.json()
    assert r.status_code == 200 and body["local_data_purged"] is True and body["physically_reclaimed"] is False
    assert body["complete"] is False and any("VACUUM" in w for w in body["warnings"])
    assert account(db) is None


def test_disconnect_requires_the_api_token_and_reads_no_mail(api: TestClient, browser: TestClient,
                                                             google: FakeGoogle) -> None:
    anon = TestClient(__import__("app.main", fromlist=["app"]).app)
    assert anon.post(URL).status_code == 401
    connect(api, browser)
    api.post(URL)
    assert {(q.method, str(q.url.copy_with(query=None))) for q in google.requests} <= {
        ("POST", "https://oauth2.googleapis.com/token"), ("GET", "https://gmail.googleapis.com/gmail/v1/users/me/profile"),
        ("POST", REVOKE_URL)}
