"""J2 configuration: OAuth settings, redirect-URI coherence, single-worker enforcement."""
from urllib.parse import urlsplit

import pytest
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import DEFAULT_GMAIL_REDIRECT_URI, GMAIL_OAUTH_CALLBACK_SUFFIX
from app.gmail import single_worker
from app.gmail.crypto import generate_key
from app.gmail.single_worker import (
    SingleWorkerError,
    SingleWorkerGuard,
    check_worker_count,
)
from app.main import app, create_app

from .conftest import TEST_API_TOKEN, make_settings
from .fakes_google import CLIENT_ID, CLIENT_SECRET


def gmail_settings(**overrides: object):
    base = {"gmail_enabled": True, "gmail_token_encryption_key": generate_key(), "api_access_token": TEST_API_TOKEN,
            "gmail_oauth_client_id": CLIENT_ID, "gmail_oauth_client_secret": CLIENT_SECRET}
    base.update(overrides)
    return make_settings(**base)


# ----------------------------------------------------------------------------------- required settings
def test_enabling_gmail_requires_the_oauth_client() -> None:
    with pytest.raises(ValidationError, match="GMAIL_OAUTH_CLIENT_ID and GMAIL_OAUTH_CLIENT_SECRET"):
        make_settings(gmail_enabled=True, gmail_token_encryption_key=generate_key(), api_access_token=TEST_API_TOKEN)
    with pytest.raises(ValidationError, match="GMAIL_OAUTH_CLIENT_SECRET"):
        gmail_settings(gmail_oauth_client_secret="  ")
    with pytest.raises(ValidationError, match="GMAIL_OAUTH_CLIENT_ID"):
        gmail_settings(gmail_oauth_client_id="")
    assert gmail_settings().gmail_enabled


def test_oauth_settings_are_optional_when_gmail_is_off() -> None:
    s = make_settings()
    assert s.gmail_oauth_client_id is None and s.gmail_oauth_client_secret is None
    assert s.gmail_oauth_redirect_uri == DEFAULT_GMAIL_REDIRECT_URI and s.gmail_expected_email is None
    assert s.gmail_oauth_flow_ttl_seconds == 600


def test_the_client_secret_is_hidden_everywhere() -> None:
    s = gmail_settings()
    for rendered in (repr(s), str(s), s.model_dump_json(), str(s.model_dump())):
        assert CLIENT_SECRET not in rendered
    with pytest.raises(ValidationError) as err:
        gmail_settings(gmail_oauth_redirect_uri="ftp://x", gmail_oauth_client_secret=CLIENT_SECRET)
    assert CLIENT_SECRET not in str(err.value)


@pytest.mark.parametrize("ttl", [0, 59, 901, -1])
def test_flow_ttl_bounds(ttl: int) -> None:
    with pytest.raises(ValidationError):
        make_settings(gmail_oauth_flow_ttl_seconds=ttl)


def test_blank_expected_email_means_none() -> None:
    assert make_settings(gmail_expected_email="  ").gmail_expected_email is None


# ------------------------------------------------------------------------------------ redirect URI rules
@pytest.mark.parametrize("uri", [
    "http://localhost:8000/api/v1/gmail/oauth/callback",
    "http://127.0.0.1:8000/api/v1/gmail/oauth/callback",
    "http://[::1]:8000/api/v1/gmail/oauth/callback",
    "http://localhost:8123/api/v1/gmail/oauth/callback",
    "https://jobhunter.example.ts.net/api/v1/gmail/oauth/callback",
])
def test_valid_redirect_uris(uri: str) -> None:
    assert gmail_settings(gmail_oauth_redirect_uri=uri).gmail_oauth_redirect_uri == uri


@pytest.mark.parametrize("uri", [
    "http://example.com/api/v1/gmail/oauth/callback",  # http only for loopback hosts
    "http://100.64.0.1:8000/api/v1/gmail/oauth/callback",  # a Tailscale address is not accepted by Google
    "ftp://localhost/api/v1/gmail/oauth/callback",
    "localhost:8000/api/v1/gmail/oauth/callback",
    "/api/v1/gmail/oauth/callback",
    "http://localhost:8000/api/v1/gmail/oauth/callback/",  # trailing slash: not the mounted route
    "http://localhost:8000/api/v1/gmail/oauth/callback?x=1",
    "http://localhost:8000/api/v1/gmail/oauth/callback#frag",
    "http://user:pw@localhost:8000/api/v1/gmail/oauth/callback",
    "http://localhost:8000/gmail/oauth/callback",  # wrong prefix
    "http://localhost:8000/api/v1/gmail/oauth/other",
    "http://localhost:99999/api/v1/gmail/oauth/callback",
    "http://localhost:abc/api/v1/gmail/oauth/callback",
    "",
])
def test_invalid_redirect_uris_are_rejected_at_startup(uri: str) -> None:
    with pytest.raises(ValidationError, match="GMAIL_OAUTH_REDIRECT_URI"):
        gmail_settings(gmail_oauth_redirect_uri=uri)


def test_redirect_uri_is_not_validated_while_gmail_is_off() -> None:
    assert make_settings(gmail_oauth_redirect_uri="garbage").gmail_oauth_redirect_uri == "garbage"


def test_redirect_uri_follows_the_api_prefix() -> None:
    s = gmail_settings(api_prefix="/v2", gmail_oauth_redirect_uri="http://localhost:8000/v2" + GMAIL_OAUTH_CALLBACK_SUFFIX)
    assert s.gmail_callback_path == "/v2/gmail/oauth/callback"
    with pytest.raises(ValidationError, match="mounted callback route"):
        gmail_settings(api_prefix="/v2")  # the default URI still says /api/v1


def test_the_default_redirect_uri_is_the_route_the_app_really_mounts() -> None:
    """The three things that must agree: the setting, the mounted route, and what Google Console must contain."""
    mounted = {ctx.path for ctx in iter_route_contexts(app.routes)}  # type: ignore[attr-defined]
    default_path = urlsplit(DEFAULT_GMAIL_REDIRECT_URI).path
    assert default_path in mounted
    assert gmail_settings().gmail_callback_path == default_path == "/api/v1/gmail/oauth/callback"
    assert urlsplit(DEFAULT_GMAIL_REDIRECT_URI).netloc == "localhost:8000"


def test_status_shows_the_exact_uri_to_register_in_google_cloud_console(api: TestClient) -> None:
    assert api.get("/api/v1/gmail/status").json()["redirect_uri"] == DEFAULT_GMAIL_REDIRECT_URI


# ------------------------------------------------------------------------------------- single worker
@pytest.mark.parametrize("value", ["2", "4", " 3 ", "10"])
def test_more_than_one_configured_worker_is_an_explicit_error(value: str) -> None:
    with pytest.raises(SingleWorkerError, match="single worker"):
        check_worker_count({"WEB_CONCURRENCY": value})


@pytest.mark.parametrize("value", [None, "", "1", " 1 "])
def test_one_worker_is_fine(value: str | None) -> None:
    check_worker_count({} if value is None else {"WEB_CONCURRENCY": value})


def test_a_non_numeric_worker_count_is_refused() -> None:
    with pytest.raises(SingleWorkerError):
        check_worker_count({"WEB_CONCURRENCY": "many"})


def test_the_application_refuses_to_start_with_several_workers(
    gmail_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    with pytest.raises(SingleWorkerError):
        create_app()


def test_worker_count_is_ignored_while_gmail_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEB_CONCURRENCY", "4")
    create_app()  # scoring/collection never needed a single worker for correctness here


def test_the_lock_admits_exactly_one_holder(tmp_path) -> None:
    path = tmp_path / "x.lock"
    first, second = SingleWorkerGuard(path), SingleWorkerGuard(path)
    first.acquire()
    with pytest.raises(SingleWorkerError, match="another JobHunter process"):
        second.acquire()
    first.release()
    second.acquire()  # released: now free
    second.release()
    with SingleWorkerGuard(path):
        pass


def test_a_second_process_cannot_hold_the_lock(tmp_path) -> None:
    import subprocess
    import sys

    path = tmp_path / "p.lock"
    code = ("import sys; from pathlib import Path; from app.gmail.single_worker import SingleWorkerGuard, "
            "SingleWorkerError\ntry:\n SingleWorkerGuard(Path(sys.argv[1])).acquire()\nexcept SingleWorkerError:\n"
            " sys.exit(42)\n")
    with SingleWorkerGuard(path):
        refused = subprocess.run([sys.executable, "-c", code, str(path)], capture_output=True, timeout=30, check=False)
    assert refused.returncode == 42
    assert subprocess.run([sys.executable, "-c", code, str(path)], capture_output=True, timeout=30, check=False).returncode == 0


def test_startup_fails_loudly_when_another_worker_holds_the_lock(gmail_env: dict[str, str]) -> None:
    other = SingleWorkerGuard(single_worker.LOCK_PATH)
    other.acquire()
    try:
        with pytest.raises(SingleWorkerError), TestClient(create_app()):
            pass
    finally:
        other.release()
    with TestClient(create_app()):  # free again: starts normally
        pass
    with TestClient(create_app()):  # and the lock was released at shutdown
        pass


def test_gmail_disabled_never_touches_the_lock(tmp_path) -> None:
    other = SingleWorkerGuard(single_worker.LOCK_PATH)
    other.acquire()
    try:
        with TestClient(create_app()):  # Gmail is off: no lock needed, no failure
            pass
    finally:
        other.release()
