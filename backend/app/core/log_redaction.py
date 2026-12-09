"""Keep secrets out of logs.

A logging filter that rewrites every record (message, arguments and exception text) before any handler
formats it:

* ``Authorization: Bearer ...`` values;
* sensitive parameters/fields (``code``, ``state``, ``access_token``, ``refresh_token``, ``client_secret``,
  ``code_verifier``...) in query strings, forms and JSON;
* the *exact* configured secrets (API token, encryption key, AI key), wherever they appear;
* the whole query string of uvicorn access-log lines (the OAuth callback carries ``?code=...&state=...``).

It is installed on the uvicorn / httpx loggers and on the handlers that exist at install time. It is
installed again at application startup, i.e. after uvicorn has configured its own logging.
"""

import logging
import re
from collections.abc import Callable, Iterable

REDACTED = "[REDACTED]"
_SENSITIVE = (
    r"code|state|access_token|refresh_token|id_token|client_secret|code_verifier|api[_-]?key|token|password|secret"
)
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+"), rf"\1 {REDACTED}"),
    (re.compile(rf"(?i)(\b(?:{_SENSITIVE})=)[^&\s\"'<>]*"), rf"\1{REDACTED}"),
    (re.compile(rf"(?i)([\"']?\b(?:{_SENSITIVE}|authorization)[\"']?\s*:\s*[\"']?)[^\"',\s}}]+"), rf"\1{REDACTED}"),
]
_MIN_SECRET_LENGTH = 8  # shorter values would redact innocent text


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    for secret in sorted((s for s in secrets if len(s) >= _MIN_SECRET_LENGTH), key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _strip_query(target: object) -> object:
    if isinstance(target, str) and "?" in target:
        return target.split("?", 1)[0] + "?" + REDACTED
    return target


class RedactionFilter(logging.Filter):
    def __init__(self, secrets: Callable[[], Iterable[str]] = lambda: ()) -> None:
        super().__init__()
        self._secrets = secrets

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            secrets = [s for s in self._secrets() if s]
            if record.name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) == 5:
                # uvicorn's AccessFormatter unpacks these five arguments itself: keep the structure, clean the values
                client, method, path, http_version, status = record.args
                path = _strip_query(path)
                cleaned = [redact(a, secrets) if isinstance(a, str) else a for a in (client, method, path, http_version)]
                record.args = (*cleaned, status)
            else:
                record.msg, record.args = redact(record.getMessage(), secrets), None
            if record.exc_info and not record.exc_text:
                import traceback

                record.exc_text = "".join(traceback.format_exception(*record.exc_info))
            if record.exc_text:
                record.exc_text = redact(record.exc_text, secrets)
            if record.stack_info:
                record.stack_info = redact(record.stack_info, secrets)
        except Exception:  # a logging filter must never break the application
            record.msg, record.args = "[log record dropped by the redaction filter]", None
            record.exc_info = record.exc_text = None
        return True


_PROTECTED_LOGGERS = ("uvicorn", "uvicorn.access", "uvicorn.error", "httpx", "httpcore", "")


def install_log_redaction(secrets: Callable[[], Iterable[str]] = lambda: ()) -> RedactionFilter:
    """Attach (idempotently) the filter to the sensitive loggers and to their handlers."""
    flt = RedactionFilter(secrets)
    for name in _PROTECTED_LOGGERS:
        logger = logging.getLogger(name)
        for old in [f for f in logger.filters if isinstance(f, RedactionFilter)]:
            logger.removeFilter(old)
        logger.addFilter(flt)
        for handler in logger.handlers:
            for old in [f for f in handler.filters if isinstance(f, RedactionFilter)]:
                handler.removeFilter(old)
            handler.addFilter(flt)
    return flt
