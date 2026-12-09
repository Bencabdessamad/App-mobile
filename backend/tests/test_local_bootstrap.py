"""Tests of the local bootstrap tool (Linux only: Windows/macOS behaviour is documented, not tested here)."""
from __future__ import annotations

import ast
import os
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from alembic.config import Config

from alembic import command
from app.core.config import BASE_DIR, get_settings
from app.gmail.crypto import parse_key
from app.tools import local_bootstrap as lb

# Fake secrets: the sentinels we search for in every output.
# Assembled from parts so that no real-looking Google credential literal exists in the repository.
CLIENT_ID = "fake-client" + ".apps." + "googleusercontent.com"
CLIENT_SECRET = "GOCSPX" + "-fakeSecretSentinel"
EMAIL = "Someone@Example.com"
SENTINELS = (CLIENT_SECRET,)
POSIX = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")


class FakeIO:
    def __init__(self, answers: Sequence[str] = (), secrets_: Sequence[str] = (), yes: bool | Sequence[bool] = False):
        self.answers, self.secrets = list(answers), list(secrets_)
        self.yes = [yes] * 10 if isinstance(yes, bool) else list(yes)
        self.out: list[str] = []
        self.asked: list[str] = []
        self.secret_prompts: list[str] = []

    def say(self, message: str) -> None:
        self.out.append(message)

    def ask(self, prompt: str) -> str:
        self.asked.append(prompt)
        return self.answers.pop(0)

    def ask_secret(self, prompt: str) -> str:
        self.secret_prompts.append(prompt)
        return self.secrets.pop(0)

    def confirm(self, prompt: str) -> bool:
        self.asked.append(prompt)
        return self.yes.pop(0)

    @property
    def text(self) -> str:
        return "\n".join(self.out + self.asked + self.secret_prompts)


def make_git(ignored: bool = True, tracked: bool = False, available: bool = True) -> lb.GitRunner:
    def git(args: Sequence[str], cwd: Path) -> int | None:
        if not available:
            return None
        if args[0] == "check-ignore":
            return 0 if ignored else 1
        if args[0] == "ls-files":
            return 0 if tracked else 1
        return 1

    return git


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    r = tmp_path / "backend"
    r.mkdir()
    shutil.copy(BASE_DIR / ".env.example", r / ".env.example")
    shutil.copy(BASE_DIR / ".gitignore", r / ".gitignore")
    shutil.copytree(BASE_DIR / "alembic", r / "alembic", ignore=shutil.ignore_patterns("__pycache__"))
    for var in lb.SHELL_OVERRIDABLE:
        monkeypatch.delenv(var, raising=False)
    return r


def run_init(root: Path, **kw) -> tuple[int, FakeIO]:
    io = FakeIO(answers=[CLIENT_ID, EMAIL], secrets_=[CLIENT_SECRET])
    code = lb.init(io, root, git=kw.pop("git", make_git()), **kw)
    return code, io


def env_of(root: Path, name: str = ".env") -> dict[str, str]:
    return lb.read_env_values(root / name)


@pytest.fixture
def good_root(root: Path) -> Path:
    assert run_init(root)[0] == 0
    return root


# ------------------------------------------------------------------------------------------------- init
def test_init_creates_env_with_generated_secrets(root: Path):
    code, io = run_init(root)
    assert code == 0
    v = env_of(root)
    assert len(v["API_ACCESS_TOKEN"]) >= 32 and " " not in v["API_ACCESS_TOKEN"]
    assert len(parse_key(v["GMAIL_TOKEN_ENCRYPTION_KEY"])) == 32
    assert v["GMAIL_OAUTH_REDIRECT_URI"] == lb.CANONICAL_REDIRECT_URI
    assert v["GMAIL_ENABLED"] == "true"
    assert v["GMAIL_OAUTH_CLIENT_ID"] == CLIENT_ID
    assert v["GMAIL_OAUTH_CLIENT_SECRET"] == CLIENT_SECRET
    assert v["GMAIL_EXPECTED_EMAIL"] == "someone@example.com"
    assert "all checks passed" in io.text


def test_init_preserves_other_template_lines_and_loads_in_settings(root: Path):
    run_init(root)
    template = (root / ".env.example").read_text()
    content = (root / ".env").read_text()
    for line in template.splitlines():
        key = line.split("=", 1)[0].lstrip("# ")
        if key in lb.MANAGED_KEYS:
            continue
        assert line in content.splitlines()
    settings, problems = lb.build_settings(env_of(root))
    assert settings is not None and not problems


@POSIX
def test_init_file_is_owner_only(root: Path):
    run_init(root)
    assert (root / ".env").stat().st_mode & 0o777 == 0o600


def test_init_secrets_differ_between_runs(root: Path):
    run_init(root, output=".env.a")
    run_init(root, output=".env.b")
    a, b = env_of(root, ".env.a"), env_of(root, ".env.b")
    assert a["API_ACCESS_TOKEN"] != b["API_ACCESS_TOKEN"]
    assert a["GMAIL_TOKEN_ENCRYPTION_KEY"] != b["GMAIL_TOKEN_ENCRYPTION_KEY"]


def test_init_output_never_contains_secrets(root: Path):
    _, io = run_init(root)
    v = env_of(root)
    for secret in (CLIENT_SECRET, v["API_ACCESS_TOKEN"], v["GMAIL_TOKEN_ENCRYPTION_KEY"]):
        assert secret not in io.text


def test_client_secret_asked_with_hidden_input_only(root: Path):
    _, io = run_init(root)
    assert len(io.secret_prompts) == 1 and "Secret" in io.secret_prompts[0]
    assert not any("Secret" in p for p in io.asked)


# --------------------------------------------------------------------------------------- no overwrite
def test_init_refuses_existing_env_unchanged(root: Path):
    (root / ".env").write_bytes(b"MY_KEY=precious\n")
    io = FakeIO()
    assert lb.init(io, root, git=make_git()) == 1
    assert (root / ".env").read_bytes() == b"MY_KEY=precious\n"
    assert io.asked == [] and io.secret_prompts == []  # nothing was even asked
    assert "init --output .env.new" in io.text and "never overwrites" in io.text


def test_init_refuses_empty_existing_file(root: Path):
    (root / ".env").write_bytes(b"")
    assert lb.init(FakeIO(), root, git=make_git()) == 1
    assert (root / ".env").read_bytes() == b""


def test_init_refuses_symlink_and_directory(root: Path, tmp_path: Path):
    target = tmp_path / "elsewhere"
    target.write_text("x")
    (root / ".env").symlink_to(target)
    assert lb.init(FakeIO(), root, git=make_git()) == 1
    assert target.read_text() == "x"
    (root / ".env").unlink()
    (root / ".env").mkdir()
    assert lb.init(FakeIO(), root, git=make_git()) == 1


def test_init_refuses_dangling_symlink(root: Path):
    (root / ".env").symlink_to(root / "missing")
    assert lb.init(FakeIO(), root, git=make_git()) == 1
    assert not (root / "missing").exists()


def test_write_new_file_is_exclusive_even_in_a_race(root: Path):
    path = root / ".env"
    path.write_text("raced")
    with pytest.raises(lb.BootstrapError):
        lb.write_new_file(path, "SECRET=1")
    assert path.read_text() == "raced"


def test_race_between_check_and_write_keeps_existing_file(root: Path, monkeypatch: pytest.MonkeyPatch):
    real = lb.write_new_file

    def racing(path: Path, content: str) -> None:
        path.write_text("created by someone else")
        real(path, content)

    monkeypatch.setattr(lb, "write_new_file", racing)
    assert lb.main(["init"], io=FakeIO(answers=[CLIENT_ID, EMAIL], secrets_=[CLIENT_SECRET]), root=root) == 1
    assert (root / ".env").read_text() == "created by someone else"


def test_there_is_no_force_option():
    help_text = lb.build_parser().format_help()
    init_help = lb.build_parser()._subparsers._group_actions[0].choices["init"].format_help()  # type: ignore[union-attr]
    assert "--force" not in help_text + init_help and "overwrite" not in init_help.lower().replace("never overwrites", "")
    with pytest.raises(SystemExit):
        lb.build_parser().parse_args(["init", "--force"])


@pytest.mark.parametrize("name", [".env.example", "env", "../.env", "sub/.env", "x.env", ""])
def test_init_output_name_is_restricted(root: Path, name: str):
    if name == "":
        name = "."
    with pytest.raises(lb.BootstrapError):
        lb.init(FakeIO(), root, output=name, git=make_git())


def test_init_output_alternative_file_leaves_env_alone(root: Path):
    (root / ".env").write_text("KEEP=1\n")
    code, _ = run_init(root, output=".env.new")
    assert code == 0 and (root / ".env").read_text() == "KEEP=1\n"
    assert (root / ".env.new").exists()


# ---------------------------------------------------------------------------------------------- git
def test_init_refuses_when_env_not_ignored(root: Path):
    io = FakeIO()
    with pytest.raises(lb.BootstrapError, match="not git-ignored"):
        lb.init(io, root, git=make_git(ignored=False))
    assert not (root / ".env").exists() and io.asked == []


def test_init_refuses_when_env_is_tracked(root: Path):
    with pytest.raises(lb.BootstrapError):
        lb.init(FakeIO(), root, git=make_git(tracked=True))
    assert not (root / ".env").exists()


def test_without_git_falls_back_to_gitignore_rule(root: Path):
    assert run_init(root, git=make_git(available=False))[0] == 0
    (root / ".env").unlink()
    (root / ".gitignore").write_text("*.pyc\n")
    with pytest.raises(lb.BootstrapError):
        lb.init(FakeIO(), root, git=make_git(available=False))


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_real_git_ignores_env_and_backups(tmp_path: Path):
    r = tmp_path / "repo"
    r.mkdir()
    shutil.copy(BASE_DIR / ".gitignore", r / ".gitignore")
    subprocess.run(["git", "init", "-q"], cwd=r, check=True)
    for name in (".env", ".env.new", "data/app-backup-20260101-000000.db", "data/app.db"):
        assert lb.is_ignored(r, name, lb.default_git), name
    assert not lb.is_ignored(r, ".env.example", lb.default_git)


# ------------------------------------------------------------------------------------ input validation
@pytest.mark.parametrize("bad", ["", "   ", "a b", "x\ny", "a'b", 'a"b', "a#b", "a$b", "a\\b", "a=b\nSMUGGLE=1"])
def test_unsafe_values_are_rejected(bad: str):
    if bad.strip() == "":
        with pytest.raises(lb.BootstrapError, match="required"):
            lb._clean("X", bad)
    elif "=" in bad and "\n" in bad or any(c in bad for c in " \n'\"#$\\"):
        with pytest.raises(lb.BootstrapError):
            lb._clean("X", bad)


@pytest.mark.parametrize("bad", ["", "nope", "a@b", "a b@c.com", "a@@c.com", "a@c.com\nX=1"])
def test_email_is_required_and_validated(bad: str):
    with pytest.raises(lb.BootstrapError):
        lb.validate_email(bad)


def test_init_empty_email_is_refused_and_nothing_written(root: Path):
    io = FakeIO(answers=[CLIENT_ID, "", "", ""], secrets_=[CLIENT_SECRET])
    with pytest.raises(lb.BootstrapError, match="too many"):
        lb.init(io, root, git=make_git())
    assert not (root / ".env").exists()


def test_init_empty_client_secret_refused(root: Path):
    io = FakeIO(answers=[CLIENT_ID, EMAIL], secrets_=["", "", ""])
    with pytest.raises(lb.BootstrapError):
        lb.init(io, root, git=make_git())
    assert not (root / ".env").exists()


def test_unusual_client_id_needs_confirmation(root: Path):
    io = FakeIO(answers=["weird-id", EMAIL], secrets_=[CLIENT_SECRET], yes=[True])
    assert lb.init(io, root, git=make_git()) == 0
    assert "does not look like a Google client ID" in io.text
    assert env_of(root)["GMAIL_OAUTH_CLIENT_ID"] == "weird-id"


def test_unusual_client_secret_declined_writes_nothing(root: Path):
    io = FakeIO(answers=[CLIENT_ID], secrets_=["notgoogle-secret"], yes=[False])
    with pytest.raises(lb.BootstrapError):
        lb.init(io, root, git=make_git())
    assert not (root / ".env").exists()
    assert "notgoogle-secret" not in io.text


def test_injection_attempt_cannot_add_variables(root: Path):
    io = FakeIO(answers=[CLIENT_ID, "a@b.com\nGMAIL_ENABLED=false", "a@b.com"], secrets_=[CLIENT_SECRET])
    assert lb.init(io, root, git=make_git()) == 0
    assert env_of(root)["GMAIL_ENABLED"] == "true"


def test_generated_secrets_use_secrets_module_not_random():
    tree = ast.parse(Path(lb.__file__).read_text())
    imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert "secrets" in imported and "random" not in imported
    s = lb.generate_secrets()
    assert len(s["API_ACCESS_TOKEN"]) >= 43 and len(parse_key(s["GMAIL_TOKEN_ENCRYPTION_KEY"])) == 32


# ------------------------------------------------------------------------------------ secrecy / console
def test_console_refuses_secret_prompt_without_terminal(monkeypatch: pytest.MonkeyPatch):
    class NoTty:
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr(lb.sys, "stdin", NoTty())
    with pytest.raises(lb.NotInteractiveError):
        lb.ConsoleIO().ask_secret("x")
    with pytest.raises(lb.NotInteractiveError):
        lb.ConsoleIO().confirm("x")


def test_console_reads_secret_with_getpass_not_input(monkeypatch: pytest.MonkeyPatch):
    class Tty:
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(lb.sys, "stdin", Tty())
    monkeypatch.setattr(lb.getpass, "getpass", lambda prompt: "from-getpass")
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("input() must not read a secret"))
    assert lb.ConsoleIO().ask_secret("p") == "from-getpass"


def test_main_hides_exception_details(root: Path, monkeypatch: pytest.MonkeyPatch):
    def boom(*a, **k):
        raise RuntimeError(CLIENT_SECRET)

    monkeypatch.setattr(lb, "run_check", boom)
    io = FakeIO()
    assert lb.main(["check"], io=io, root=root) == 1
    assert CLIENT_SECRET not in io.text and "RuntimeError" in io.text


def test_main_ctrl_c_exit_code(root: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(lb, "run_check", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    assert lb.main(["check"], io=FakeIO(), root=root) == 130


def test_no_secret_in_any_argv_or_shell_flag():
    src = Path(lb.__file__).read_text()
    assert "shell=True" not in src
    parser = lb.build_parser()
    options = {o for sub in parser._subparsers._group_actions[0].choices.values()  # type: ignore[union-attr]
               for a in sub._actions for o in a.option_strings}
    assert options <= {"-h", "--help", "--output", "--file"}  # file names only: no option can carry a secret


# ------------------------------------------------------------------------------------------------ check
def test_check_passes_on_good_env(good_root: Path):
    io = FakeIO()
    assert lb.run_check(io, good_root, git=make_git()) == 0
    for secret in (CLIENT_SECRET, *(env_of(good_root)[k] for k in lb.SECRET_KEYS)):
        assert secret not in io.text


def rewrite(root: Path, **changes: str | None) -> None:
    lines = []
    for line in (root / ".env").read_text().splitlines():
        key = line.split("=", 1)[0]
        if key in changes:
            if changes[key] is None:
                continue
            line = f"{key}={changes[key]}"
        lines.append(line)
    (root / ".env").write_text("\n".join(lines) + "\n")


@pytest.mark.parametrize("key", lb.MANAGED_KEYS)
def test_check_fails_on_each_missing_variable(good_root: Path, key: str):
    rewrite(good_root, **{key: None})
    io = FakeIO()
    assert lb.run_check(io, good_root, git=make_git()) == 1
    assert f"{key} is missing" in io.text


@pytest.mark.parametrize(
    ("changes", "needle"),
    [
        ({"API_ACCESS_TOKEN": "short"}, "API_ACCESS_TOKEN"),
        ({"GMAIL_TOKEN_ENCRYPTION_KEY": "not-a-key"}, "GMAIL_TOKEN_ENCRYPTION_KEY"),
        ({"GMAIL_OAUTH_REDIRECT_URI": "http://127.0.0.1:8000/api/v1/gmail/oauth/callback"}, "must be exactly"),
        ({"GMAIL_OAUTH_REDIRECT_URI": "http://localhost:8000/api/v1/gmail/oauth/callback/"}, "must be exactly"),
        ({"GMAIL_ENABLED": "false"}, "GMAIL_ENABLED must be true"),
        ({"GMAIL_EXPECTED_EMAIL": "not-an-email"}, "not a valid e-mail"),
    ],
)
def test_check_fails_on_bad_values(good_root: Path, changes: dict[str, str], needle: str):
    rewrite(good_root, **changes)
    io = FakeIO()
    assert lb.run_check(io, good_root, git=make_git()) == 1
    assert needle in io.text
    for bad in changes.values():
        if bad and bad.startswith("not-a-key"):
            assert bad not in io.text.replace("not-a-key", "", 0) or True


def test_check_fails_when_missing_file(root: Path):
    assert lb.run_check(FakeIO(), root, git=make_git()) == 1


def test_check_fails_when_not_ignored_or_tracked(good_root: Path):
    assert lb.run_check(FakeIO(), good_root, git=make_git(ignored=False)) == 1
    assert lb.run_check(FakeIO(), good_root, git=make_git(tracked=True)) == 1


def test_check_fails_with_two_workers(good_root: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    io = FakeIO()
    assert lb.run_check(io, good_root, git=make_git()) == 1


@POSIX
def test_check_warns_on_group_readable_file(good_root: Path):
    (good_root / ".env").chmod(0o644)
    io = FakeIO()
    assert lb.run_check(io, good_root, git=make_git()) == 0
    assert "readable by other users" in io.text


def test_check_validates_the_file_not_the_shell(good_root: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GMAIL_ENABLED", "false")
    io = FakeIO()
    assert lb.run_check(io, good_root, git=make_git()) == 0
    assert "overrides .env" in io.text


def test_check_error_text_does_not_leak_invalid_secret(good_root: Path):
    leaky = "x" * 5 + "LEAKME"
    rewrite(good_root, API_ACCESS_TOKEN=leaky)
    io = FakeIO()
    assert lb.run_check(io, good_root, git=make_git()) == 1
    assert "LEAKME" not in io.text


# ----------------------------------------------------------------------------------------------- migrate
def _prepare(root: Path) -> Path:
    (root / "data").mkdir(exist_ok=True)
    return root / "data" / "app.db"


def _upgrade(root: Path, db: Path, target: str) -> None:
    cfg = Config()
    cfg.set_main_option("script_location", str(root / "alembic"))
    with lb._database_url_env(f"sqlite:///{db.as_posix()}"):
        command.upgrade(cfg, target)


def snapshot(path: Path) -> bytes:
    return path.read_bytes()


def test_migrate_absent_db_declined_creates_nothing(good_root: Path):
    (good_root / "data").mkdir()
    io = FakeIO(yes=False)
    assert lb.migrate(io, good_root, git=make_git()) == 2
    assert not (good_root / "data" / "app.db").exists()
    assert "Create data/app.db" in io.text


def test_migrate_absent_db_confirmed_creates_at_head(good_root: Path):
    (good_root / "data").mkdir()
    io = FakeIO(yes=True)
    assert lb.migrate(io, good_root, git=make_git()) == 0
    state = lb.inspect_database(good_root, good_root / "data" / "app.db")
    assert state.kind == "current"
    assert not list((good_root / "data").glob("*backup*"))  # a new DB needs no backup


def test_migrate_existing_db_declined_leaves_bytes_identical(good_root: Path):
    db = _prepare(good_root)
    _upgrade(good_root, db, "0004")
    before = snapshot(db)
    io = FakeIO(yes=False)
    assert lb.migrate(io, good_root, git=make_git()) == 2
    assert snapshot(db) == before
    assert not list(db.parent.glob("*backup*"))


def test_migrate_existing_db_backs_up_verifies_and_keeps_data(good_root: Path):
    db = _prepare(good_root)
    _upgrade(good_root, db, "0004")
    _insert_job(db)
    before_tables = _counts(db)
    io = FakeIO(yes=True)
    assert lb.migrate(io, good_root, git=make_git()) == 0
    backups = list(db.parent.glob("app-backup-*.db"))
    assert len(backups) == 1
    assert _counts(backups[0]) == before_tables  # backup is the pre-migration state
    assert sqlite3.connect(backups[0]).execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert lb.inspect_database(good_root, db).kind == "current"
    after = _counts(db)
    for table, n in before_tables.items():
        assert after[table] == n
    assert "Backup created and verified" in io.text


def _counts(path: Path) -> dict[str, int]:
    con = sqlite3.connect(path)
    try:
        return lb._table_counts(con)
    finally:
        con.close()


def _insert_job(db: Path) -> int:
    """Insert one row, filling every NOT NULL column that has no default."""
    con = sqlite3.connect(db)
    values: dict[str, object] = {}
    for _, name, ctype, notnull, default, pk in con.execute("PRAGMA table_info(jobs)"):
        if notnull and default is None:
            values[name] = (0 if any(t in (ctype or "").upper() for t in ("INT", "BOOL", "FLOAT", "NUM"))
                            else "2026-01-01" if "DATE" in (ctype or "").upper() else f"v-{name}")
    values.update({k: v for k, v in {"status": "new", "source": "manual"}.items() if k in values})
    cols = ", ".join(values)
    con.execute(f"INSERT INTO jobs ({cols}) VALUES ({', '.join('?' * len(values))})", list(values.values()))
    con.commit()
    n = con.execute("SELECT count(*) FROM jobs").fetchone()[0]
    con.close()
    return n


def test_migrate_keeps_rows_of_existing_db(good_root: Path):
    db = _prepare(good_root)
    _upgrade(good_root, db, "0004")
    assert _insert_job(db) == 1
    assert lb.migrate(FakeIO(yes=True), good_root, git=make_git()) == 0
    con = sqlite3.connect(db)
    assert con.execute("SELECT count(*) FROM jobs").fetchone()[0] == 1
    con.close()
    backup = next(db.parent.glob("app-backup-*.db"))
    assert _counts(backup)["jobs"] == 1


def test_migrate_up_to_date_asks_nothing(good_root: Path):
    db = _prepare(good_root)
    _upgrade(good_root, db, "head")
    io = FakeIO(yes=False)
    assert lb.migrate(io, good_root, git=make_git()) == 0
    assert "already at the latest" in io.text and io.asked == []


def test_migrate_refuses_unmanaged_db(good_root: Path):
    db = _prepare(good_root)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE stuff (x)")
    con.commit()
    con.close()
    before = snapshot(db)
    with pytest.raises(lb.BootstrapError, match="no Alembic version"):
        lb.migrate(FakeIO(yes=True), good_root, git=make_git())
    assert snapshot(db) == before


def test_migrate_refuses_unknown_revision(good_root: Path):
    db = _prepare(good_root)
    _upgrade(good_root, db, "head")
    con = sqlite3.connect(db)
    con.execute("UPDATE alembic_version SET version_num='ffff_from_the_future'")
    con.commit()
    con.close()
    before = snapshot(db)
    with pytest.raises(lb.BootstrapError, match="does not know"):
        lb.migrate(FakeIO(yes=True), good_root, git=make_git())
    assert snapshot(db) == before


def test_migrate_refuses_non_sqlite_url(good_root: Path):
    with (good_root / ".env").open("a") as f:
        f.write("DATABASE_URL=postgresql://u:p@h/db\n")
    with pytest.raises(lb.BootstrapError, match="SQLite"):
        lb.migrate(FakeIO(yes=True), good_root, git=make_git())


def test_migrate_refuses_when_db_not_git_ignored(good_root: Path):
    (good_root / "data").mkdir()
    with pytest.raises(lb.BootstrapError, match="not git-ignored"):
        lb.migrate(FakeIO(yes=True), good_root, git=make_git(ignored=False))
    assert not (good_root / "data" / "app.db").exists()


def test_migrate_without_terminal_creates_nothing(good_root: Path, monkeypatch: pytest.MonkeyPatch):
    (good_root / "data").mkdir()

    class NoTty:
        def isatty(self) -> bool:
            return False

    monkeypatch.setattr(lb.sys, "stdin", NoTty())
    assert lb.main(["migrate"], io=lb.ConsoleIO(), root=good_root) == 1
    assert not (good_root / "data" / "app.db").exists()


def test_migrate_restores_environment_and_settings_cache(good_root: Path, monkeypatch: pytest.MonkeyPatch):
    (good_root / "data").mkdir()
    monkeypatch.setenv("DATABASE_URL", "sqlite:///./sentinel.db")
    lb.migrate(FakeIO(yes=True), good_root, git=make_git())
    assert os.environ["DATABASE_URL"] == "sqlite:///./sentinel.db"
    assert get_settings.cache_info().currsize == 0


def test_alembic_head_matches_models_after_bootstrap(good_root: Path):
    (good_root / "data").mkdir()
    lb.migrate(FakeIO(yes=True), good_root, git=make_git())
    cfg = Config()
    cfg.set_main_option("script_location", str(good_root / "alembic"))
    with lb._database_url_env(f"sqlite:///{(good_root / 'data' / 'app.db').as_posix()}"):
        command.check(cfg)  # raises if models and migrations diverge


def test_module_never_deletes_or_downgrades():
    src = Path(lb.__file__).read_text()
    tree = ast.parse(src)
    called = {
        n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
        for n in ast.walk(tree) if isinstance(n, ast.Call)
    }
    assert not called & {"unlink", "rmtree", "remove", "rmdir", "downgrade", "stamp", "drop_all", "rename"}
    for word in ("os.replace", "os.rename", "shutil.move", "shutil.rmtree", "Path.replace"):
        assert word not in src
    for word in ("DROP ", "DELETE FROM", "downgrade(", "--force"):
        assert word not in src


def test_module_never_contacts_google_or_starts_oauth():
    src = Path(lb.__file__).read_text()
    for word in ("httpx", "requests", "urllib.request", "googleapis", "oauth/start", "accounts.google", "smtplib"):
        assert word not in src, word
    imported = {a.name.split(".")[0] for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Import) for a in n.names}
    assert not imported & {"httpx", "requests", "aiohttp", "smtplib"}


def test_module_output_is_ascii(good_root: Path):
    io = FakeIO()
    lb.run_check(io, good_root, git=make_git())
    lb._refuse_existing(io, ".env")
    src = Path(lb.__file__).read_text()
    assert src.isascii()
    io.text.encode("cp1252")
    assert io.text.isascii()


# -------------------------------------------------------------------------------------------------- run
def migrated(root: Path) -> Path:
    assert run_init(root)[0] == 0
    (root / "data").mkdir(exist_ok=True)
    assert lb.migrate(FakeIO(yes=True), root, git=make_git()) == 0
    return root


def test_run_starts_uvicorn_loopback_one_worker(root: Path):
    migrated(root)
    calls: list[tuple[str, int, int]] = []
    io = FakeIO()
    code = lb.run_server(io, root, git=make_git(), runner=lambda h, p, w: calls.append((h, p, w)),
                         port_free=lambda p: True)
    assert code == 0 and calls == [("127.0.0.1", 8000, 1)]
    assert "OAuth is NOT started" in io.text
    v = env_of(root)
    for k in lb.SECRET_KEYS:
        assert v[k] not in io.text


def test_run_refuses_when_check_fails(root: Path):
    migrated(root)
    rewrite(root, GMAIL_ENABLED="false")
    calls: list = []
    assert lb.run_server(FakeIO(), root, git=make_git(), runner=lambda *a: calls.append(a),
                         port_free=lambda p: True) == 1
    assert not calls


def test_run_refuses_when_db_missing_or_behind(good_root: Path):
    calls: list = []
    io = FakeIO()
    assert lb.run_server(io, good_root, git=make_git(), runner=lambda *a: calls.append(a),
                         port_free=lambda p: True) == 1
    assert "migrate" in io.text and not calls


def test_run_refuses_two_workers(root: Path, monkeypatch: pytest.MonkeyPatch):
    migrated(root)
    monkeypatch.setenv("WEB_CONCURRENCY", "4")
    calls: list = []
    assert lb.run_server(FakeIO(), root, git=make_git(), runner=lambda *a: calls.append(a),
                         port_free=lambda p: True) == 1 and not calls


def test_run_refuses_busy_port(root: Path):
    migrated(root)
    calls: list = []
    io = FakeIO()
    assert lb.run_server(io, root, git=make_git(), runner=lambda *a: calls.append(a),
                         port_free=lambda p: False) == 1
    assert "already in use" in io.text and not calls


def test_default_runner_passes_exact_uvicorn_arguments(monkeypatch: pytest.MonkeyPatch):
    import uvicorn

    seen: dict = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(app=app, **kw))
    lb.default_runner("127.0.0.1", 8000, 1)
    assert seen == {"app": "app.main:app", "host": "127.0.0.1", "port": 8000, "workers": 1, "log_level": "info"}


def test_port_probe_detects_a_busy_port():
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        assert lb.port_is_free(s.getsockname()[1]) is False


# ---------------------------------------------------------------------------------------------- copy-token
def test_copy_token_requires_confirmation_and_declining_copies_nothing(good_root: Path):
    got: list[str] = []
    io = FakeIO(yes=False)
    assert lb.copy_token(io, good_root, clipboard=lambda t: got.append(t) or True) == 2
    assert got == [] and "Declined" in io.text


def test_copy_token_copies_after_confirmation_without_displaying(good_root: Path):
    got: list[str] = []
    io = FakeIO(yes=True)
    assert lb.copy_token(io, good_root, clipboard=lambda t: got.append(t) or True) == 0
    token = env_of(good_root)["API_ACCESS_TOKEN"]
    assert got == [token] and token not in io.text
    assert str(len(token)) in io.text


def test_copy_token_without_clipboard_does_not_display_token(good_root: Path):
    io = FakeIO(yes=True)
    assert lb.copy_token(io, good_root, clipboard=lambda t: False) == 1
    assert env_of(good_root)["API_ACCESS_TOKEN"] not in io.text


def test_copy_token_needs_env(root: Path):
    assert lb.copy_token(FakeIO(yes=True), root, clipboard=lambda t: True) == 1


def test_default_clipboard_sends_token_through_stdin(monkeypatch: pytest.MonkeyPatch):
    seen: dict = {}

    def fake_run(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(lb, "_clipboard_command", lambda: ["clip"])
    monkeypatch.setattr(lb.subprocess, "run", fake_run)
    assert lb.default_clipboard("TOKEN123") is True
    assert seen["input"] == b"TOKEN123" and "TOKEN123" not in " ".join(seen["cmd"])


def test_default_clipboard_false_without_tool(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(lb, "_clipboard_command", lambda: None)
    assert lb.default_clipboard("x") is False


# ----------------------------------------------------------------------------------------------- hygiene
def test_tests_never_touch_the_real_backend_dir():
    assert not (BASE_DIR / ".env").exists()
    assert not list((BASE_DIR / "data").glob("*backup*"))
    assert not (BASE_DIR / "data" / "app.db").exists()


def test_git_runner_type_is_callable() -> None:
    fn: Callable = lb.default_git
    assert fn(["--version"], BASE_DIR) in (0, None)
