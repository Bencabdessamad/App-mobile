"""J0 security: the single personal API token protects every private route (fail closed)."""

import hmac
import logging
import re
import uuid
from collections.abc import Iterator

import pytest
from fastapi import APIRouter
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api import security
from app.api.router import api_router
from app.core.config import Settings, get_settings
from app.gmail.crypto import generate_key
from app.main import app, create_app

from .conftest import AUTH_HEADERS, TEST_API_TOKEN, make_settings

OAUTH_CALLBACK = "/api/v1/gmail/oauth/callback"
# The only public routes: liveness, and the Google redirect target (guarded by loopback + state + PKCE, see
# test_gmail_oauth_security.py). Everything else needs the API token.
PUBLIC_PATHS = {"/health"}
PUBLIC_ROUTES = PUBLIC_PATHS | {OAUTH_CALLBACK}
DUMMY = str(uuid.uuid4())


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", DUMMY, path)


def _all_routes(application: object) -> list[tuple[str, str]]:
    """Every (METHOD, path) the application can serve, nested routers included."""
    out = []
    for ctx in iter_route_contexts(application.routes):  # type: ignore[attr-defined]
        for method in sorted(ctx.methods or ()):
            if method not in ("HEAD", "OPTIONS"):
                out.append((method, ctx.path))
    return out


# ---- every private route is protected ------------------------------------------------------------------
def test_every_route_requires_the_token_except_the_public_allowlist(
    anon_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    routes = _all_routes(app)
    assert len(routes) >= 18  # the whole API is enumerated, not an empty list
    # cross-check with FastAPI's public schema (served only in debug mode): nothing may be missing
    monkeypatch.setenv("DEBUG", "true")
    get_settings.cache_clear()
    with TestClient(create_app()) as dbg:
        schema = dbg.get("/openapi.json").json()["paths"]
    documented = {(m.upper(), p) for p, ops in schema.items() for m in ops}
    assert documented <= set(routes) | {("GET", "/docs")}, documented - set(routes)
    monkeypatch.delenv("DEBUG")
    get_settings.cache_clear()
    checked = 0
    for method, path in routes:
        if path in PUBLIC_ROUTES:
            continue
        r = anon_client.request(method, _concrete(path))
        assert r.status_code == 401, f"{method} {path} answered {r.status_code} without a token"
        assert r.headers["www-authenticate"] == "Bearer"
        checked += 1
    assert checked >= 20  # includes the 3 private Gmail routes
    assert {p for _, p in routes if p in PUBLIC_ROUTES} == PUBLIC_ROUTES  # and both public routes really exist
    assert {p for _, p in routes if "gmail" in p and p != OAUTH_CALLBACK} >= {
        "/api/v1/gmail/oauth/start", "/api/v1/gmail/status", "/api/v1/gmail/disconnect"}


def test_nothing_unexpected_is_exposed_outside_the_private_prefix() -> None:
    """Outside /api/ only the allowlist exists: no docs, no static mounts, no forgotten debug route."""
    outside = {path for _, path in _all_routes(app) if not path.startswith("/api/")}
    assert outside == PUBLIC_PATHS
    assert {p for _, p in _all_routes(app) if p.startswith("/api/") and p in PUBLIC_ROUTES} == {OAUTH_CALLBACK}


def test_a_future_route_added_to_the_private_router_is_protected_by_default() -> None:
    probe = APIRouter()

    @probe.get("/future-private-route")
    def _future() -> dict[str, str]:  # a route written later, with no auth code of its own
        return {"secret": "data"}

    before = len(api_router.routes)
    api_router.include_router(probe)  # exactly how new route modules get registered
    try:
        application = create_app()
        with TestClient(application) as anon, TestClient(application, headers=AUTH_HEADERS) as authed:
            r = anon.get("/api/v1/future-private-route")
            assert r.status_code == 401 and "secret" not in r.text
            assert authed.get("/api/v1/future-private-route").json() == {"secret": "data"}
    finally:
        del api_router.routes[before:]


# ---- token handling --------------------------------------------------------------------------------
def test_valid_token_gives_access(anon_client: TestClient) -> None:
    assert anon_client.get("/api/v1/jobs", headers=AUTH_HEADERS).status_code == 200
    assert anon_client.get("/api/v1/jobs", headers={"Authorization": f"bearer {TEST_API_TOKEN}"}).status_code == 200


@pytest.mark.parametrize("header", [
    "", "Bearer", "Bearer ", "Bearer wrong-token", f"Basic {TEST_API_TOKEN}", TEST_API_TOKEN,
    f"Bearer {TEST_API_TOKEN}x", f"Bearer {TEST_API_TOKEN[:-1]}", f"Token {TEST_API_TOKEN}",
])
def test_bad_credentials_all_give_the_same_401(anon_client: TestClient, header: str) -> None:
    r = anon_client.get("/api/v1/jobs", headers={"Authorization": header} if header else {})
    assert r.status_code == 401
    assert r.json() == {"detail": "Invalid or missing API token"}
    assert TEST_API_TOKEN not in r.text


@pytest.mark.parametrize("query", ["token", "api_key", "access_token", "key"])
def test_the_token_is_never_accepted_in_the_url(anon_client: TestClient, query: str) -> None:
    assert anon_client.get(f"/api/v1/jobs?{query}={TEST_API_TOKEN}").status_code == 401


def test_comparison_is_constant_time(monkeypatch: pytest.MonkeyPatch, anon_client: TestClient) -> None:
    calls: list[tuple[bytes, bytes]] = []
    real = hmac.compare_digest

    def spy(a: bytes, b: bytes) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(security.hmac, "compare_digest", spy)
    anon_client.get("/api/v1/jobs", headers={"Authorization": "Bearer short"})
    anon_client.get("/api/v1/jobs", headers=AUTH_HEADERS)
    assert len(calls) == 2 and all(len(a) == len(b) == 32 for a, b in calls)  # hashed: no length side channel


def test_without_a_configured_token_the_api_fails_closed(monkeypatch: pytest.MonkeyPatch, anon_client: TestClient) -> None:
    monkeypatch.delenv("API_ACCESS_TOKEN")
    get_settings.cache_clear()
    r = anon_client.get("/api/v1/jobs", headers=AUTH_HEADERS)
    assert r.status_code == 503 and r.json() == {"detail": "API token not configured"}
    assert anon_client.get("/api/v1/jobs").status_code == 503
    assert anon_client.get("/health").status_code == 200


def test_startup_warns_when_the_token_is_missing(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.delenv("API_ACCESS_TOKEN")
    get_settings.cache_clear()
    # alembic's fileConfig (run by the migration tests) disables pre-existing loggers: re-enable ours
    monkeypatch.setattr(logging.getLogger("app.main"), "disabled", False)
    with caplog.at_level("WARNING"):
        create_app()
    assert "API_ACCESS_TOKEN is not set" in caplog.text


# ---- documentation endpoints ---------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_docs_are_disabled_outside_debug(anon_client: TestClient, path: str) -> None:
    assert anon_client.get(path).status_code == 404
    assert anon_client.get(path, headers=AUTH_HEADERS).status_code == 404


def test_docs_exist_only_in_debug_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEBUG", "true")
    get_settings.cache_clear()
    with TestClient(create_app()) as c:
        assert c.get("/docs").status_code == 200 and c.get("/openapi.json").status_code == 200
    monkeypatch.setenv("DEBUG", "false")
    get_settings.cache_clear()
    with TestClient(create_app()) as c:
        assert c.get("/docs").status_code == 404


# ---- configuration validation: secrets are validated and never echoed -------------------------------------
@pytest.mark.parametrize("bad", ["short", "x" * 31, "has space " + "y" * 40])
def test_weak_api_token_is_rejected_without_echoing_it(bad: str) -> None:
    with pytest.raises(ValidationError) as err:
        make_settings(api_access_token=bad)
    assert "API_ACCESS_TOKEN must be at least 32 characters" in str(err.value)
    assert bad.strip() not in str(err.value) or bad.strip() == ""  # the rejected value is not in the error


def test_blank_secrets_mean_not_configured() -> None:
    s = make_settings(api_access_token="  ", gmail_token_encryption_key="")
    assert s.api_access_token is None and s.gmail_token_encryption_key is None


def test_gmail_cannot_be_enabled_without_its_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError, match="requires GMAIL_TOKEN_ENCRYPTION_KEY"):
        make_settings(gmail_enabled=True, api_access_token=TEST_API_TOKEN)
    monkeypatch.delenv("API_ACCESS_TOKEN")
    with pytest.raises(ValidationError, match="requires API_ACCESS_TOKEN"):
        make_settings(gmail_enabled=True, gmail_token_encryption_key=generate_key())
    ok = make_settings(gmail_enabled=True, gmail_token_encryption_key=generate_key(), api_access_token=TEST_API_TOKEN,
                       gmail_oauth_client_id="cid.apps.googleusercontent.com", gmail_oauth_client_secret="s" * 24)
    assert ok.gmail_enabled


@pytest.mark.parametrize("bad", ["not base64 !!", "c2hvcnQ=", generate_key()[:-8]])
def test_invalid_encryption_key_is_rejected_without_echoing_it(bad: str) -> None:
    with pytest.raises(ValidationError) as err:
        make_settings(gmail_token_encryption_key=bad)
    assert "GMAIL_TOKEN_ENCRYPTION_KEY is invalid" in str(err.value)
    assert bad not in str(err.value)


def test_secrets_are_hidden_in_repr_and_dumps() -> None:
    key = generate_key()
    s: Settings = make_settings(api_access_token=TEST_API_TOKEN, gmail_token_encryption_key=key)
    for text in (repr(s), str(s), s.model_dump_json(), str(s.model_dump())):
        assert TEST_API_TOKEN not in text and key not in text


def test_secrets_never_appear_in_any_private_response(client: TestClient) -> None:
    for path in ("/api/v1/jobs", "/api/v1/profile", "/api/v1/scoring/stats", "/api/v1/discovery/sources"):
        r = client.get(path)
        assert TEST_API_TOKEN not in r.text and "Bearer" not in r.text
        assert TEST_API_TOKEN not in str(r.headers)


@pytest.fixture(autouse=True)
def _reset_settings() -> Iterator[None]:
    yield
    get_settings.cache_clear()
