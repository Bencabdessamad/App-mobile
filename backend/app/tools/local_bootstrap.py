"""Local bootstrap for JobHunter on your own computer (Windows and macOS; developed and tested on Linux).

    python -m app.tools.local_bootstrap init        # create backend/.env (never overwrites)
    python -m app.tools.local_bootstrap check       # validate .env, prints no secret
    python -m app.tools.local_bootstrap migrate     # apply Alembic migrations after explicit confirmation
    python -m app.tools.local_bootstrap run         # start uvicorn: 1 worker, loopback only
    python -m app.tools.local_bootstrap copy-token  # copy the API token to the clipboard after confirmation

Run it from the ``backend/`` directory, inside the virtual environment.

What it never does: ask for a Gmail password, call Google, start the OAuth flow, print or log a secret (not even in
an error), overwrite an existing ``.env``, delete / reset / downgrade a database, or put a secret on a command line.
Every message goes through ``IO.say`` and is plain ASCII (safe on a Windows console).
"""
from __future__ import annotations

import argparse
import contextlib
import getpass
import os
import re
import secrets
import socket
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from alembic.config import Config
from alembic.script import ScriptDirectory
from dotenv import dotenv_values
from pydantic import ValidationError
from sqlalchemy.engine import make_url

from alembic import command
from app.core.config import BASE_DIR, Settings, get_settings
from app.core.log_redaction import redact
from app.gmail.crypto import generate_key, parse_key
from app.gmail.single_worker import SingleWorkerError, check_worker_count

# The only redirect URI accepted. It must be registered, character for character, in Google Cloud Console.
CANONICAL_REDIRECT_URI = "http://localhost:8000/api/v1/gmail/oauth/callback"
BIND_HOST = "127.0.0.1"  # loopback only: the first OAuth test needs nothing else
MANAGED_KEYS = (
    "API_ACCESS_TOKEN", "GMAIL_ENABLED", "GMAIL_TOKEN_ENCRYPTION_KEY", "GMAIL_OAUTH_CLIENT_ID",
    "GMAIL_OAUTH_CLIENT_SECRET", "GMAIL_OAUTH_REDIRECT_URI", "GMAIL_EXPECTED_EMAIL",
)
SECRET_KEYS = ("API_ACCESS_TOKEN", "GMAIL_TOKEN_ENCRYPTION_KEY", "GMAIL_OAUTH_CLIENT_SECRET")
SHELL_OVERRIDABLE = (*MANAGED_KEYS, "DATABASE_URL", "API_PREFIX")
MODULE = "python -m app.tools.local_bootstrap"

# Characters allowed in a value written to .env: nothing that python-dotenv could interpret (quotes, #, $, \, spaces,
# line breaks), so a pasted value can never inject another line or variable.
_SAFE_VALUE = re.compile(r"^[A-Za-z0-9._~+/=:@-]+$")
_CLIENT_ID = re.compile(r"^[0-9A-Za-z._-]+\.apps\.googleusercontent\.com$")
_EMAIL = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")
_TRUE = {"true", "1", "yes", "on"}


class BootstrapError(Exception):
    """A failure whose message is fixed text: it never contains a secret or a value read from the user."""


class NotInteractiveError(BootstrapError):
    pass


# ----------------------------------------------------------------------------------------------------- I/O
class IO(Protocol):
    def say(self, message: str) -> None: ...
    def ask(self, prompt: str) -> str: ...
    def ask_secret(self, prompt: str) -> str: ...
    def confirm(self, prompt: str) -> bool: ...


class ConsoleIO:
    """Real terminal. Secrets are read with ``getpass`` (no echo) and only from a real terminal: when stdin is
    redirected, some platforms would echo them, so the prompt is refused instead."""

    @staticmethod
    def _require_terminal() -> None:
        if not sys.stdin.isatty():
            raise NotInteractiveError(
                "an interactive terminal is required (PowerShell, cmd or Terminal; not a pipe, an IDE console "
                "or mintty)"
            )

    def say(self, message: str) -> None:
        sys.stdout.write(message + "\n")
        sys.stdout.flush()

    def ask(self, prompt: str) -> str:
        self._require_terminal()
        return input(prompt)

    def ask_secret(self, prompt: str) -> str:
        self._require_terminal()
        return getpass.getpass(prompt)

    def confirm(self, prompt: str) -> bool:
        self._require_terminal()
        return input(f"{prompt} [y/N] ").strip().lower() in {"y", "yes", "o", "oui"}


# ------------------------------------------------------------------------------------------------------- git
GitRunner = Callable[[Sequence[str], Path], "int | None"]  # exit code, or None when git is unavailable


def default_git(args: Sequence[str], cwd: Path) -> int | None:
    try:
        return subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, check=False, timeout=15,
        ).returncode
    except (OSError, subprocess.SubprocessError):
        return None


def _gitignore_fallback(root: Path, rel: str) -> bool:
    """Conservative answer when git cannot be asked: the matching rule must literally be in backend/.gitignore."""
    try:
        rules = {line.strip() for line in (root / ".gitignore").read_text(encoding="utf-8").splitlines()}
    except OSError:
        return False
    name = rel.replace("\\", "/").rsplit("/", 1)[-1]
    if name == ".env":
        return ".env" in rules
    if name.startswith(".env.") and name != ".env.example":
        return ".env.*" in rules
    if name.endswith(".db"):
        return "*.db" in rules
    return False


def is_ignored(root: Path, rel: str, git: GitRunner) -> bool:
    rc = git(["check-ignore", "-q", "--", rel], root)
    if rc == 0:
        return True
    if rc == 1:
        return False
    return _gitignore_fallback(root, rel)  # git missing, or not a repository


def is_tracked(root: Path, rel: str, git: GitRunner) -> bool:
    return git(["ls-files", "--error-unmatch", "--", rel], root) == 0


# ----------------------------------------------------------------------------------------- value validation
def _clean(name: str, value: str, *, max_len: int = 512) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise BootstrapError(f"{name} is required and cannot be empty")
    if len(cleaned) > max_len:
        raise BootstrapError(f"{name} is too long")
    if not _SAFE_VALUE.fullmatch(cleaned):
        raise BootstrapError(
            f"{name} contains characters that are not allowed (spaces, quotes, #, $, backslashes, line breaks)"
        )
    return cleaned


def validate_email(value: str) -> str:
    cleaned = _clean("GMAIL_EXPECTED_EMAIL", value, max_len=320)
    if not _EMAIL.fullmatch(cleaned):
        raise BootstrapError("GMAIL_EXPECTED_EMAIL is not a valid e-mail address")
    return cleaned.lower()


def _ask_valid(io: IO, prompt: str, validate: Callable[[str], str], *, secret: bool = False) -> str:
    last: BootstrapError | None = None
    for _ in range(3):
        try:
            return validate(io.ask_secret(prompt) if secret else io.ask(prompt))
        except NotInteractiveError:
            raise
        except BootstrapError as exc:
            last = exc
            io.say(f"[FAIL] {exc}")
    raise BootstrapError("too many invalid answers; nothing was written") from last


# ---------------------------------------------------------------------------------------------- .env content
def generate_secrets() -> dict[str, str]:
    """Fresh secrets from the OS CSPRNG: ``secrets.token_urlsafe`` (43 chars) and the project's own key generator."""
    key = generate_key()
    parse_key(key)  # round-trip: exactly 32 bytes, as the application will read it
    return {"API_ACCESS_TOKEN": secrets.token_urlsafe(32), "GMAIL_TOKEN_ENCRYPTION_KEY": key}


def render_env(template: str, values: dict[str, str]) -> str:
    """Fill the managed variables into the .env.example template, keeping every other line and comment."""
    remaining = set(values)
    out: list[str] = []
    for line in template.splitlines():
        match = re.match(r"^(?:#\s*)?([A-Z0-9_]+)=", line)
        if match and match.group(1) in values:
            key = match.group(1)
            out.append(f"{key}={values[key]}")
            remaining.discard(key)
        else:
            out.append(line)
    if remaining:
        raise BootstrapError(f".env.example does not define: {', '.join(sorted(remaining))}")
    return "\n".join(out) + "\n"


def write_new_file(path: Path, content: str) -> None:
    """Create ``path`` exclusively (fails if anything exists there, symlinks included), owner-only on POSIX."""
    data = content.encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise BootstrapError("the file appeared in the meantime; nothing was overwritten") from None
    except OSError as exc:
        raise BootstrapError(f"cannot create the file ({type(exc).__name__})") from None
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    except OSError as exc:
        raise BootstrapError(
            f"writing failed ({type(exc).__name__}); the file may be incomplete: fix or remove it by hand"
        ) from None
    finally:
        os.close(fd)
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.chmod(path, 0o600)


def _exists(path: Path) -> bool:
    return os.path.lexists(path)  # also true for a dangling symlink


def _refuse_existing(io: IO, name: str) -> int:
    io.say(f"[FAIL] {name} already exists. init never overwrites an existing file: nothing was changed.")
    io.say("       Your existing keys stay safe. Options:")
    io.say(f"       1. Keep it and verify it:      {MODULE} check")
    io.say("       2. Generate a NEW file beside it and merge what you need by hand:")
    io.say(f"                                       {MODULE} init --output .env.new")
    io.say("          (never replace GMAIL_TOKEN_ENCRYPTION_KEY once a Gmail account is connected: the stored")
    io.say("          token could no longer be decrypted, nor revoked.)")
    io.say(f"       3. Back up and move {name} yourself, then run init again.")
    return 1


def init(io: IO, root: Path, *, output: str | None = None, git: GitRunner = default_git) -> int:
    name = output or ".env"
    if Path(name).name != name or not name.startswith(".env") or name == ".env.example":
        raise BootstrapError("--output must be a file name such as .env.new (it must start with .env)")
    target = root / name
    if _exists(target):
        return _refuse_existing(io, name)
    template_path = root / ".env.example"
    if not template_path.is_file():
        raise BootstrapError(".env.example not found: run this from the backend/ directory")
    # Before any secret is produced: the destination must be git-ignored and untracked.
    if not is_ignored(root, name, git) or is_tracked(root, name, git):
        raise BootstrapError(f"{name} is not git-ignored (or is tracked): refusing to create a file that holds secrets")

    io.say("JobHunter local setup. Nothing is sent anywhere; Google is NOT contacted.")
    io.say("You will be asked for 3 values from Google Cloud Console / your account.")
    io.say("This is NOT your Gmail password: never type it here.")
    client_id = _ask_valid(io, "Google OAuth Client ID: ", lambda v: _clean("GMAIL_OAUTH_CLIENT_ID", v, max_len=256))
    while not _CLIENT_ID.fullmatch(client_id):
        io.say("[WARN] This does not look like a Google client ID (expected ...apps.googleusercontent.com).")
        if io.confirm("Use it anyway?"):
            break
        client_id = _ask_valid(io, "Google OAuth Client ID: ",
                               lambda v: _clean("GMAIL_OAUTH_CLIENT_ID", v, max_len=256))
    client_secret = _ask_valid(io, "Google OAuth Client Secret (hidden): ",
                               lambda v: _clean("GMAIL_OAUTH_CLIENT_SECRET", v, max_len=256), secret=True)
    if not client_secret.startswith("GOCSPX-"):
        io.say("[WARN] The client secret does not have the usual Google format.")
        if not io.confirm("Use it anyway?"):
            raise BootstrapError("aborted; nothing was written")
    io.say("[OK] Client secret received (it is not displayed).")
    email = _ask_valid(io, "Your Gmail address (the only account that will be accepted): ", validate_email)

    values = {
        **generate_secrets(),
        "GMAIL_ENABLED": "true",
        "GMAIL_OAUTH_CLIENT_ID": client_id,
        "GMAIL_OAUTH_CLIENT_SECRET": client_secret,
        "GMAIL_OAUTH_REDIRECT_URI": CANONICAL_REDIRECT_URI,
        "GMAIL_EXPECTED_EMAIL": email,
    }
    write_new_file(target, render_env(template_path.read_text(encoding="utf-8"), values))
    del values, client_secret
    io.say(f"[OK] {name} created (owner-only permissions where the OS supports them).")
    io.say("[OK] API_ACCESS_TOKEN and GMAIL_TOKEN_ENCRYPTION_KEY were generated (not displayed).")
    io.say("[INFO] BACK UP GMAIL_TOKEN_ENCRYPTION_KEY (e.g. in a password manager): if it is lost, the stored Gmail")
    io.say("       token can no longer be decrypted or revoked from here.")
    io.say(f"[INFO] To use the API token in a command, copy it with:  {MODULE} copy-token")
    code = run_check(io, root, name, git=git)
    io.say(f"Next: {MODULE} migrate   then   {MODULE} run")
    return code


# ------------------------------------------------------------------------------------------------- checking
def read_env_values(path: Path) -> dict[str, str]:
    try:
        raw = dotenv_values(path, encoding="utf-8")
    except (OSError, UnicodeDecodeError, ValueError):
        raise BootstrapError("cannot read the env file") from None
    return {k: v for k, v in raw.items() if v is not None}


def _scrub(text: str, values: dict[str, str]) -> str:
    return redact(text, [values[k] for k in SECRET_KEYS if k in values])


def build_settings(values: dict[str, str]) -> tuple[Settings | None, list[str]]:
    """Validate the file's content with the application's own Settings; returns content-free problem texts."""
    fields = Settings.model_fields
    kwargs = {k.lower(): v for k, v in values.items() if k.lower() in fields}
    try:
        return Settings(_env_file=None, **kwargs), []
    except ValidationError as exc:
        problems = []
        for err in exc.errors(include_input=False, include_context=False, include_url=False):
            where = ".".join(str(p) for p in err["loc"]).upper() or "settings"
            problems.append(_scrub(f"{where}: {err['msg']}", values))
        return None, problems


def run_check(io: IO, root: Path, name: str = ".env", *, git: GitRunner = default_git) -> int:
    path = root / name
    failures = 0

    def fail(message: str) -> None:
        nonlocal failures
        failures += 1
        io.say(f"[FAIL] {message}")

    if not path.is_file():
        io.say(f"[FAIL] {name} not found. Create it with: {MODULE} init")
        return 1
    if is_ignored(root, name, git) and not is_tracked(root, name, git):
        io.say(f"[OK]   {name} is ignored by git and not tracked")
    else:
        fail(f"{name} is NOT ignored by git, or is tracked: it must never be committed")
    if os.name == "posix" and stat.S_IMODE(path.stat().st_mode) & 0o077:
        io.say(f"[WARN] {name} is readable by other users: run  chmod 600 {name}")

    values = read_env_values(path)
    missing = [k for k in MANAGED_KEYS if not values.get(k, "").strip()]
    for key in missing:
        fail(f"{key} is missing or empty in {name}")
    for key in (k for k in MANAGED_KEYS if k not in missing):
        io.say(f"[OK]   {key} is set")

    if values.get("GMAIL_OAUTH_REDIRECT_URI") not in (None, "", CANONICAL_REDIRECT_URI):
        fail(f"GMAIL_OAUTH_REDIRECT_URI must be exactly {CANONICAL_REDIRECT_URI} "
             "(the URI registered in Google Cloud Console)")
    elif values.get("GMAIL_OAUTH_REDIRECT_URI") == CANONICAL_REDIRECT_URI:
        io.say("[OK]   GMAIL_OAUTH_REDIRECT_URI is the canonical URI")
    if values.get("GMAIL_ENABLED", "").strip().lower() not in _TRUE:
        fail("GMAIL_ENABLED must be true")
    if values.get("GMAIL_EXPECTED_EMAIL") and not _EMAIL.fullmatch(values["GMAIL_EXPECTED_EMAIL"]):
        fail("GMAIL_EXPECTED_EMAIL is not a valid e-mail address")
    if values.get("GMAIL_OAUTH_CLIENT_ID") and not _CLIENT_ID.fullmatch(values["GMAIL_OAUTH_CLIENT_ID"]):
        io.say("[WARN] GMAIL_OAUTH_CLIENT_ID does not look like ...apps.googleusercontent.com")

    settings, problems = build_settings(values)
    for problem in problems:
        fail(problem)
    if settings is not None:
        io.say("[OK]   the application accepts this configuration (token length, key = 32 bytes, redirect route)")
        try:
            if make_url(settings.database_url).get_backend_name() != "sqlite":
                fail("DATABASE_URL must be SQLite for this tool")
        except Exception:  # noqa: BLE001 - an unparsable URL is just reported
            fail("DATABASE_URL cannot be parsed")
    try:
        check_worker_count()
        io.say("[OK]   a single worker is configured")
    except SingleWorkerError as exc:
        fail(str(exc))
    for key in SHELL_OVERRIDABLE:
        if key in os.environ and key in values:
            io.say(f"[WARN] {key} is also set in your shell environment and overrides {name}")
    io.say("[OK]   all checks passed" if failures == 0 else f"[FAIL] {failures} problem(s) to fix")
    return 0 if failures == 0 else 1


# ------------------------------------------------------------------------------------------------ database
@dataclass(frozen=True)
class DbState:
    path: Path
    kind: str  # "absent" | "empty" | "current" | "behind" | "unmanaged" | "unknown"
    current: str | None
    head: str
    pending: int


def sqlite_path(url: str, root: Path) -> Path:
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite" or not parsed.database or parsed.database == ":memory:":
        raise BootstrapError("only a file-based SQLite DATABASE_URL is supported by this tool")
    path = Path(parsed.database)
    return path if path.is_absolute() else (root / path)


def _script(root: Path) -> ScriptDirectory:
    cfg = Config()
    cfg.set_main_option("script_location", str(root / "alembic").replace("%", "%%"))
    return ScriptDirectory.from_config(cfg)


def inspect_database(root: Path, db: Path) -> DbState:
    """Read-only diagnosis: opens the file read-only, never creates or changes it."""
    script = _script(root)
    head = script.get_current_head() or ""
    if not db.exists():
        return DbState(db, "absent", None, head, _steps(script, head, None))
    try:
        con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        raise BootstrapError("the database file cannot be opened read-only") from None
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        user_tables = {t for t in tables if not t.startswith("sqlite_")}
        if not user_tables:
            return DbState(db, "empty", None, head, _steps(script, head, None))
        if "alembic_version" not in tables:
            return DbState(db, "unmanaged", None, head, 0)
        row = con.execute("SELECT version_num FROM alembic_version").fetchone()
    except sqlite3.Error:
        raise BootstrapError("the database cannot be read (is it a SQLite file?)") from None
    finally:
        con.close()
    current = row[0] if row else None
    if current is None:
        return DbState(db, "unmanaged", None, head, 0)
    try:
        known = script.get_revision(current)
    except Exception:  # noqa: BLE001 - alembic raises several types for an unknown revision
        known = None
    if known is None:
        return DbState(db, "unknown", current, head, 0)
    if current == head:
        return DbState(db, "current", current, head, 0)
    return DbState(db, "behind", current, head, _steps(script, head, current))


def _steps(script: ScriptDirectory, head: str, current: str | None) -> int:
    count, rev = 0, head
    while rev and rev != current:
        count += 1
        revision = script.get_revision(rev)
        rev = revision.down_revision if revision is not None else None  # type: ignore[assignment]
    return count


def _table_counts(con: sqlite3.Connection) -> dict[str, int]:
    names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    return {n: con.execute('SELECT count(*) FROM "' + n.replace('"', '""') + '"').fetchone()[0] for n in names}


def backup_database(db: Path) -> Path:
    """Consistent copy (SQLite online-backup API), then verified: integrity_check and identical row counts."""
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    target = db.with_name(f"{db.stem}-backup-{stamp}.db")
    counter = 1
    while _exists(target):
        counter += 1
        target = db.with_name(f"{db.stem}-backup-{stamp}-{counter}.db")
    src = sqlite3.connect(str(db))
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
            dst.commit()
            if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise BootstrapError(f"the backup {target.name} failed its integrity check; nothing was migrated")
            if _table_counts(src) != _table_counts(dst):
                raise BootstrapError(f"the backup {target.name} does not match the database; nothing was migrated")
        finally:
            dst.close()
    except sqlite3.Error as exc:
        raise BootstrapError(f"the backup failed ({type(exc).__name__}); nothing was migrated") from None
    finally:
        src.close()
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.chmod(target, 0o600)
    return target


@contextlib.contextmanager
def _database_url_env(url: str) -> Iterator[None]:
    """Make Alembic's env.py (which reads get_settings()) target exactly the database we diagnosed."""
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = url
    get_settings.cache_clear()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous
        get_settings.cache_clear()


def _db_for(root: Path, name: str = ".env") -> Path:
    settings, _ = build_settings(read_env_values(root / name))
    if settings is None:
        raise BootstrapError(f"{name} is not valid: run  {MODULE} check")
    return sqlite_path(settings.database_url, root)


def _rel(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def migrate(io: IO, root: Path, *, git: GitRunner = default_git) -> int:
    db = _db_for(root)
    state = inspect_database(root, db)
    shown = _rel(root, db)
    if state.kind == "current":
        io.say(f"[OK] {shown} is already at the latest migration ({state.head}). Nothing to do.")
        return 0
    if state.kind == "unmanaged":
        raise BootstrapError(f"{shown} has tables but no Alembic version: refusing to touch it (no automatic stamp)")
    if state.kind == "unknown":
        raise BootstrapError(f"{shown} is at a revision this code does not know (newer code or another project)")
    try:
        rel_db = db.relative_to(root).as_posix()
    except ValueError:
        rel_db = None
    if rel_db is not None and not is_ignored(root, rel_db, git):
        raise BootstrapError(f"{shown} is not git-ignored: refusing to create or change a file with personal data")

    if state.kind in ("absent", "empty"):
        io.say(f"[INFO] No database yet at {shown}.")
        question = f"Create {shown} and apply {state.pending} migration(s)?"
    else:
        io.say(f"[INFO] Existing database {shown} is at revision {state.current}; {state.pending} migration(s) pending "
               f"(latest: {state.head}).")
        io.say("[INFO] Your data is kept: migrations only add. A consistent, verified backup is made first.")
        question = f"Apply {state.pending} pending migration(s) to the EXISTING database {shown}?"
    if not io.confirm(question):
        io.say("[INFO] Declined. Nothing was changed.")
        return 2

    if state.kind == "behind":
        backup_rel = _rel(root, db.with_name(f"{db.stem}-backup-0.db"))
        if rel_db is not None and not is_ignored(root, backup_rel, git):
            raise BootstrapError("backups would not be git-ignored; nothing was changed")
        backup = backup_database(db)
        io.say(f"[OK] Backup created and verified: {_rel(root, backup)} (git-ignored; keep or delete it yourself)")
    db.parent.mkdir(parents=True, exist_ok=True)
    cfg = Config()
    cfg.set_main_option("script_location", str(root / "alembic").replace("%", "%%"))
    try:
        with _database_url_env(f"sqlite:///{db.as_posix()}"):
            command.upgrade(cfg, "head")
    except Exception as exc:  # noqa: BLE001 - the message of a failing migration is not shown (it may hold data)
        raise BootstrapError(
            f"the migration FAILED ({type(exc).__name__}); the database was not reset"
            + ("; restore the backup above if needed" if state.kind == "behind" else "")
        ) from None
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.chmod(db, 0o600)
    after = inspect_database(root, db)
    if after.kind != "current":
        raise BootstrapError("the database is not at the latest migration after upgrade; run check and retry")
    io.say(f"[OK] {shown} is now at revision {after.current}.")
    return 0


# --------------------------------------------------------------------------------------------------- run
Runner = Callable[[str, int, int], None]


def default_runner(host: str, port: int, workers: int) -> None:
    import uvicorn

    uvicorn.run("app.main:app", host=host, port=port, workers=workers, log_level="info")


def port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:  # no SO_REUSEADDR: it means "share" on Windows
        try:
            probe.bind((BIND_HOST, port))
        except OSError:
            return False
    return True


def run_server(
    io: IO, root: Path, *, git: GitRunner = default_git, runner: Runner = default_runner,
    port_free: Callable[[int], bool] = port_is_free,
) -> int:
    if run_check(io, root, git=git) != 0:
        io.say(f"[FAIL] Not starting: fix the problems above ({MODULE} check).")
        return 1
    state = inspect_database(root, _db_for(root))
    if state.kind != "current":
        io.say(f"[FAIL] Not starting: the database is not up to date. Run: {MODULE} migrate")
        return 1
    port = urlsplit(CANONICAL_REDIRECT_URI).port or 8000
    if not port_free(port):
        io.say(f"[FAIL] Port {port} is already in use (another JobHunter running?). Stop it first.")
        return 1
    io.say(f"[OK] Starting JobHunter on http://localhost:{port} (loopback only, ONE worker). Ctrl+C stops it.")
    io.say("[INFO] OAuth is NOT started automatically. When you are ready, follow README step 'Start the Gmail flow'.")
    runner(BIND_HOST, port, 1)
    return 0


# ----------------------------------------------------------------------------------------------- copy-token
Clipboard = Callable[[str], bool]


def _clipboard_command() -> list[str] | None:
    import shutil

    if sys.platform == "darwin":
        return ["pbcopy"]
    if sys.platform.startswith("win"):
        return ["clip"]
    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
        if shutil.which(cmd[0]):
            return cmd
    return None


def default_clipboard(text: str) -> bool:
    """Send ``text`` to the system clipboard through stdin (never on a command line). False if impossible."""
    cmd = _clipboard_command()
    if cmd is None:
        return False
    try:
        return subprocess.run(cmd, input=text.encode("ascii"), check=False, timeout=10,
                              capture_output=True).returncode == 0
    except (OSError, subprocess.SubprocessError, UnicodeEncodeError):
        return False


def copy_token(io: IO, root: Path, *, clipboard: Clipboard = default_clipboard) -> int:
    path = root / ".env"
    if not path.is_file():
        io.say(f"[FAIL] .env not found. Create it with: {MODULE} init")
        return 1
    token = read_env_values(path).get("API_ACCESS_TOKEN", "").strip()
    if not token:
        io.say("[FAIL] API_ACCESS_TOKEN is not set in .env")
        return 1
    io.say("The API token will be copied to your clipboard. It is NOT displayed. Clipboard managers or history")
    io.say("tools may keep a copy: clear it after use.")
    if not io.confirm("Copy the API token to the clipboard?"):
        io.say("[INFO] Declined. Nothing was copied.")
        return 2
    if not clipboard(token):
        io.say("[FAIL] No usable clipboard tool was found (pbcopy / clip / wl-copy / xclip / xsel). The token was NOT "
               "displayed; open .env yourself to copy it.")
        return 1
    io.say(f"[OK] Copied ({len(token)} characters). Paste it where needed, then clear the clipboard.")
    return 0


# --------------------------------------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=MODULE, description="Local setup of JobHunter (no Google call).")
    sub = parser.add_subparsers(dest="command", required=True)
    p_init = sub.add_parser("init", help="create backend/.env (never overwrites)")
    p_init.add_argument("--output", metavar="NAME", help="write NAME (e.g. .env.new) instead of .env")
    p_check = sub.add_parser("check", help="validate the env file, printing no secret")
    p_check.add_argument("--file", metavar="NAME", default=".env", help="env file name (default .env)")
    sub.add_parser("migrate", help="apply Alembic migrations after confirmation (verified backup first)")
    sub.add_parser("run", help="start uvicorn on localhost:8000 with one worker")
    sub.add_parser("copy-token", help="copy the API token to the clipboard after confirmation")
    return parser


def main(argv: Sequence[str] | None = None, *, io: IO | None = None, root: Path | None = None) -> int:
    args = build_parser().parse_args(argv)
    console: IO = io or ConsoleIO()
    base = (root or BASE_DIR).resolve()
    if root is None:
        os.chdir(base)  # .env and ./data/app.db are resolved relative to the current directory by the application
    try:
        if args.command == "init":
            return init(console, base, output=args.output)
        if args.command == "check":
            if Path(args.file).name != args.file:
                raise BootstrapError("--file must be a file name, not a path")
            return run_check(console, base, args.file)
        if args.command == "migrate":
            return migrate(console, base)
        if args.command == "run":
            return run_server(console, base)
        return copy_token(console, base)
    except BootstrapError as exc:
        console.say(f"[FAIL] {exc}")
        return 1
    except (KeyboardInterrupt, EOFError):
        console.say("[INFO] Aborted.")
        return 130
    except Exception as exc:  # noqa: BLE001 - never print a traceback or message: they could carry a value
        console.say(f"[FAIL] unexpected error ({type(exc).__name__}); nothing sensitive is shown")
        return 1


if __name__ == "__main__":
    sys.exit(main())
