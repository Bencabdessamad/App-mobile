"""J2 security: state, PKCE, loopback-only callback, no leaks, no extra Google surface."""
import io
import json
import logging
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker
from uvicorn.config import LOGGING_CONFIG

from app.api.deps import get_google_oauth_client, get_oauth_flow_store
from app.api.routes.gmail_callback import FORWARDING_HEADERS, is_loopback_peer
from app.core.config import get_settings
from app.core.database import get_db
from app.gmail import oauth
from app.gmail.oauth import (
    GoogleOAuthClient,
    OAuthFlowStore,
    code_challenge,
    new_code_verifier,
    new_state,
)
from app.main import _secret_values, app, create_app

from .conftest import AUTH_HEADERS, LOOPBACK
from .fakes_google import (
    ACCESS_TOKEN,
    AUTH_CODE,
    CLIENT_SECRET,
    REFRESH_TOKEN,
    FakeGoogle,
)
from .gmail_helpers import (
    CALLBACK,
    account,
    callback,
    connect,
    live_flow_secrets,
    start,
)

APP_DIR = Path(__file__).resolve().parent.parent / "app"
SENTINELS = (ACCESS_TOKEN, REFRESH_TOKEN, AUTH_CODE, CLIENT_SECRET)


# ------------------------------------------------------------------------------------------- PKCE primitives
def test_pkce_s256_matches_the_rfc_7636_test_vector() -> None:
    assert code_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == \
        "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_verifier_and_state_are_long_random_and_url_safe() -> None:
    verifiers = {new_code_verifier() for _ in range(200)}
    states = {new_state() for _ in range(200)}
    assert len(verifiers) == len(states) == 200  # no repetition
    for v in verifiers:
        assert 43 <= len(v) <= 128 and re.fullmatch(r"[A-Za-z0-9_-]+", v)  # RFC 7636 4.1
    for st in states:
        assert len(st) >= 43 and re.fullmatch(r"[A-Za-z0-9_-]+", st)  # >= 256 bits of entropy


def test_the_verifier_is_never_sent_to_the_browser_and_the_challenge_is_s256(api: TestClient) -> None:
    r = api.post("/api/v1/gmail/oauth/start")
    _, verifier = live_flow_secrets()
    assert verifier not in r.text
    params, _ = start(api)
    _, verifier = live_flow_secrets()
    assert params["code_challenge"] == code_challenge(verifier) != verifier
    assert params["code_challenge_method"] == "S256" and "plain" not in json.dumps(params)


# -------------------------------------------------------------------------------------------------- state
@pytest.mark.parametrize("make_state", [
    lambda real: None, lambda real: "", lambda real: "x", lambda real: real[:-1], lambda real: real + "a",
    lambda real: real.upper() if real.upper() != real else real.lower(), lambda real: "A" * 5000,
    lambda real: real + "\x00", lambda real: "é" * 40,
])
def test_a_callback_without_a_valid_state_is_always_refused(
    api: TestClient, browser: TestClient, google: FakeGoogle, db: Session, make_state: Any
) -> None:
    _, real = start(api)
    r = callback(browser, make_state(real))
    assert r.status_code == 400 and "invalid_state" in r.text
    assert google.requests == [] and account(db) is None  # a wrong state never reaches Google


def test_callback_with_no_flow_started(browser: TestClient, google: FakeGoogle) -> None:
    r = callback(browser, new_state())
    assert r.status_code == 400 and "invalid_state" in r.text and google.requests == []


def test_a_wrong_state_does_not_cancel_the_legitimate_flow(api: TestClient, browser: TestClient) -> None:
    _, state = start(api)
    for _ in range(5):
        assert callback(browser, new_state()).status_code == 400  # garbage from anyone able to reach the port
    assert api.get("/api/v1/gmail/status").json()["pending_flow"]["active"] is True
    assert callback(browser, state).status_code == 200


def test_a_state_is_single_use_even_after_success(api: TestClient, browser: TestClient, google: FakeGoogle) -> None:
    _, state = start(api)
    assert callback(browser, state).status_code == 200
    n = len(google.requests)
    replay = callback(browser, state)
    assert replay.status_code == 400 and "invalid_state" in replay.text and len(google.requests) == n


def test_a_state_is_consumed_even_when_google_fails(api: TestClient, browser: TestClient, google: FakeGoogle) -> None:
    google.token_status, google.token_json = 400, {"error": "invalid_grant"}
    _, state = start(api)
    assert "invalid_grant" in callback(browser, state).text
    google.token_status, google.token_json = 200, FakeGoogle().token_json
    assert "invalid_state" in callback(browser, state).text  # cannot be replayed with a fixed Google
    assert len(google.calls("token")) == 1


def test_an_expired_state_is_refused(api: TestClient, browser: TestClient, google: FakeGoogle) -> None:
    _, state = start(api)
    store = get_oauth_flow_store()
    real_clock = store._clock
    store._clock = lambda: real_clock() + timedelta(seconds=601)
    assert api.get("/api/v1/gmail/status").json()["pending_flow"]["active"] is False
    r = callback(browser, state)
    assert r.status_code == 400 and "invalid_state" in r.text and google.requests == []


def test_a_state_just_before_expiry_still_works(api: TestClient, browser: TestClient) -> None:
    _, state = start(api)
    store = get_oauth_flow_store()
    real_clock = store._clock
    store._clock = lambda: real_clock() + timedelta(seconds=590)
    assert callback(browser, state).status_code == 200


def test_state_comparison_is_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[bytes, bytes]] = []
    real = oauth.hmac.compare_digest

    def spy(a: Any, b: Any) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(oauth.hmac, "compare_digest", spy)
    store = OAuthFlowStore()
    flow = store.start(ttl_seconds=60, redirect_uri="http://localhost:8000/x")
    assert store.consume("nope") is None and calls
    assert store.consume(flow.state) == flow


def test_only_one_flow_exists_at_a_time() -> None:
    store = OAuthFlowStore()
    a = store.start(ttl_seconds=60, redirect_uri="u")
    b = store.start(ttl_seconds=60, redirect_uri="u")
    assert store.consume(a.state) is None  # replaced
    assert store.consume(b.state) == b and store.consume(b.state) is None


def test_the_state_store_never_exposes_secrets_in_repr() -> None:
    store = OAuthFlowStore()
    flow = store.start(ttl_seconds=60, redirect_uri="u")
    assert flow.state not in repr(flow) and flow.code_verifier not in repr(flow)


# ------------------------------------------------------------------------------ the callback is loopback-only
@pytest.mark.parametrize(("host", "expected"), [
    ("127.0.0.1", True), ("127.8.9.10", True), ("::1", True), ("::ffff:127.0.0.1", True), ("0:0:0:0:0:0:0:1", True),
    ("10.0.0.5", False), ("192.168.1.20", False), ("100.64.12.1", False), ("203.0.113.7", False),
    ("::ffff:10.0.0.1", False), ("fe80::1", False), ("2001:db8::1", False), ("0.0.0.0", False), ("::", False),
    ("localhost", False), ("testclient", False), ("", False), (None, False), ("127.0.0.1.evil.com", False),
])
def test_loopback_detection(host: str | None, expected: bool) -> None:
    assert is_loopback_peer(host) is expected


def _client(peer: tuple[str, int], host: str = "localhost:8000") -> TestClient:
    return TestClient(app, base_url=f"http://{host}", client=peer, follow_redirects=False)


@pytest.mark.parametrize("peer", ["203.0.113.9", "100.101.102.103", "192.168.0.9", "10.1.2.3", "2001:db8::5",
                                  "testclient"])
def test_a_non_loopback_peer_is_refused_and_does_not_consume_the_flow(
    api: TestClient, google: FakeGoogle, peer: str
) -> None:
    _, state = start(api)
    r = callback(_client((peer, 5000)), state)
    assert r.status_code == 400 and "invalid_state" in r.text and google.requests == []
    assert callback(_client(LOOPBACK), state).status_code == 200  # the flow survived the stranger


@pytest.mark.parametrize("peer", ["127.0.0.1", "::1", "::ffff:127.0.0.1"])
def test_loopback_peers_ipv4_and_ipv6_are_accepted(api: TestClient, peer: str) -> None:
    _, state = start(api)
    assert callback(_client((peer, 5000)), state).status_code == 200


@pytest.mark.parametrize("header", sorted(FORWARDING_HEADERS))
@pytest.mark.parametrize("peer", ["127.0.0.1", "203.0.113.9"])
def test_forwarding_headers_are_never_proof_of_loopback(
    api: TestClient, google: FakeGoogle, header: str, peer: str
) -> None:
    """A request carrying ANY proxy header is refused, whatever the peer and whatever the header claims."""
    _, state = start(api)
    for claimed in ("127.0.0.1", "::1", "8.8.8.8"):
        r = _client((peer, 5000)).get(CALLBACK, params={"state": state, "code": AUTH_CODE},
                                      headers={header: claimed})
        assert r.status_code == 400 and "invalid_state" in r.text
    assert google.requests == []
    assert callback(_client(LOOPBACK), state).status_code == 200


@pytest.mark.parametrize("host", ["127.0.0.1:8000", "localhost", "localhost:9000", "evil.example", "100.64.0.1:8000"])
def test_the_host_header_must_be_the_registered_redirect_host(api: TestClient, google: FakeGoogle, host: str) -> None:
    _, state = start(api)
    r = callback(_client(LOOPBACK, host), state)
    assert r.status_code == 400 and google.requests == []


def test_callback_is_refused_when_gmail_is_disabled(browser: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GMAIL_ENABLED", "false")
    get_settings.cache_clear()
    r = callback(browser, new_state())
    assert r.status_code == 400 and "invalid_state" in r.text  # no hint that Gmail exists but is off


def test_the_callback_is_public_but_every_other_gmail_route_needs_the_token(
    api: TestClient, browser: TestClient
) -> None:
    anon = TestClient(app, base_url="http://localhost:8000", client=LOOPBACK)
    _, state = start(api)
    assert callback(anon, state).status_code == 200  # no Authorization header at all
    for method, path in (("POST", "/api/v1/gmail/oauth/start"), ("GET", "/api/v1/gmail/status"),
                         ("POST", "/api/v1/gmail/disconnect")):
        assert anon.request(method, path).status_code == 401
        assert anon.request(method, path, headers={"Authorization": "Bearer wrong"}).status_code == 401


# ------------------------------------------------------------------------------- the callback page itself
EXTERNAL = re.compile(r"(?i)(<script|<link|<img|<iframe|<object|<embed|<form|<base|@import|url\(|src\s*=|href\s*=|https?://)")


@pytest.mark.parametrize("case", ["ok", "bad_state", "google_error", "scope"])
def test_the_callback_page_loads_nothing_external_and_is_locked_down(
    api: TestClient, browser: TestClient, google: FakeGoogle, case: str
) -> None:
    if case == "scope":
        google.token_json = {**google.token_json, "scope": "https://mail.google.com/"}
    if case == "google_error":
        google.token_status, google.token_json = 400, {"error": "invalid_grant"}
    state = start(api)[1] if case != "bad_state" else "bogus"
    r = callback(browser, state)
    assert r.status_code == (200 if case == "ok" else 400)
    assert r.headers["content-type"].startswith("text/html")
    assert not EXTERNAL.search(r.text), r.text
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "script-src" not in csp and "frame-ancestors 'none'" in csp
    assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-content-type-options"] == "nosniff"


def test_the_callback_never_echoes_its_parameters(api: TestClient, browser: TestClient) -> None:
    _, state = start(api)
    payload = "<script>alert(1)</script>"
    r = browser.get(CALLBACK, params={"state": state, "code": AUTH_CODE, "error": payload, "extra": payload})
    assert payload not in r.text and "alert" not in r.text and AUTH_CODE not in r.text and state not in r.text
    r = browser.get(CALLBACK, params={"state": payload, "code": payload})
    assert payload not in r.text and "alert" not in r.text


@pytest.mark.parametrize("query", ["state=a&state=b", "code=a&code=b&state=x", "state=" + "a" * 50000,
                                   "code=" + "a" * 5000 + "&state=x", "state[]=x", "%ff=%fe"])
def test_odd_queries_give_a_plain_400_page_not_a_validation_error_echoing_values(
    api: TestClient, browser: TestClient, query: str
) -> None:
    start(api)
    r = browser.get(f"{CALLBACK}?{query}")
    assert r.status_code == 400 and r.headers["content-type"].startswith("text/html")
    assert "input" not in r.text and "detail" not in r.text


def test_repeated_state_parameter_cannot_smuggle_a_valid_state(api: TestClient, browser: TestClient) -> None:
    _, state = start(api)
    assert callback(browser, "x").status_code == 400
    r = browser.get(f"{CALLBACK}?state=junk&state={state}&code={AUTH_CODE}")
    assert r.status_code == 400
    assert callback(browser, state).status_code == 200  # still pending after the smuggling attempt


# ------------------------------------------------------------------- nothing leaks into logs or responses
def _everything_logged(caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]) -> str:
    out = capsys.readouterr()
    parts = [r.getMessage() + (r.exc_text or "") + str(r.args) for r in caplog.records]
    parts += [json.dumps(getattr(r, "__dict__", {}), default=str) for r in caplog.records]
    return "\n".join(parts) + out.out + out.err


def test_no_secret_reaches_any_log_over_success_and_every_failure(
    api: TestClient, browser: TestClient, google: FakeGoogle, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str], db: Session, monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.DEBUG)  # root logger, every library, DEBUG
    seen: list[str] = []

    def drive(label: str) -> None:
        _, state = start(api)
        verifier = live_flow_secrets()[1]
        seen.extend([state, verifier])
        r = callback(browser, state)
        seen.append(r.text)
        seen.append(api.get("/api/v1/gmail/status").text)

    drive("success")
    api.post("/api/v1/gmail/disconnect")
    # token endpoint failures, with a secret-laden body that must never be echoed
    for status, body in ((400, {"error": "invalid_grant", "error_description": f"bad {AUTH_CODE} {CLIENT_SECRET}"}),
                         (500, {"leak": REFRESH_TOKEN})):
        google.token_status, google.token_json = status, body
        drive(f"token-{status}")
    google.token_status, google.token_json = 200, FakeGoogle().token_json
    google.profile_status, google.profile_json = 403, {"error": {"message": f"denied {ACCESS_TOKEN}"}}
    drive("profile")
    google.profile_status, google.profile_json = 200, FakeGoogle().profile_json
    google.token_json = {**google.token_json, "scope": "https://mail.google.com/"}
    drive("scope")
    google.token_json = FakeGoogle().token_json
    google.raise_on["token"] = httpx.ConnectError(f"cannot reach with {AUTH_CODE}")
    drive("network")
    google.raise_on.clear()
    monkeypatch.setattr("app.services.gmail_connection_service.TokenCipher.encrypt",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError(f"enc {REFRESH_TOKEN}")))
    drive("storage")

    logged = _everything_logged(caplog, capsys)
    assert caplog.records, "nothing was logged: the test would prove nothing"
    for secret in SENTINELS:
        assert secret not in logged, f"{secret[:12]}... leaked into the logs"
    # the live state / verifier of each flow, and the client secret, are not in the logs either
    for value in seen:
        if re.fullmatch(r"[A-Za-z0-9_-]{43,64}", value):
            assert value not in logged
    assert CLIENT_SECRET not in logged
    # ...and no response ever contained a token, code or secret
    for body in seen:
        for secret in SENTINELS:
            assert secret not in body


def test_no_secret_in_start_status_or_disconnect_responses(
    api: TestClient, browser: TestClient, google: FakeGoogle
) -> None:
    r_start = api.post("/api/v1/gmail/oauth/start")
    verifier = live_flow_secrets()[1]
    connect(api, browser)
    bodies = [r_start.text, api.get("/api/v1/gmail/status").text, api.post("/api/v1/gmail/disconnect").text]
    for body in bodies:
        for secret in (*SENTINELS, verifier):
            assert secret not in body
        assert not re.search(r'"(access_token|refresh_token|client_secret|code_verifier|id_token)"', body)


def test_the_flow_secrets_and_client_secret_are_given_to_the_log_filter(api: TestClient) -> None:
    assert CLIENT_SECRET in _secret_values()
    start(api)
    state, verifier = live_flow_secrets()
    assert state in _secret_values() and verifier in _secret_values()


def test_the_api_description_exposes_no_token_field(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEBUG", "true")
    get_settings.cache_clear()
    with TestClient(create_app()) as dbg:
        schema = dbg.get("/openapi.json").text
    assert "/gmail/oauth/start" in schema and "/gmail/status" in schema and "/gmail/disconnect" in schema
    assert "oauth/callback" not in schema  # the public route is not advertised
    for field in ("refresh_token", "access_token", "client_secret", "code_verifier", "id_token"):
        assert field not in schema


def test_the_database_holds_no_secret_in_clear(api: TestClient, browser: TestClient, engine: Engine) -> None:
    start(api)
    state, verifier = live_flow_secrets()
    connect(api, browser)
    raw = engine.raw_connection()
    try:
        dump = "\n".join(raw.driver_connection.iterdump())  # every table, schema included
    finally:
        raw.close()
    for secret in (*SENTINELS, state, verifier, "4242", "777"):
        assert secret not in dump
    assert REFRESH_TOKEN[:12] not in dump


def test_httpx_request_lines_are_not_logged_when_gmail_is_enabled(gmail_env: dict[str, str]) -> None:
    create_app()
    assert logging.getLogger("httpx").level >= logging.WARNING


# ----------------------------------------------------------------------- the Google surface cannot grow
def test_only_three_google_endpoints_and_one_scope_exist_in_the_code() -> None:
    sources = {p: p.read_text() for p in APP_DIR.rglob("*.py")}
    scopes = {m for src in sources.values() for m in re.findall(r"https://www\.googleapis\.com/auth/[A-Za-z0-9_.]+", src)}
    assert scopes == {"https://www.googleapis.com/auth/gmail.readonly"}
    for forbidden in ("mail.google.com/", "gmail.send", "gmail.modify", "gmail.compose", "gmail.insert",
                      "gmail.settings", "gmail.labels", '"openid"', "userinfo"):
        assert not [p.name for p, src in sources.items() if forbidden in src], forbidden
    urls = {u.rstrip('",') for src in sources.values() for u in re.findall(r"https://[A-Za-z0-9./_-]+", src)}
    google_urls = {u for u in urls if "google" in u and "myaccount" not in u}
    assert google_urls == {
        "https://www.googleapis.com/auth/gmail.readonly", oauth.AUTHORIZATION_URL, oauth.TOKEN_URL,
        oauth.REVOKE_URL, oauth.PROFILE_URL,
    }
    assert oauth.PROFILE_URL.endswith("/users/me/profile")


def test_the_oauth_client_cannot_reach_messages_threads_drafts_or_send() -> None:
    src = (APP_DIR / "gmail" / "oauth.py").read_text()
    for needle in ("/messages", "/threads", "/drafts", "/send", "/history", "/labels", "attachments"):
        assert needle not in src, needle
    methods = {m for m in dir(GoogleOAuthClient) if not m.startswith("_")}
    assert methods == {"exchange_code", "fetch_profile_email", "revoke"}


def test_redirects_from_google_are_never_followed(api: TestClient, browser: TestClient, google: FakeGoogle,
                                                  db: Session) -> None:
    google.token_status, google.token_json = 302, {}
    _, state = start(api)
    assert callback(browser, state).status_code == 400 and account(db) is None
    assert len(google.requests) == 1


# ------------------------------------------------------------------ a real server: real TCP peer, real logs
def _free_port(family: int, host: str) -> int:
    with socket.socket(family, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return s.getsockname()[1]


def _ipv6_available() -> bool:
    try:
        _free_port(socket.AF_INET6, "::1")
        return True
    except OSError:
        return False


@pytest.fixture(params=["127.0.0.1", "::1"])
def real_server(request: pytest.FixtureRequest, gmail_env: dict[str, str], monkeypatch: pytest.MonkeyPatch,
                engine: Engine, google: FakeGoogle) -> Iterator[dict[str, Any]]:
    import uvicorn

    host: str = request.param
    if host == "::1" and not _ipv6_available():
        pytest.skip("IPv6 loopback is not available here")
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    port = _free_port(family, host)
    netloc = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    redirect = f"http://{netloc}/api/v1/gmail/oauth/callback"
    monkeypatch.setenv("GMAIL_OAUTH_REDIRECT_URI", redirect)
    get_settings.cache_clear()

    application = create_app()
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override_db() -> Iterator[Session]:
        s = factory()
        try:
            yield s
        finally:
            s.close()

    application.dependency_overrides[get_db] = override_db
    application.dependency_overrides[get_google_oauth_client] = lambda: GoogleOAuthClient(
        get_settings(), transport=httpx.MockTransport(google))

    lines: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(self.format(record))

    loggers = [logging.getLogger(n) for n in ("uvicorn", "uvicorn.access", "uvicorn.error")]
    saved = [(lg, list(lg.handlers), lg.propagate, list(lg.filters)) for lg in loggers]
    stream = io.StringIO()
    # uvicorn's DEFAULT proxy handling (proxy_headers=True, trusted 127.0.0.1) is deliberately left on
    config = uvicorn.Config(application, host=host, port=port, log_config=LOGGING_CONFIG, log_level="info",
                            access_log=True)
    for lg in loggers:
        for handler in lg.handlers:
            if isinstance(handler, logging.StreamHandler):
                handler.setStream(stream)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.02)
    assert server.started, "uvicorn did not start"
    collector = Collect()
    collector.setFormatter(logging.Formatter("%(name)s %(message)s"))
    for lg in loggers:
        lg.addHandler(collector)
    try:
        yield {"base": f"http://{netloc}", "lines": lines, "stream": stream, "redirect": redirect}
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        for lg, handlers, propagate, filters in saved:
            lg.handlers[:] = handlers
            lg.propagate = propagate
            lg.filters[:] = filters


def _http(method: str, url: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
    req = urllib.request.Request(url, method=method, headers=headers or {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never through an environment proxy
    try:
        with opener.open(req, timeout=5) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def test_real_server_real_peer_full_connection_and_logs(
    real_server: dict[str, Any], google: FakeGoogle, capsys: pytest.CaptureFixture[str], db: Session
) -> None:
    base = real_server["base"]
    status, body = _http("POST", f"{base}/api/v1/gmail/oauth/start", AUTH_HEADERS)
    assert status == 200
    state = re.search(r"state=([A-Za-z0-9_-]+)", body.replace("\\u0026", "&")).group(1)  # type: ignore[union-attr]
    verifier = live_flow_secrets()[1]

    # a forwarding header from the loopback peer: refused by the app even though uvicorn trusts 127.0.0.1
    s, page = _http("GET", f"{base}{CALLBACK}?state={state}&code={AUTH_CODE}", {"X-Forwarded-For": "127.0.0.1"})
    assert s == 400 and "invalid_state" in page and google.requests == []
    # a wrong Host from a real loopback connection: refused (DNS-rebinding guard)
    s, _ = _http("GET", f"{base}{CALLBACK}?state={state}&code={AUTH_CODE}", {"Host": "evil.example"})
    assert s == 400 and google.requests == []
    # the genuine browser request: real TCP peer is loopback, Host is the registered one
    s, page = _http("GET", f"{base}{CALLBACK}?state={state}&code={AUTH_CODE}")
    assert s == 200 and "Gmail is connected" in page
    db.expire_all()
    assert account(db) is not None

    time.sleep(0.3)
    produced = "\n".join(real_server["lines"]) + real_server["stream"].getvalue()
    captured = capsys.readouterr()
    produced += captured.out + captured.err
    assert "HTTP/1.1" in produced and "oauth/callback" in produced  # the access log did print the request
    for secret in (*SENTINELS, state, verifier):
        assert secret not in produced, "a secret reached the uvicorn / application logs"
    assert "code=" not in produced and "state=" not in produced
    assert "Logging error" not in produced and "Traceback" not in produced
    assert "/oauth/callback?[REDACTED]" in real_server["stream"].getvalue()


def test_real_server_refuses_a_forged_proxy_chain_with_a_remote_looking_client(
    real_server: dict[str, Any], google: FakeGoogle, api: TestClient
) -> None:
    base = real_server["base"]
    _, body = _http("POST", f"{base}/api/v1/gmail/oauth/start", AUTH_HEADERS)
    state = re.search(r"state=([A-Za-z0-9_-]+)", body).group(1)  # type: ignore[union-attr]
    # uvicorn rewrites the client from this header (it trusts 127.0.0.1): the app must still say no
    s, _ = _http("GET", f"{base}{CALLBACK}?state={state}&code={AUTH_CODE}", {"X-Forwarded-For": "8.8.8.8"})
    assert s == 400 and google.requests == []
