"""Gmail OAuth keeps its pending flow in process memory: it only works with ONE worker.

Two layers, both failing loudly at startup instead of silently breaking callbacks later:

* ``check_worker_count``: ``WEB_CONCURRENCY`` (the variable uvicorn/gunicorn read) must not exceed 1;
* ``SingleWorkerGuard``: an exclusive advisory lock on a file, held for the life of the process, so a second
  worker started with ``--workers N`` (which no environment variable reveals) cannot start either.
"""

import os
from pathlib import Path
from typing import Self

from app.core.config import BASE_DIR

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
    import msvcrt

LOCK_PATH = BASE_DIR / "data" / "gmail-oauth.lock"


class SingleWorkerError(RuntimeError):
    """Gmail is enabled but more than one worker is configured or running."""


def check_worker_count(environ: dict[str, str] | None = None) -> None:
    env = os.environ if environ is None else environ
    raw = (env.get("WEB_CONCURRENCY") or "1").strip() or "1"
    try:
        workers = int(raw)
    except ValueError:
        raise SingleWorkerError("WEB_CONCURRENCY is not an integer; Gmail requires exactly one worker") from None
    if workers > 1:
        raise SingleWorkerError(
            f"GMAIL_ENABLED=true requires a single worker (WEB_CONCURRENCY={workers}): the OAuth flow state "
            "is kept in process memory. Run uvicorn without --workers / with --workers 1."
        )


class SingleWorkerGuard:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or LOCK_PATH
        self._fd: int | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:  # pragma: no cover - Windows
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(fd)
            raise SingleWorkerError(
                "GMAIL_ENABLED=true requires a single worker: another JobHunter process already holds "
                f"{self.path.name}. Stop it, or run only one worker."
            ) from None
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)  # closing the descriptor releases the lock
            self._fd = None

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()
