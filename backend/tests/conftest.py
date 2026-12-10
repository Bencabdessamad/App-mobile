from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as app_main
from app.api.deps import (
    get_ai_analyzer,
    get_connector_registry,
    get_google_oauth_client,
    get_oauth_flow_store,
    get_session_factory,
    reset_gmail_sync_service,
)
from app.connectors import ConnectorRegistry
from app.connectors.remotive import RemotiveConnector
from app.connectors.unavailable import IndeedConnector, LinkedInConnector
from app.core.config import Settings, get_settings
from app.core.database import create_db_engine, get_db
from app.gmail import single_worker
from app.gmail.crypto import generate_key
from app.gmail.oauth import GoogleOAuthClient
from app.main import app
from app.models import Base
from app.profile import Profile, load_profile_file

from .fakes_gmail import FakeGmail
from .fakes_google import CLIENT_ID, CLIENT_SECRET, FakeGoogle
from .sync_helpers import World, WorldFactory

MASTER_CV = Path(__file__).resolve().parent.parent / "data" / "master_cv.json"
TEST_API_TOKEN = "test-api-token-" + "a1b2c3d4" * 4  # fake, test-only
AUTH_HEADERS = {"Authorization": f"Bearer {TEST_API_TOKEN}"}


@pytest.fixture(autouse=True)
def _api_token(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every test runs against an API protected by a (fake) token; the settings cache is rebuilt around it."""
    monkeypatch.setenv("API_ACCESS_TOKEN", TEST_API_TOKEN)
    for var in ("GMAIL_ENABLED", "GMAIL_TOKEN_ENCRYPTION_KEY", "DEBUG"):
        monkeypatch.delenv(var, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _isolated_gmail_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Fresh in-memory OAuth flow per test, and a throw-away single-worker lock file (never data/)."""
    monkeypatch.setattr(single_worker, "LOCK_PATH", tmp_path / "gmail-oauth.lock")
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    get_oauth_flow_store.cache_clear()
    reset_gmail_sync_service()
    # The lifespan builds the sync service on the default database: never let a test reach data/app.db.
    lifespan_engine = create_db_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(lifespan_engine)
    lifespan_factory = sessionmaker(bind=lifespan_engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(app_main, "get_session_factory", lambda: lifespan_factory)
    yield
    get_oauth_flow_store.cache_clear()
    reset_gmail_sync_service()
    lifespan_engine.dispose()


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Safety net: any request that is not served by a MockTransport fails the test."""

    async def _blocked(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Real network access attempted in a test")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _blocked)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _blocked)


def make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "remotive_min_request_interval_seconds": 0,
        "http_backoff_base_seconds": 1,
        "http_backoff_max_seconds": 10,
        "http_max_retries": 2,
        "scheduler_enabled": False,
        "database_url": "sqlite://",
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)


class FakeRemotive:
    """Scriptable stand-in for the Remotive HTTP API (served through httpx.MockTransport)."""

    def __init__(self) -> None:
        self.payload: Any = {"job-count": 0, "jobs": []}
        self.status_code = 200
        self.raw_body: bytes | None = None
        self.exception: Exception | None = None
        self.script: list[Callable[[httpx.Request], httpx.Response]] = []
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.script:
            return self.script.pop(0)(request)
        if self.exception is not None:
            raise self.exception
        if self.raw_body is not None:
            return httpx.Response(self.status_code, content=self.raw_body)
        return httpx.Response(self.status_code, json=self.payload)


def remotive_record(n: int = 1, **overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": n,
        "url": f"https://remotive.com/remote-jobs/software-dev/job-{n}",
        "title": f"Python Developer {n}",
        "company_name": "Acme",
        "company_logo": "https://remotive.com/job/1/logo",
        "category": "Software Development",
        "job_type": "full_time",
        "publication_date": "2026-03-01T10:23:26",
        "candidate_required_location": "Worldwide",
        "salary": "$40,000 - $50,000",
        "description": "<p>Build <b>APIs</b> &amp; services</p>",
    }
    record.update(overrides)
    return record


@pytest.fixture()
def remotive() -> FakeRemotive:
    return FakeRemotive()


@pytest.fixture()
def sleeps() -> list[float]:
    return []


@pytest.fixture()
def registry(remotive: FakeRemotive, sleeps: list[float]) -> ConnectorRegistry:
    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    connector = RemotiveConnector(
        make_settings(), transport=httpx.MockTransport(remotive), sleep=fake_sleep
    )
    return ConnectorRegistry([connector, LinkedInConnector(), IndeedConnector()])


@pytest.fixture()
def session_factory(engine: Engine) -> Callable[[], Session]:
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)




@pytest.fixture()
def engine() -> Iterator[Engine]:
    """Isolated in-memory SQLite database, fresh for every test."""
    eng = create_db_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(eng)
    yield eng
    Base.metadata.drop_all(eng)
    eng.dispose()


@pytest.fixture()
def db(engine: Engine) -> Iterator[Session]:
    session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)()
    yield session
    session.close()


@pytest.fixture()
def _app_overrides(
    engine: Engine, registry: ConnectorRegistry, session_factory: Callable[[], Session]
) -> Iterator[None]:
    factory = session_factory

    def override_get_db() -> Iterator[Session]:
        session = factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_session_factory] = lambda: factory
    app.dependency_overrides[get_connector_registry] = lambda: registry
    app.dependency_overrides[get_ai_analyzer] = lambda: None  # deterministic mode unless a test opts in
    yield
    app.dependency_overrides.clear()


@pytest.fixture()
def client(_app_overrides: None) -> Iterator[TestClient]:
    """Authenticated client (sends the test API token)."""
    with TestClient(app, headers=AUTH_HEADERS) as c:
        yield c


@pytest.fixture()
def anon_client(_app_overrides: None) -> Iterator[TestClient]:
    """Client that sends no credentials."""
    with TestClient(app) as c:
        yield c


def job_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "title": "Backend Engineer",
        "company": "Acme",
        "source_url": "https://example.com/jobs/1",
    }
    payload.update(overrides)
    return payload


@pytest.fixture(scope="session")
def profile() -> "Profile":
    """The real, restored master CV (read-only)."""
    return load_profile_file(MASTER_CV)


# ---- Gmail OAuth (J2): Google is always a MockTransport ---------------------------------------------
@pytest.fixture()
def gmail_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Environment of a fully configured Gmail connection (fake credentials)."""
    values = {
        "GMAIL_ENABLED": "true", "GMAIL_TOKEN_ENCRYPTION_KEY": generate_key(),
        "GMAIL_OAUTH_CLIENT_ID": CLIENT_ID, "GMAIL_OAUTH_CLIENT_SECRET": CLIENT_SECRET,
    }
    for k, v in values.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    return values


@pytest.fixture()
def google() -> Iterator[FakeGoogle]:
    fake = FakeGoogle()
    yield fake
    assert fake.unexpected == [], f"unexpected Google requests: {fake.unexpected}"  # nothing but the 3 endpoints


@pytest.fixture()
def gmail_app(_app_overrides: None, gmail_env: dict[str, str], google: FakeGoogle) -> Iterator[None]:
    app.dependency_overrides[get_google_oauth_client] = lambda: GoogleOAuthClient(
        get_settings(), transport=httpx.MockTransport(google)
    )
    yield


LOOPBACK = ("127.0.0.1", 50000)


@pytest.fixture()
def api(gmail_app: None) -> Iterator[TestClient]:
    """Authenticated API client (the CLI/curl side of the connection flow)."""
    # No `with`: the lifespan (and its single-worker lock) is not started; it has its own tests.
    yield TestClient(app, base_url="http://localhost:8000", headers=AUTH_HEADERS, client=LOOPBACK)


@pytest.fixture()
def browser(gmail_app: None) -> Iterator[TestClient]:
    """The browser of the backend host: loopback peer, Host localhost:8000, NO API token."""
    yield TestClient(app, base_url="http://localhost:8000", client=LOOPBACK, follow_redirects=False)


# ---- Gmail synchronisation (J3a): Gmail is always a MockTransport ------------------------------------
@pytest.fixture()
def fake_gmail() -> Iterator[FakeGmail]:
    fake = FakeGmail()
    yield fake
    assert fake.unexpected == [], f"unexpected Gmail requests: {fake.unexpected}"  # only GET gmail + POST token


@pytest.fixture()
def make_world(tmp_path: Path, fake_gmail: FakeGmail) -> Iterator[WorldFactory]:
    created: list[World] = []

    def factory(**overrides: Any) -> World:
        world = World(tmp_path, fake_gmail, **overrides)
        created.append(world)
        return world

    yield factory
    for w in created:
        w.engine.dispose()


@pytest.fixture()
def world(make_world: WorldFactory) -> World:
    return make_world()


@pytest.fixture()
def real_disconnect(world: World, google: FakeGoogle, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Make the REAL /gmail/disconnect route work on the World: same encryption key, fake Google."""
    monkeypatch.setenv("GMAIL_ENABLED", "true")
    monkeypatch.setenv("GMAIL_TOKEN_ENCRYPTION_KEY", world.key)
    monkeypatch.setenv("GMAIL_OAUTH_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GMAIL_OAUTH_CLIENT_SECRET", CLIENT_SECRET)
    get_settings.cache_clear()
    app.dependency_overrides[get_google_oauth_client] = lambda: GoogleOAuthClient(
        get_settings(), transport=httpx.MockTransport(google)
    )
    yield
    app.dependency_overrides.pop(get_google_oauth_client, None)
