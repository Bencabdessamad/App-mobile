import asyncio
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.connectors import ConnectorRegistry
from app.core.exceptions import ConflictError, InvalidRequestError, NotFoundError
from app.models import Application, CollectionRun, CollectionRunStatus, Job
from app.models.base import utcnow
from app.services.discovery_service import DiscoveryService

from .conftest import FakeRemotive, make_settings, remotive_record
from .fakes import FakeConnector

Factory = Callable[[], Session]


def service(factory: Factory, registry: ConnectorRegistry) -> DiscoveryService:
    return DiscoveryService(factory, registry, make_settings())


def collect(svc: DiscoveryService, names: list[str] | None = None, **kw: Any) -> CollectionRun:
    run, resolved = svc.create_run(names)
    asyncio.run(svc.execute(run.id, resolved, **kw))
    return svc.get_run(run.id)


def count_jobs(factory: Factory) -> int:
    with factory() as db:
        return db.scalar(select(func.count()).select_from(Job)) or 0


def test_inserts_new_jobs_with_default_status_and_score(
    session_factory: Factory, registry: ConnectorRegistry, remotive: FakeRemotive
) -> None:
    remotive.payload = {"jobs": [remotive_record(1), remotive_record(2)]}
    run = collect(service(session_factory, registry))
    assert run.status == "completed" and run.error_message is None
    assert (run.jobs_found, run.jobs_created, run.jobs_updated, run.jobs_skipped) == (2, 2, 0, 0)
    assert run.started_at and run.finished_at and run.finished_at >= run.started_at
    assert run.started_at.tzinfo is not None
    with session_factory() as db:
        job = db.scalars(select(Job).where(Job.external_id == "1")).one()
    assert (job.source, job.status, job.score, job.is_favorite) == ("remotive", "new", None, False)
    assert job.source_url == "https://remotive.com/remote-jobs/software-dev/job-1"
    assert job.employment_type == "full_time" and job.published_at is not None


def test_running_twice_creates_no_duplicates(
    session_factory: Factory, registry: ConnectorRegistry, remotive: FakeRemotive
) -> None:
    remotive.payload = {"jobs": [remotive_record(1), remotive_record(2)]}
    svc = service(session_factory, registry)
    collect(svc)
    second = collect(svc)
    assert count_jobs(session_factory) == 2
    assert (second.jobs_found, second.jobs_created, second.jobs_updated, second.jobs_skipped) == (2, 0, 0, 2)


def test_duplicate_inside_one_payload_and_malformed_records(
    session_factory: Factory, registry: ConnectorRegistry, remotive: FakeRemotive
) -> None:
    remotive.payload = {"jobs": [remotive_record(1), remotive_record(1), "junk", {"id": 5}, remotive_record(2)]}
    run = collect(service(session_factory, registry))
    assert run.status == "completed"
    assert (run.jobs_found, run.jobs_created, run.jobs_skipped) == (5, 2, 3)
    assert run.details is not None and run.details["remotive"]["invalid"] == 2
    assert count_jobs(session_factory) == 2


def test_existing_job_updated_but_user_data_preserved(
    session_factory: Factory, registry: ConnectorRegistry, remotive: FakeRemotive
) -> None:
    remotive.payload = {"jobs": [remotive_record(1)]}
    svc = service(session_factory, registry)
    collect(svc)
    with session_factory() as db:
        job = db.scalars(select(Job)).one()
        job.is_favorite, job.score, job.score_reason, job.status = True, 88, "great fit", "applied"
        job.applications.append(Application(status="applied"))
        job_id = job.id
        db.commit()

    remotive.payload = {"jobs": [remotive_record(1, title="Senior Python Developer", salary="$90k")]}
    run = collect(svc)
    assert (run.jobs_updated, run.jobs_created, run.jobs_skipped) == (1, 0, 0)
    with session_factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        assert (job.title, job.salary) == ("Senior Python Developer", "$90k")  # provider-owned: refreshed
        assert (job.is_favorite, job.score, job.score_reason, job.status) == (True, 88, "great fit", "applied")
        assert len(job.applications) == 1  # application preserved
        assert db.scalar(select(func.count()).select_from(Job)) == 1


def test_missing_provider_fields_do_not_erase_stored_values(
    session_factory: Factory, registry: ConnectorRegistry, remotive: FakeRemotive
) -> None:
    remotive.payload = {"jobs": [remotive_record(1)]}
    svc = service(session_factory, registry)
    collect(svc)
    remotive.payload = {"jobs": [{"id": 1, "url": "https://remotive.com/remote-jobs/software-dev/job-1",
                                  "title": "Python Developer 1", "company_name": "Acme"}]}
    run = collect(svc)
    assert run.jobs_updated == 0 and run.jobs_skipped == 1
    with session_factory() as db:
        job = db.scalars(select(Job)).one()
    assert job.salary == "$40,000 - $50,000" and job.location == "Worldwide"


def test_url_owned_by_manual_job_is_not_duplicated(
    session_factory: Factory, registry: ConnectorRegistry, remotive: FakeRemotive
) -> None:
    url = "https://remotive.com/remote-jobs/software-dev/job-1"
    with session_factory() as db:  # a user-entered job (source "manual") with the same URL
        db.add(Job(title="Mine", company="Me", source="manual", source_url=url, is_favorite=True))
        db.commit()
    remotive.payload = {"jobs": [remotive_record(1)]}
    run = collect(service(session_factory, registry))
    assert run.jobs_created == 0 and run.jobs_skipped == 1
    with session_factory() as db:
        job = db.scalars(select(Job)).one()
    assert (job.title, job.source, job.external_id, job.is_favorite) == ("Mine", "manual", None, True)


def test_same_provider_job_without_external_id_is_adopted(
    session_factory: Factory, registry: ConnectorRegistry, remotive: FakeRemotive
) -> None:
    url = "https://remotive.com/remote-jobs/software-dev/job-1"
    with session_factory() as db:
        db.add(Job(title="Old title", company="Acme", source="remotive", source_url=url, is_favorite=True))
        db.commit()
    remotive.payload = {"jobs": [remotive_record(1)]}
    run = collect(service(session_factory, registry))
    assert (run.jobs_created, run.jobs_updated) == (0, 1)
    with session_factory() as db:
        job = db.scalars(select(Job)).one()
    assert (job.external_id, job.title, job.is_favorite) == ("1", "Python Developer 1", True)


def test_changed_url_colliding_with_another_job_is_ignored(
    session_factory: Factory, registry: ConnectorRegistry, remotive: FakeRemotive
) -> None:
    remotive.payload = {"jobs": [remotive_record(1), remotive_record(2)]}
    svc = service(session_factory, registry)
    collect(svc)
    remotive.payload = {"jobs": [remotive_record(1, url=remotive_record(2)["url"])]}
    run = collect(svc)
    assert run.status == "completed" and run.jobs_updated == 0
    with session_factory() as db:
        urls = {j.external_id: j.source_url for j in db.scalars(select(Job))}
    assert urls["1"] == remotive_record(1)["url"]


def test_partial_failure_other_provider_still_completes(
    session_factory: Factory, registry: ConnectorRegistry, remotive: FakeRemotive
) -> None:
    remotive.status_code = 500  # Remotive down
    fake = FakeConnector(records=[{"id": 1}, {"id": 2}])
    registry.register(fake)
    run = collect(service(session_factory, registry))
    assert run.status == CollectionRunStatus.PARTIAL
    assert run.source == "remotive,fake"  # registration order
    assert run.jobs_created == 2
    assert run.error_message and "remotive" in run.error_message
    assert run.details is not None
    assert run.details["remotive"]["status"] == "failed" and run.details["fake"]["status"] == "completed"
    assert count_jobs(session_factory) == 2


def test_all_providers_failing_marks_run_failed(
    session_factory: Factory, registry: ConnectorRegistry, remotive: FakeRemotive
) -> None:
    remotive.status_code = 500
    run = collect(service(session_factory, registry))
    assert run.status == CollectionRunStatus.FAILED
    assert run.jobs_found == 0 and run.error_message and "unreachable" in run.error_message


def test_unexpected_provider_exception_is_contained(
    session_factory: Factory, registry: ConnectorRegistry, remotive: FakeRemotive
) -> None:
    class Crashing(FakeConnector):
        source_name = "crashing"

        async def fetch_jobs(self, **kw: Any) -> list[Any]:
            raise RuntimeError("secret-token-123 leaked?")

    registry.register(Crashing())
    remotive.payload = {"jobs": [remotive_record(1)]}
    run = collect(service(session_factory, registry))
    assert run.status == CollectionRunStatus.PARTIAL and run.jobs_created == 1
    assert "secret-token" not in (run.error_message or "")  # only the exception type is exposed


def test_query_and_limit_are_forwarded(session_factory: Factory, registry: ConnectorRegistry) -> None:
    fake = FakeConnector(records=[{"id": 1}])
    registry.register(fake)
    collect(service(session_factory, registry), ["fake"], query="java", limit=3)
    assert fake.calls == [{"query": "java", "limit": 3}]


def test_resolve_sources_rules(session_factory: Factory, registry: ConnectorRegistry) -> None:
    svc = service(session_factory, registry)
    assert [c.source_name for c in svc.resolve_sources(None)] == ["remotive"]  # only active ones
    assert [c.source_name for c in svc.resolve_sources([" Remotive ", "remotive"])] == ["remotive"]
    with pytest.raises(InvalidRequestError, match="not available"):
        svc.resolve_sources(["linkedin"])
    with pytest.raises(InvalidRequestError, match="Unknown source"):
        svc.resolve_sources(["monster"])
    with pytest.raises(InvalidRequestError):
        svc.resolve_sources([" "])
    empty = ConnectorRegistry([])
    with pytest.raises(InvalidRequestError, match="No active source"):
        service(session_factory, empty).resolve_sources(None)


def test_overlapping_runs_are_refused_but_stale_ones_ignored(
    session_factory: Factory, registry: ConnectorRegistry
) -> None:
    svc = service(session_factory, registry)
    first, _ = svc.create_run(None)
    assert first.status == "pending"
    with pytest.raises(ConflictError):
        svc.create_run(None)
    with session_factory() as db:  # crashed run, older than the staleness horizon
        run = db.get(CollectionRun, first.id)
        assert run is not None
        run.created_at = utcnow() - timedelta(hours=2)
        db.commit()
    second, _ = svc.create_run(None)
    assert second.id != first.id


def test_finished_run_does_not_block_next_one(
    session_factory: Factory, registry: ConnectorRegistry, remotive: FakeRemotive
) -> None:
    svc = service(session_factory, registry)
    collect(svc)
    collect(svc)  # would raise ConflictError if the first run were still considered live


def test_get_run_not_found(session_factory: Factory, registry: ConnectorRegistry) -> None:
    with pytest.raises(NotFoundError):
        service(session_factory, registry).get_run(uuid.uuid4())


def test_run_scheduled_skips_when_a_run_is_live(
    session_factory: Factory, registry: ConnectorRegistry, remotive: FakeRemotive
) -> None:
    svc = service(session_factory, registry)
    svc.create_run(None)  # leaves a live pending run
    assert asyncio.run(svc.run_scheduled()) is None
    assert remotive.requests == []


def test_run_scheduled_collects(
    session_factory: Factory, registry: ConnectorRegistry, remotive: FakeRemotive
) -> None:
    remotive.payload = {"jobs": [remotive_record(1)]}
    svc = service(session_factory, registry)
    run_id = asyncio.run(svc.run_scheduled())
    assert run_id is not None and svc.get_run(run_id).status == "completed"
    assert count_jobs(session_factory) == 1
