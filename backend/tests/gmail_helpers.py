"""Shared helpers for the Gmail OAuth tests."""
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_oauth_flow_store
from app.core.config import get_settings
from app.gmail.crypto import TokenCipher
from app.models import GmailAccount

from .fakes_google import AUTH_CODE

CALLBACK = "/api/v1/gmail/oauth/callback"


def start(api: TestClient, **kw: Any) -> tuple[dict[str, str], str]:
    """POST /oauth/start; returns (authorization-URL query parameters, state)."""
    r = api.post("/api/v1/gmail/oauth/start", **kw)
    assert r.status_code == 200, r.text
    params = {k: v[0] for k, v in parse_qs(urlsplit(r.json()["authorization_url"]).query).items()}
    return params, params["state"]


def callback(browser: TestClient, state: str | None, code: str | None = AUTH_CODE, **extra: str) -> Any:
    params = {k: v for k, v in {"state": state, "code": code, **extra}.items() if v is not None}
    return browser.get(CALLBACK, params=params)


def connect(api: TestClient, browser: TestClient) -> Any:
    _, state = start(api)
    r = callback(browser, state)
    assert r.status_code == 200, r.text
    return r


def account(db: Session) -> GmailAccount | None:
    return db.scalars(select(GmailAccount)).first()


def decrypt_stored_token(db: Session) -> str:
    acc = account(db)
    assert acc is not None
    key = get_settings().gmail_token_encryption_key
    assert key is not None
    return TokenCipher.from_encoded_key(key.get_secret_value()).decrypt(acc.refresh_token_encrypted)


def live_flow_secrets() -> tuple[str, str]:
    state, verifier = get_oauth_flow_store().secret_values()
    return state, verifier
