"""Security properties of J3a: read-only, no secret / mail content in logs or errors, no new scope, no new route."""
import asyncio
import logging
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.main import app

from .fakes_gmail import (
    ACCESS,
    BASE_MS,
    REFRESH,
    ROTATED,
    FakeGmail,
    attachment,
    make_message,
    part,
)
from .sync_helpers import World

APP = Path(__file__).parent.parent / "app"
NEW_MODULES = [APP / "gmail" / "client.py", APP / "gmail" / "parser.py", APP / "services" / "gmail_sync_service.py"]

SUBJECT = "SUBJECT-SENTINEL-confidential offer"
BODY = "BODY-SENTINEL-salary 123456"
SENDER = "sender-sentinel@secret-corp.example"
MID = "msgid-SENTINEL-0001"
ATTACHMENT_BYTES = b"%PDF-ATTACHMENT-SENTINEL-bytes"
HTML_ONLY = "HTML-SENTINEL-markup"


def run(coro):
    return asyncio.run(coro)


def dump(world: World) -> str:
    with world.engine.connect() as conn:
        return "\n".join(conn.connection.dbapi_connection.iterdump())  # type: ignore[union-attr]


def rich_message() -> dict:
    inline_pdf = part("application/pdf", ATTACHMENT_BYTES, filename="offer.pdf", size=len(ATTACHMENT_BYTES))
    return make_message(MID, subject=SUBJECT, text=None, sender=f"Boss <{SENDER}>",
                        html=f"<p>{BODY}</p><script>{HTML_ONLY}</script><style>.x{{}}</style>",
                        attachments=[inline_pdf, attachment("cv.pdf")])


# ------------------------------------------------------------------------------------------ static scans
def test_no_write_capable_gmail_call_or_scope_exists_in_the_new_code():
    for path in NEW_MODULES:
        src = path.read_text()
        for banned in ("/send", "/drafts", "/modify", "/batchModify", "/trash", "/untrash", "/delete",
                       "/batchDelete", "/insert", "/import", "/attachments", "/labels", "/watch", "/stop",
                       "gmail.send", "gmail.modify", "gmail.compose", "gmail.insert", "mail.google.com",
                       ".put(", ".patch(", ".delete(", "smtplib", "imaplib"):
            assert banned not in src, f"{path.name}: {banned}"
        assert src.count(".post(") <= 1  # the OAuth refresh, nothing else


def test_the_only_oauth_scope_in_the_code_base_is_gmail_readonly():
    found = set()
    for path in APP.rglob("*.py"):
        found |= set(re.findall(r"googleapis\.com/auth/[A-Za-z._-]+", path.read_text()))
    assert found == {"googleapis.com/auth/gmail.readonly"}


def test_the_token_request_asks_for_no_scope(world: World, fake_gmail: FakeGmail):
    world.connect()
    run(world.sync())
    for request in fake_gmail.calls("token"):
        assert b"scope" not in request.content and b"grant_type=refresh_token" in request.content


def test_the_gmail_routes_are_exactly_the_expected_ones():
    from app.api.routes import gmail_callback

    schema = app.openapi()["paths"]
    paths = {(m.upper(), k) for k, v in schema.items() if "gmail" in k for m in v}
    paths |= {(m, "/api/v1" + r.path) for r in gmail_callback.router.routes for m in r.methods}  # type: ignore[attr-defined]
    assert paths == {
        ("POST", "/api/v1/gmail/oauth/start"), ("GET", "/api/v1/gmail/oauth/callback"),
        ("GET", "/api/v1/gmail/status"), ("POST", "/api/v1/gmail/disconnect"),
        # J3b: the manual synchronisation, nothing else
        ("POST", "/api/v1/gmail/sync"), ("GET", "/api/v1/gmail/sync/runs"),
        ("GET", "/api/v1/gmail/sync/runs/{run_id}"),
        # J4: local classification of the stored e-mails (no Gmail call)
        ("POST", "/api/v1/gmail/emails/classify"),
        # J5a: reading and reviewing the stored e-mails (local only; PATCH edits the category and the local status)
        ("GET", "/api/v1/gmail/emails"), ("GET", "/api/v1/gmail/emails/thread/{thread_id}"),
        ("GET", "/api/v1/gmail/emails/{email_id}"), ("PATCH", "/api/v1/gmail/emails/{email_id}"),
    }
    assert not [k for k in schema if re.search(r"/(send|drafts?|messages?)\b", k)]


# ------------------------------------------------------------------------------------------ logs / errors
def test_no_secret_and_no_mail_content_in_any_log(world: World, fake_gmail: FakeGmail, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    # same as the app lifespan (app/main.py): the per-request line of httpx (it carries message ids) is not logged
    for name in ("httpx", "httpcore"):
        monkeypatch.setattr(logging.getLogger(name), "level", logging.WARNING)
    world.connect()
    fake_gmail.add(rich_message())
    fake_gmail.add(make_message("msgid-SENTINEL-0002", subject=SUBJECT, size_estimate=9_000_000))
    fake_gmail.token_json = {"refresh_token": ROTATED}
    fake_gmail.queue("get:msgid-SENTINEL-0002", (503, {"echo": SUBJECT}), (503, {"echo": SUBJECT}))
    run(world.sync())
    fake_gmail.token_json = {}
    fake_gmail.queue("token", (400, {"error": "invalid_grant", "error_description": SUBJECT}))
    world.reconnect()
    world.set_cursor("100")
    fake_gmail.history_records = []
    run(world.sync())
    text = caplog.text
    for secret in (SUBJECT, BODY, SENDER, MID, "msgid-SENTINEL", HTML_ONLY, ACCESS, REFRESH, ROTATED,
                   "GOCSPX-fake-client-secret-VALUE", world.key):
        assert secret not in text, secret
    assert "gmail sync: run" in text  # codes and counters are logged


def test_run_rows_and_account_hold_codes_and_counters_never_content(world: World, fake_gmail: FakeGmail):
    world.connect()
    fake_gmail.add(rich_message())
    fake_gmail.queue("get:msgid-SENTINEL-0001", (500, {"detail": SUBJECT}))
    fake_gmail.queue("get:msgid-SENTINEL-0001", (500, {"detail": SUBJECT}))
    fake_gmail.queue("get:msgid-SENTINEL-0001", (500, {"detail": SUBJECT}))
    fake_gmail.queue("get:msgid-SENTINEL-0001", (500, {"detail": SUBJECT}))
    row = run(world.sync())
    assert row.status == "partial"
    blob = repr((row.error_code, row.error_detail, row.details, world.account().last_error_code))
    for secret in (SUBJECT, BODY, SENDER, MID, ACCESS, REFRESH):
        assert secret not in blob
    assert row.error_detail == "Some messages could not be fetched; the cursor was not advanced."


# ----------------------------------------------------------------------------------- what is stored
def test_the_database_holds_neither_tokens_nor_html_nor_attachments_nor_raw_message(world: World, fake_gmail: FakeGmail):
    world.connect()
    fake_gmail.add(rich_message())
    fake_gmail.token_json = {"refresh_token": ROTATED}
    row = run(world.sync())
    assert row.status == "completed"
    everything = dump(world)
    for forbidden in (ACCESS, REFRESH, ROTATED, ATTACHMENT_BYTES.decode(), HTML_ONLY, "<script", "<style", "<p>",
                      "ATTACHMENT-SENTINEL", "SENTINEL-bytes"):
        assert forbidden not in everything, forbidden
    email = world.emails()[MID]
    assert BODY in email.body_preview and email.subject == SUBJECT  # the preview and the subject ARE kept
    assert email.has_attachments and {a["filename"] for a in email.attachments} == {"offer.pdf", "cv.pdf"}
    assert all(set(a) == {"filename", "mime_type", "size"} for a in email.attachments)
    acc = world.account()
    assert acc.refresh_token_encrypted.startswith("v1.") and world.stored_token() == ROTATED


def test_stored_dates_are_utc_and_the_preview_is_capped(make_world, fake_gmail: FakeGmail):
    world = make_world(gmail_sync_preview_chars=300)
    world.connect()
    fake_gmail.add(make_message("long", text="word " * 5000, internal_ms=BASE_MS - 1000))
    run(world.sync())
    e = world.emails()["long"]
    assert e.received_at.utcoffset().total_seconds() == 0 and len(e.body_preview) == 300
    assert e.synced_at.utcoffset().total_seconds() == 0


def test_no_message_is_sent_deleted_or_modified_in_gmail(world: World, fake_gmail: FakeGmail):
    world.connect()
    fake_gmail.add(rich_message())
    run(world.sync())
    for r in fake_gmail.requests:
        assert r.method in ("GET", "POST") and (r.method == "GET" or r.url.path == "/token")


# --------------------------------------------------------------------------------------------- settings
@pytest.mark.parametrize("field,bad", [
    ("gmail_sync_initial_days", 0), ("gmail_sync_initial_days", 4000), ("gmail_sync_initial_max_messages", 0),
    ("gmail_sync_initial_max_messages", 100_000), ("gmail_sync_preview_chars", 10), ("gmail_sync_preview_chars", 10**7),
    ("gmail_sync_concurrency", 0), ("gmail_sync_concurrency", 500), ("gmail_sync_max_retries", 99),
    ("gmail_sync_max_message_bytes", 5), ("gmail_sync_run_timeout_seconds", 0), ("gmail_sync_batch_size", 0),
])
def test_sync_settings_are_bounded(field: str, bad):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{field: bad})


def test_the_validated_defaults():
    s = Settings(_env_file=None)
    assert (s.gmail_sync_initial_days, s.gmail_sync_initial_max_messages, s.gmail_sync_preview_chars) == (30, 200, 4000)
