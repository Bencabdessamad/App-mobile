"""J2: the OAuth connection flow end to end (Google is always an httpx.MockTransport)."""
import base64
import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from app.gmail.oauth import (
    AUTHORIZATION_URL,
    PROFILE_URL,
    SCOPE_READONLY,
    TOKEN_URL,
)

from .fakes_google import (
    ACCESS_TOKEN,
    AUTH_CODE,
    CLIENT_ID,
    CLIENT_SECRET,
    REFRESH_TOKEN,
    FakeGoogle,
)
from .gmail_helpers import account, callback, connect, decrypt_stored_token, start


# ------------------------------------------------------------------------------------------------- start
def test_start_builds_the_google_url_with_pkce_and_read_only_scope(api: TestClient, google: FakeGoogle) -> None:
    r = api.post("/api/v1/gmail/oauth/start")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"authorization_url", "expires_at", "redirect_uri"}
    assert body["redirect_uri"] == "http://localhost:8000/api/v1/gmail/oauth/callback"
    url = urlsplit(body["authorization_url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == AUTHORIZATION_URL
    params, _ = start(api)
    assert set(params) == {"response_type", "client_id", "redirect_uri", "scope", "state", "code_challenge",
                           "code_challenge_method", "access_type", "prompt"}
    assert params["response_type"] == "code" and params["client_id"] == CLIENT_ID
    assert params["scope"] == SCOPE_READONLY  # one scope: no send/modify/compose, no openid/email
    assert params["code_challenge_method"] == "S256"
    assert params["access_type"] == "offline" and params["prompt"] == "consent"
    assert params["redirect_uri"] == body["redirect_uri"]
    assert CLIENT_SECRET not in r.text and "code_verifier" not in r.text
    assert google.requests == []  # starting the flow never contacts Google


def test_start_expiry_follows_the_configured_ttl(api: TestClient) -> None:
    before = datetime.now(UTC)
    expires = datetime.fromisoformat(api.post("/api/v1/gmail/oauth/start").json()["expires_at"])
    assert timedelta(seconds=590) < expires - before <= timedelta(seconds=601)


def test_start_accepts_only_the_read_only_level(api: TestClient) -> None:
    assert api.post("/api/v1/gmail/oauth/start", json={"scope_level": "readonly"}).status_code == 200
    for bad in ({"scope_level": "compose"}, {"scope_level": "send"}, {"scopes": ["x"]}, {"scope_level": None}):
        assert api.post("/api/v1/gmail/oauth/start", json=bad).status_code == 422, bad


def test_start_when_gmail_is_disabled(client: TestClient) -> None:
    r = client.post("/api/v1/gmail/oauth/start")
    assert r.status_code == 503 and r.json() == {"detail": "gmail_disabled"}


def test_login_hint_only_when_an_expected_email_is_configured(
    api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings

    assert "login_hint" not in start(api)[0]
    monkeypatch.setenv("GMAIL_EXPECTED_EMAIL", "me@example.com")
    get_settings.cache_clear()
    assert start(api)[0]["login_hint"] == "me@example.com"


def test_a_new_start_replaces_the_pending_flow(api: TestClient, browser: TestClient, google: FakeGoogle) -> None:
    _, old = start(api)
    _, new = start(api)
    assert old != new
    r = callback(browser, old)
    assert r.status_code == 400 and "invalid_state" in r.text
    assert google.requests == []
    assert callback(browser, new).status_code == 200


# -------------------------------------------------------------------------------------- successful connection
def test_successful_connection(api: TestClient, browser: TestClient, google: FakeGoogle, db: Session) -> None:
    params, state = start(api)
    r = callback(browser, state)
    assert r.status_code == 200 and "Gmail is connected" in r.text

    # exactly two Google calls, in this order: token exchange, then the profile (the address)
    assert [(q.method, str(q.url)) for q in google.requests] == [("POST", TOKEN_URL), ("GET", PROFILE_URL)]
    form = google.form(google.calls("token")[0])
    assert form["grant_type"] == "authorization_code" and form["code"] == AUTH_CODE
    assert form["client_id"] == CLIENT_ID and form["client_secret"] == CLIENT_SECRET
    assert form["redirect_uri"] == params["redirect_uri"]
    # PKCE: the verifier sent now hashes to the challenge sent in the authorization URL
    challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=")
    assert challenge.decode() == params["code_challenge"]
    assert google.calls("profile")[0].headers["authorization"] == f"Bearer {ACCESS_TOKEN}"
    assert google.calls("revoke") == []

    acc = account(db)
    assert acc is not None
    assert (acc.google_email, acc.status, acc.granted_scopes) == ("me@example.com", "connected", [SCOPE_READONLY])
    assert acc.history_id is None  # no sync in J2: the cursor is not touched
    assert acc.refresh_token_encrypted.startswith("v1.") and REFRESH_TOKEN not in acc.refresh_token_encrypted
    assert decrypt_stored_token(db) == REFRESH_TOKEN


def test_status_before_and_after_the_connection(api: TestClient, browser: TestClient) -> None:
    before = api.get("/api/v1/gmail/status").json()
    assert (before["enabled"], before["configured"], before["state"]) == (True, True, "disconnected")
    assert before["google_email"] is None and before["pending_flow"]["active"] is False
    assert before["redirect_uri"] == "http://localhost:8000/api/v1/gmail/oauth/callback"

    start(api)
    assert api.get("/api/v1/gmail/status").json()["pending_flow"]["active"] is True
    connect(api, browser)
    after = api.get("/api/v1/gmail/status").json()
    assert after["state"] == "connected" and after["google_email"] == "me@example.com"
    assert after["granted_scopes"] == [SCOPE_READONLY]
    assert after["pending_flow"] == {"active": False, "expires_at": None}
    assert after["last_oauth_result"]["ok"] is True and after["last_oauth_result"]["code"] == "connected"
    assert set(after) == {"enabled", "configured", "state", "google_email", "granted_scopes", "connected_at",
                          "token_updated_at", "last_error_code", "last_error_at", "reauth_required", "message", "pending_flow",
                          "last_oauth_result",
                          "redirect_uri", "sync"}  # J3c-1: `sync` is the only addition (additive, compatible)


def test_status_when_gmail_is_disabled(client: TestClient) -> None:
    s = client.get("/api/v1/gmail/status").json()
    assert (s["enabled"], s["configured"], s["state"]) == (False, False, "disconnected")


def test_access_token_and_profile_extras_are_not_stored(
    api: TestClient, browser: TestClient, engine: Engine
) -> None:
    connect(api, browser)
    with engine.connect() as conn:
        dump = "\n".join(str(r) for t in ("gmail_accounts", "gmail_sync_runs", "emails", "email_drafts")
                         for r in conn.execute(text(f"SELECT * FROM {t}")))
    for secret in (ACCESS_TOKEN, REFRESH_TOKEN, AUTH_CODE, CLIENT_SECRET, "4242", "777"):
        assert secret not in dump  # no access token, plaintext refresh token, code, secret, counts, history id
    cols = {r[1] for r in engine.connect().execute(text("PRAGMA table_info(gmail_accounts)"))}
    assert not {c for c in cols if "access" in c}


def test_second_connection_attempt_is_refused_while_connected(api: TestClient, browser: TestClient) -> None:
    connect(api, browser)
    r = api.post("/api/v1/gmail/oauth/start")
    assert r.status_code == 409 and r.json() == {"detail": "already_connected"}
    assert api.get("/api/v1/gmail/status").json()["pending_flow"]["active"] is False  # no flow was created


def test_reauthorisation_of_the_same_account_after_needs_reauth(
    api: TestClient, browser: TestClient, db: Session, google: FakeGoogle
) -> None:
    connect(api, browser)
    acc = account(db)
    assert acc is not None
    first_connected_at, first_token_at = acc.connected_at, acc.token_updated_at
    db.execute(text("UPDATE gmail_accounts SET status='needs_reauth', last_error_code='invalid_grant'"))
    db.commit()
    google.token_json = {**google.token_json, "refresh_token": "1//NEW-refresh-token-after-reauth"}

    _, state = start(api)  # allowed: the account needs a new consent
    assert callback(browser, state).status_code == 200
    db.expire_all()
    acc = account(db)
    assert acc is not None
    assert acc.status == "connected" and acc.last_error_code is None
    assert acc.connected_at == first_connected_at and acc.token_updated_at > first_token_at
    assert decrypt_stored_token(db) == "1//NEW-refresh-token-after-reauth"
    assert db.execute(text("SELECT count(*) FROM gmail_accounts")).scalar_one() == 1


def test_reauthorisation_with_another_google_account_is_refused_and_revoked(
    api: TestClient, browser: TestClient, db: Session, google: FakeGoogle
) -> None:
    connect(api, browser)
    db.execute(text("UPDATE gmail_accounts SET status='needs_reauth'"))
    db.commit()
    google.profile_json = {"emailAddress": "someone.else@example.com"}
    google.token_json = {**google.token_json, "refresh_token": "1//OTHER-ACCOUNT-refresh"}
    _, state = start(api)
    r = callback(browser, state)
    assert r.status_code == 400 and "account_mismatch" in r.text
    assert google.form(google.calls("revoke")[-1])["token"] == "1//OTHER-ACCOUNT-refresh"
    db.expire_all()
    acc = account(db)
    assert acc is not None and acc.google_email == "me@example.com" and acc.status == "needs_reauth"
    assert decrypt_stored_token(db) == REFRESH_TOKEN  # the stored connection was not replaced


# --------------------------------------------------------------------------------------- expected account
def test_expected_email_is_enforced_case_insensitively(
    api: TestClient, browser: TestClient, monkeypatch: pytest.MonkeyPatch, google: FakeGoogle, db: Session
) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("GMAIL_EXPECTED_EMAIL", "ME@example.com")
    get_settings.cache_clear()
    connect(api, browser)  # the profile returns Me@Example.com
    assert account(db) is not None


def test_unexpected_google_account_is_rejected_and_revoked(
    api: TestClient, browser: TestClient, monkeypatch: pytest.MonkeyPatch, google: FakeGoogle, db: Session
) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("GMAIL_EXPECTED_EMAIL", "only.me@example.com")
    get_settings.cache_clear()
    _, state = start(api)
    r = callback(browser, state)
    assert r.status_code == 400 and "account_mismatch" in r.text
    assert google.form(google.calls("revoke")[0])["token"] == REFRESH_TOKEN
    assert account(db) is None


# ------------------------------------------------------------------------------------ Google error handling
def test_user_denied_consent(api: TestClient, browser: TestClient, google: FakeGoogle, db: Session) -> None:
    _, state = start(api)
    r = callback(browser, state, code=None, error="access_denied")
    assert r.status_code == 400 and "access_denied" in r.text and "Access was not granted" in r.text
    assert google.requests == [] and account(db) is None
    again = callback(browser, state)  # the state was consumed by the (valid) denial callback
    assert "invalid_state" in again.text and google.requests == []
    assert api.get("/api/v1/gmail/status").json()["last_oauth_result"]["code"] == "access_denied"


def test_other_google_authorization_errors(api: TestClient, browser: TestClient, google: FakeGoogle) -> None:
    _, state = start(api)
    r = callback(browser, state, code=None, error="invalid_scope")
    assert r.status_code == 400 and "google_error" in r.text and "invalid_scope" not in r.text
    assert google.requests == []


def test_missing_code_is_an_invalid_request(api: TestClient, browser: TestClient, google: FakeGoogle) -> None:
    _, state = start(api)
    r = callback(browser, state, code=None)
    assert r.status_code == 400 and "invalid_request" in r.text and google.requests == []


@pytest.mark.parametrize(("status", "body", "expected"), [
    (400, {"error": "invalid_grant", "error_description": "Bad Request"}, "invalid_grant"),
    (401, {"error": "invalid_client"}, "client_misconfigured"),
    (400, {"error": "unauthorized_client"}, "client_misconfigured"),
    (400, {"error": "redirect_uri_mismatch"}, "redirect_uri_mismatch"),
    (400, {"error": "invalid_request"}, "google_error"),
    (400, {"error": {"nested": 1}}, "google_error"),
    (400, ["not", "an", "object"], "google_error"),
    (500, {"error": "backend_error"}, "google_unavailable"),
    (503, {}, "google_unavailable"),
    (429, {"error": "rate_limit_exceeded"}, "google_unavailable"),
])
def test_token_endpoint_errors_become_fixed_codes(
    api: TestClient, browser: TestClient, google: FakeGoogle, db: Session,
    status: int, body: Any, expected: str,
) -> None:
    google.token_status, google.token_json = status, body
    _, state = start(api)
    r = callback(browser, state)
    assert r.status_code == 400 and f"Reference: {expected}" in r.text
    assert "Bad Request" not in r.text  # Google's text is never displayed
    assert len(google.calls("token")) == 1  # an authorization code is never retried
    assert google.calls("revoke") == [] and google.calls("profile") == []  # no grant was obtained
    assert account(db) is None


@pytest.mark.parametrize("exc", [httpx.ConnectTimeout("t"), httpx.ConnectError("c"), httpx.ReadTimeout("r")])
def test_network_failures_on_the_token_exchange(
    api: TestClient, browser: TestClient, google: FakeGoogle, exc: Exception, db: Session
) -> None:
    google.raise_on["token"] = exc
    _, state = start(api)
    r = callback(browser, state)
    assert r.status_code == 400 and "google_unavailable" in r.text and account(db) is None


@pytest.mark.parametrize("token_json", [
    {"refresh_token": REFRESH_TOKEN, "scope": SCOPE_READONLY, "token_type": "Bearer"},  # no access token
    {"access_token": "", "refresh_token": REFRESH_TOKEN, "token_type": "Bearer"},
    {"access_token": ACCESS_TOKEN, "refresh_token": REFRESH_TOKEN, "token_type": "MAC"},
    {"access_token": ACCESS_TOKEN, "refresh_token": REFRESH_TOKEN},  # no token_type
    {"access_token": ACCESS_TOKEN, "refresh_token": 12345, "token_type": "Bearer"},
])
def test_malformed_token_responses_are_rejected(
    api: TestClient, browser: TestClient, google: FakeGoogle, token_json: Any, db: Session
) -> None:
    google.token_json = token_json
    _, state = start(api)
    assert "invalid_response" in callback(browser, state).text and account(db) is None


def test_non_json_token_response(api: TestClient, browser: TestClient, google: FakeGoogle, db: Session) -> None:
    google.token_raw = b"<html>oops</html>"
    _, state = start(api)
    assert "invalid_response" in callback(browser, state).text and account(db) is None


def test_missing_refresh_token_is_refused_and_the_access_revoked(
    api: TestClient, browser: TestClient, google: FakeGoogle, db: Session
) -> None:
    google.token_json = {k: v for k, v in google.token_json.items() if k != "refresh_token"}
    _, state = start(api)
    r = callback(browser, state)
    assert "missing_refresh_token" in r.text and account(db) is None
    assert google.form(google.calls("revoke")[0])["token"] == ACCESS_TOKEN
    assert google.calls("profile") == []


@pytest.mark.parametrize(("status", "body", "expected"), [
    (403, {"error": {"status": "PERMISSION_DENIED"}}, "gmail_api_forbidden"),
    (401, {}, "gmail_api_forbidden"),
    (500, {}, "google_unavailable"),
    (429, {}, "google_unavailable"),
    (404, {}, "google_error"),
    (200, {}, "invalid_response"),
    (200, {"emailAddress": 12}, "invalid_response"),
    (200, {"emailAddress": "no-at-sign"}, "invalid_response"),
    (200, {"emailAddress": "a b@c.d"}, "invalid_response"),
    (200, ["x"], "invalid_response"),
])
def test_profile_failures_store_nothing_and_revoke_the_grant(
    api: TestClient, browser: TestClient, google: FakeGoogle, db: Session, status: int, body: Any, expected: str
) -> None:
    google.profile_status, google.profile_json = status, body
    _, state = start(api)
    r = callback(browser, state)
    assert r.status_code == 400 and f"Reference: {expected}" in r.text
    assert account(db) is None
    assert google.form(google.calls("revoke")[0])["token"] == REFRESH_TOKEN


def test_profile_network_failure(api: TestClient, browser: TestClient, google: FakeGoogle, db: Session) -> None:
    google.raise_on["profile"] = httpx.ReadTimeout("slow")
    _, state = start(api)
    assert "google_unavailable" in callback(browser, state).text and account(db) is None
    assert len(google.calls("revoke")) == 1


def test_storage_failure_revokes_and_stores_nothing(
    api: TestClient, browser: TestClient, google: FakeGoogle, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: Any, plaintext: str, **kw: Any) -> str:
        raise RuntimeError(f"cannot encrypt {plaintext}")  # even a message carrying the secret must not leak

    monkeypatch.setattr("app.services.gmail_connection_service.TokenCipher.encrypt", boom)
    _, state = start(api)
    r = callback(browser, state)
    assert "storage_error" in r.text and REFRESH_TOKEN not in r.text
    assert account(db) is None
    assert google.form(google.calls("revoke")[0])["token"] == REFRESH_TOKEN


# --------------------------------------------------------------------------------------------- scope check
def test_absent_scope_field_means_exactly_the_requested_scope(
    api: TestClient, browser: TestClient, google: FakeGoogle, db: Session
) -> None:
    """RFC 6749 5.1: `scope` may be omitted when identical to the request. Nothing else can then be granted."""
    google.token_json = {k: v for k, v in google.token_json.items() if k != "scope"}
    connect(api, browser)
    acc = account(db)
    assert acc is not None and acc.granted_scopes == [SCOPE_READONLY]


@pytest.mark.parametrize("scope", [
    f"{SCOPE_READONLY} https://www.googleapis.com/auth/gmail.send",
    f"{SCOPE_READONLY} https://www.googleapis.com/auth/gmail.modify",
    f"{SCOPE_READONLY} https://www.googleapis.com/auth/gmail.compose",
    f"https://www.googleapis.com/auth/gmail.compose {SCOPE_READONLY}",
    f"{SCOPE_READONLY} https://mail.google.com/",
    f"{SCOPE_READONLY} openid",
    f"{SCOPE_READONLY} https://www.googleapis.com/auth/userinfo.email",
    f"{SCOPE_READONLY} {SCOPE_READONLY}x",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.metadata",
    "",
    "   ",
    123,
    ["a"],
])
def test_any_scope_other_than_exactly_read_only_is_refused_and_revoked(
    api: TestClient, browser: TestClient, google: FakeGoogle, db: Session, scope: Any
) -> None:
    google.token_json = {**google.token_json, "scope": scope}
    _, state = start(api)
    r = callback(browser, state)
    assert r.status_code == 400 and "scope_mismatch" in r.text
    assert account(db) is None
    assert google.calls("profile") == []  # the access token is not even used
    assert google.form(google.calls("revoke")[0])["token"] == REFRESH_TOKEN


def test_scope_order_and_duplicates_do_not_matter(
    api: TestClient, browser: TestClient, google: FakeGoogle, db: Session
) -> None:
    google.token_json = {**google.token_json, "scope": f"  {SCOPE_READONLY}   {SCOPE_READONLY} "}
    connect(api, browser)
    assert account(db) is not None
