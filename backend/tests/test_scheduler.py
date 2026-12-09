import asyncio
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import app.scheduler as sched
from app.core.config import Settings, get_settings
from app.main import create_app

from .conftest import make_settings


async def _job() -> None: ...


@pytest.fixture(autouse=True)
def _reset_scheduler_singleton() -> Iterator[None]:
    sched._active = None
    yield
    sched.stop_scheduler(sched._active)
    sched._active = None


def test_defaults_are_conservative() -> None:
    s = Settings(_env_file=None)
    assert s.scheduler_enabled is False
    assert s.collection_interval_minutes == 360  # 4 runs/day, Remotive's advised maximum
    assert s.http_max_retries == 2 and s.http_timeout_seconds == 15


def test_interval_cannot_be_set_below_one_hour() -> None:
    with pytest.raises(ValidationError):
        make_settings(collection_interval_minutes=5)


def test_env_variables_configure_scheduler(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCHEDULER_ENABLED", "true")
    monkeypatch.setenv("COLLECTION_INTERVAL_MINUTES", "720")
    s = Settings(_env_file=None)
    assert s.scheduler_enabled is True and s.collection_interval_minutes == 720


def test_build_scheduler_job_configuration() -> None:
    scheduler = sched.build_scheduler(make_settings(collection_interval_minutes=120), _job)
    job = scheduler.get_job(sched.JOB_ID)
    assert job is not None
    assert job.max_instances == 1 and job.coalesce is True
    assert job.trigger.interval.total_seconds() == 120 * 60  # type: ignore[attr-defined]
    assert not scheduler.running  # building never starts anything


def test_disabled_scheduler_is_not_started() -> None:
    async def run() -> None:
        assert sched.start_scheduler(make_settings(scheduler_enabled=False), _job) is None

    asyncio.run(run())


def test_start_is_idempotent_within_a_process_and_stop_is_clean() -> None:
    async def run() -> None:
        settings = make_settings(scheduler_enabled=True)
        first = sched.start_scheduler(settings, _job)
        assert first is not None and first.running
        assert sched.start_scheduler(settings, _job) is None  # no second scheduler
        sched.stop_scheduler(first)
        await asyncio.sleep(0)
        assert not first.running
        again = sched.start_scheduler(settings, _job)  # allowed once the first one is stopped
        assert again is not None
        sched.stop_scheduler(again)
        sched.stop_scheduler(None)  # harmless

    asyncio.run(run())


def test_app_lifespan_starts_and_stops_scheduler(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCHEDULER_ENABLED", "true")
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    get_settings.cache_clear()
    try:
        application = create_app()
        with TestClient(application) as c:
            scheduler = application.state.scheduler
            assert scheduler is not None and scheduler.running
            assert scheduler.get_job(sched.JOB_ID) is not None
            assert c.get("/health").status_code == 200  # startup did not block the API
        assert not scheduler.running  # stopped on shutdown
    finally:
        get_settings.cache_clear()


def test_app_lifespan_with_scheduler_disabled() -> None:
    application = create_app()
    with TestClient(application):
        assert application.state.scheduler is None
