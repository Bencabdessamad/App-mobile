"""Secrets must never reach a log: OAuth `code` / `state`, tokens, client secrets, configured secrets."""

import io
import logging
import threading
import time
import urllib.request
from collections.abc import Iterator

import pytest
import uvicorn
from uvicorn.config import LOGGING_CONFIG

from app.core.log_redaction import REDACTED, install_log_redaction, redact
from app.gmail.crypto import generate_key
from app.main import create_app

from .conftest import TEST_API_TOKEN

CODE = "4/0AeaYSHDq-AuthorizationCodeFromGoogle"  # fake
STATE = "st-9fQ2xLmN8vTz-ExampleState"  # fake
REFRESH = "1//0gRefreshTokenExampleValue-xyz"  # fake
ACCESS = "ya29.a0AccessTokenExampleValue"  # fake
SECRET = "GOCSPX-ClientSecretExampleValue"  # fake
ALL = (CODE, STATE, REFRESH, ACCESS, SECRET, TEST_API_TOKEN)


def _clean(text: str) -> None:
    for secret in ALL:
        assert secret not in text, f"{secret!r} leaked in: {text}"


@pytest.mark.parametrize("raw", [
    f"GET /api/v1/gmail/oauth/callback?code={CODE}&state={STATE}&scope=x HTTP/1.1",
    f"grant_type=refresh_token&refresh_token={REFRESH}&client_secret={SECRET}",
    f'{{"access_token": "{ACCESS}", "refresh_token": "{REFRESH}", "expires_in": 3599}}',
    f"{{'refresh_token': '{REFRESH}'}}",
    f"Authorization: Bearer {TEST_API_TOKEN}",
    f"headers={{'authorization': 'Bearer {ACCESS}'}}",
    f"redirect failed: https://example.test/cb?state={STATE}&code={CODE}",
    f"client_secret: {SECRET}",
])
def test_redact_patterns(raw: str) -> None:
    out = redact(raw)
    _clean(out)
    assert REDACTED in out


def test_redact_keeps_harmless_text() -> None:
    text = "GET /api/v1/jobs?limit=20&page=2 HTTP/1.1 200 - scoring 12 jobs for source=remotive"
    assert redact(text) == text


def test_exact_configured_secrets_are_redacted_anywhere() -> None:
    key = generate_key()
    out = redact(f"weird place {TEST_API_TOKEN} and {key} and short abc", [TEST_API_TOKEN, key, "abc"])
    assert TEST_API_TOKEN not in out and key not in out
    assert "short abc" in out  # values under 8 characters are not treated as secrets


@pytest.fixture()
def secret_filter(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    caplog.set_level(logging.DEBUG)
    install_log_redaction(lambda: [TEST_API_TOKEN])
    yield caplog


def test_filter_redacts_message_arguments_and_exceptions(secret_filter: pytest.LogCaptureFixture) -> None:
    log = logging.getLogger("app.test.redaction")
    log.info("token exchange failed for code=%s state=%s", CODE, STATE)
    log.warning("headers %s", {"authorization": f"Bearer {ACCESS}"})
    log.error("api token %s was presented", TEST_API_TOKEN)
    try:
        raise RuntimeError(f"POST https://oauth2.googleapis.com/token refresh_token={REFRESH} client_secret={SECRET}")
    except RuntimeError:
        log.exception("refresh failed")
    log.info("plain %s", "message")
    text = "\n".join([secret_filter.text, *[r.getMessage() for r in secret_filter.records]])
    _clean(text)
    assert "plain message" in text and "refresh failed" in text


def test_filter_never_breaks_logging(secret_filter: pytest.LogCaptureFixture) -> None:
    logging.getLogger("app.test.redaction").info("bad format %d", "not-a-number")  # would raise in getMessage()
    assert any("redaction filter" in r.getMessage() for r in secret_filter.records)


def test_uvicorn_access_record_loses_its_whole_query_string(secret_filter: pytest.LogCaptureFixture) -> None:
    record_args = ("127.0.0.1:5555", "GET", f"/api/v1/gmail/oauth/callback?code={CODE}&state={STATE}", "1.1", 302)
    logging.getLogger("uvicorn.access").info('%s - "%s %s HTTP/%s" %d', *record_args)
    rec = next(r for r in secret_filter.records if r.name == "uvicorn.access")
    assert rec.getMessage().endswith(f'/api/v1/gmail/oauth/callback?{REDACTED} HTTP/1.1" 302')
    _clean(secret_filter.text)


# ---- the real thing: a real uvicorn server with its default logging configuration ------------------------
@pytest.fixture()
def real_uvicorn() -> Iterator[tuple[int, list[str], io.StringIO]]:
    """Run the application under a real uvicorn server (default LOGGING_CONFIG, access log enabled) on
    loopback, and collect everything written by uvicorn's own handlers."""
    lines: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(self.format(record))

    loggers = [logging.getLogger(n) for n in ("uvicorn", "uvicorn.access", "uvicorn.error")]
    saved = [(lg, list(lg.handlers), lg.propagate, list(lg.filters)) for lg in loggers]
    config = uvicorn.Config(create_app(), host="127.0.0.1", port=0, log_config=LOGGING_CONFIG,
                            log_level="info", access_log=True)
    stream = io.StringIO()  # what uvicorn's own handlers (default + access) print, formatted by uvicorn itself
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
    for lg in loggers:  # tap *behind* the logger-level filters, in addition to uvicorn's own handlers
        lg.addHandler(collector)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield port, lines, stream
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        for lg, handlers, propagate, filters in saved:
            lg.handlers[:] = handlers
            lg.propagate = propagate
            lg.filters[:] = filters


def test_real_uvicorn_access_log_never_contains_code_or_state(
    real_uvicorn: tuple[int, list[str], io.StringIO], capsys: pytest.CaptureFixture[str]
) -> None:
    port, lines, stream = real_uvicorn
    urls = [
        f"http://127.0.0.1:{port}/health?code={CODE}&state={STATE}",
        f"http://127.0.0.1:{port}/api/v1/gmail/oauth/callback?code={CODE}&state={STATE}&scope=gmail.readonly",
        f"http://127.0.0.1:{port}/api/v1/jobs?access_token={ACCESS}&refresh_token={REFRESH}",
    ]
    for url in urls:
        try:
            urllib.request.urlopen(url, timeout=5).read()  # stdlib: loopback only
        except Exception:  # 401/404 are expected for the private/unknown routes
            pass
    time.sleep(0.3)
    captured = capsys.readouterr()
    uvicorn_output = stream.getvalue()
    produced = "\n".join(lines) + uvicorn_output + captured.out + captured.err
    assert "HTTP/1.1" in produced, "the access log produced no line: the test would prove nothing"
    _clean(produced)
    assert f"/health?{REDACTED}" in produced
    assert "Logging error" not in produced and "Traceback" not in produced  # uvicorn's own formatter must cope
    # uvicorn's *own* handler (stdout) printed the cleaned line, formatted by its AccessFormatter
    assert f'"GET /health?{REDACTED} HTTP/1.1" 200' in uvicorn_output
