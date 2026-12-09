"""Job discovery: select providers, fetch, normalise, deduplicate, persist, record stats."""

import asyncio
import logging
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.connectors import (
    ConnectorError,
    ConnectorRegistry,
    InvalidRecordError,
    JobConnector,
    NormalizedJob,
)
from app.core.config import Settings
from app.core.exceptions import ConflictError, InvalidRequestError, NotFoundError
from app.models import CollectionRun, CollectionRunStatus, Job
from app.models.base import utcnow

log = logging.getLogger(__name__)

SessionFactory = Callable[[], Session]

# Fields owned by the provider: refreshed on re-collection when the provider supplies a value.
# User-owned fields (status, is_favorite, score, score_reason) and application rows are never touched.
PROVIDER_FIELDS = (
    "title", "company", "location", "description", "employment_type",
    "salary", "source_url", "published_at",
)
_MAX_ERROR_CHARS = 2000
_create_lock = threading.Lock()


@dataclass
class SourceResult:
    status: str = "completed"
    found: int = 0
    created: int = 0
    updated: int = 0
    skipped: int = 0
    invalid: int = 0
    error: str | None = None


@dataclass
class UpsertStats:
    created: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


def upsert_job(db: Session, rec: NormalizedJob) -> str:
    """Insert or refresh one job. Returns 'created', 'updated' or 'skipped'."""
    values = rec.model_dump()
    values["employment_type"] = rec.employment_type.value if rec.employment_type else None

    job = db.scalars(
        select(Job).where(Job.source == rec.source, Job.external_id == rec.external_id)
    ).first()
    url_owner = db.scalars(select(Job).where(Job.source_url == rec.source_url)).first()

    adopted = False
    if job is None:
        if url_owner is not None:
            # Same URL already stored. Adopt it only if it is this provider's job without
            # an external id; otherwise it belongs to someone else: do not duplicate.
            if url_owner.source == rec.source and url_owner.external_id is None:
                job = url_owner
                job.external_id = rec.external_id
                adopted = True
            else:
                return "skipped"
        else:
            db.add(Job(**values))
            db.commit()
            return "created"

    changed = adopted
    for name in PROVIDER_FIELDS:
        new = values[name]
        if new is None or getattr(job, name) == new:
            continue
        if name == "source_url" and url_owner is not None and url_owner.id != job.id:
            continue  # another job owns that URL: keep ours
        setattr(job, name, new)
        changed = True
    if not changed:
        return "skipped"
    db.commit()
    return "updated"


def persist_records(
    session_factory: SessionFactory, records: Sequence[NormalizedJob]
) -> UpsertStats:
    stats = UpsertStats()
    seen: set[tuple[str, str]] = set()
    with session_factory() as db:
        for rec in records:
            key = (rec.source, rec.external_id)
            if key in seen:  # same offer twice in one payload
                stats.skipped += 1
                continue
            seen.add(key)
            try:
                outcome = upsert_job(db, rec)
            except IntegrityError:  # concurrent writer won the race
                db.rollback()
                outcome = "skipped"
            except Exception as exc:  # one bad record must not abort the batch
                db.rollback()
                log.exception("Could not persist job %s/%s", rec.source, rec.external_id)
                stats.errors.append(f"{rec.external_id}: {type(exc).__name__}")
                outcome = "skipped"
            setattr(stats, outcome, getattr(stats, outcome) + 1)
    return stats


class DiscoveryService:
    def __init__(
        self, session_factory: SessionFactory, registry: ConnectorRegistry, settings: Settings
    ) -> None:
        self._factory = session_factory
        self._registry = registry
        self._settings = settings

    # ---- provider selection ------------------------------------------------
    def resolve_sources(self, requested: Sequence[str] | None) -> list[JobConnector]:
        if requested:
            names = list(dict.fromkeys(n.strip().lower() for n in requested if n.strip()))
            if not names:
                raise InvalidRequestError("No source name given")
            connectors: list[JobConnector] = []
            for name in names:
                connector = self._registry.get(name)
                if connector is None:
                    known = ", ".join(c.source_name for c in self._registry.all())
                    raise InvalidRequestError(f"Unknown source {name!r}. Known sources: {known}")
                st = connector.status()
                if not st.available:
                    raise InvalidRequestError(
                        f"Source {name!r} is not available: {st.reason or 'not configured'}"
                    )
                connectors.append(connector)
            return connectors
        active = self._registry.active()
        if not active:
            raise InvalidRequestError("No active source is available")
        return active

    # ---- run lifecycle -------------------------------------------------------
    def create_run(self, requested: Sequence[str] | None) -> tuple[CollectionRun, list[str]]:
        """Create a `pending` run, refusing to overlap with a live one."""
        connectors = self.resolve_sources(requested)
        names = [c.source_name for c in connectors]
        horizon = utcnow() - timedelta(minutes=self._settings.collection_stale_after_minutes)
        with _create_lock, self._factory() as db:
            live = db.scalars(
                select(CollectionRun.id).where(
                    CollectionRun.status.in_(
                        [CollectionRunStatus.PENDING.value, CollectionRunStatus.RUNNING.value]
                    ),
                    CollectionRun.created_at >= horizon,
                )
            ).first()
            if live is not None:
                raise ConflictError("A collection run is already in progress")
            run = CollectionRun(source=",".join(names), status=CollectionRunStatus.PENDING.value)
            db.add(run)
            db.commit()
            db.refresh(run)
            return run, names

    def get_run(self, run_id: uuid.UUID) -> CollectionRun:
        with self._factory() as db:
            run = db.get(CollectionRun, run_id)
            if run is None:
                raise NotFoundError("Collection run", run_id)
            return run

    async def execute(
        self, run_id: uuid.UUID, names: Sequence[str], query: str | None = None,
        limit: int | None = None,
    ) -> None:
        """Run a collection to completion. Never raises: failures are recorded on the run."""
        try:
            await asyncio.to_thread(self._mark_running, run_id)
            results: dict[str, SourceResult] = {}
            for name in names:
                connector = self._registry.get(name)
                results[name] = (
                    await self._collect_source(connector, query, limit)
                    if connector is not None
                    else SourceResult(status="failed", error="provider no longer registered")
                )
            await asyncio.to_thread(self._finish, run_id, results)
        except Exception as exc:  # last-resort safety net
            log.exception("Collection run %s crashed", run_id)
            await asyncio.to_thread(self._fail, run_id, f"Unexpected error: {type(exc).__name__}")

    async def _collect_source(
        self, connector: JobConnector, query: str | None, limit: int | None
    ) -> SourceResult:
        result = SourceResult()
        try:
            raw_records = await connector.fetch_jobs(query=query, limit=limit)
        except ConnectorError as exc:
            log.warning("Provider %s failed: %s", connector.source_name, exc)
            return SourceResult(status="failed", error=str(exc))
        except Exception as exc:
            log.exception("Provider %s crashed", connector.source_name)
            return SourceResult(status="failed", error=f"unexpected error: {type(exc).__name__}")

        result.found = len(raw_records)
        records: list[NormalizedJob] = []
        for raw in raw_records:
            try:
                records.append(connector.normalize_job(raw))
            except InvalidRecordError as exc:
                result.invalid += 1
                log.info("%s: skipped malformed record: %s", connector.source_name, exc)
            except Exception:
                result.invalid += 1
                log.exception("%s: normalisation crashed", connector.source_name)

        try:
            stats = await asyncio.to_thread(persist_records, self._factory, records)
        except Exception as exc:
            log.exception("Persisting %s jobs failed", connector.source_name)
            return SourceResult(
                status="failed", found=result.found, invalid=result.invalid,
                error=f"database error: {type(exc).__name__}",
            )
        result.created, result.updated = stats.created, stats.updated
        result.skipped = stats.skipped + result.invalid
        if stats.errors:
            result.error = f"{len(stats.errors)} record(s) could not be saved"
        return result

    # ---- run bookkeeping (sync, executed in worker threads) --------------------
    def _mark_running(self, run_id: uuid.UUID) -> None:
        with self._factory() as db:
            run = db.get(CollectionRun, run_id)
            if run is not None:
                run.status = CollectionRunStatus.RUNNING.value
                run.started_at = utcnow()
                db.commit()

    def _finish(self, run_id: uuid.UUID, results: dict[str, SourceResult]) -> None:
        failed = [n for n, r in results.items() if r.status == "failed"]
        if results and len(failed) == len(results):
            status = CollectionRunStatus.FAILED
        elif failed:
            status = CollectionRunStatus.PARTIAL
        else:
            status = CollectionRunStatus.COMPLETED
        errors = [f"{n}: {r.error}" for n, r in results.items() if r.error]
        with self._factory() as db:
            run = db.get(CollectionRun, run_id)
            if run is None:
                return
            run.status = status.value
            run.finished_at = utcnow()
            run.jobs_found = sum(r.found for r in results.values())
            run.jobs_created = sum(r.created for r in results.values())
            run.jobs_updated = sum(r.updated for r in results.values())
            run.jobs_skipped = sum(r.skipped for r in results.values())
            run.error_message = "; ".join(errors)[:_MAX_ERROR_CHARS] or None
            run.details = {n: asdict(r) for n, r in results.items()}
            db.commit()

    def _fail(self, run_id: uuid.UUID, message: str) -> None:
        with self._factory() as db:
            run = db.get(CollectionRun, run_id)
            if run is not None:
                run.status = CollectionRunStatus.FAILED.value
                run.finished_at = utcnow()
                run.error_message = message
                db.commit()

    # ---- entry point shared by the scheduler -----------------------------------
    async def run_scheduled(self) -> uuid.UUID | None:
        try:
            run, names = await asyncio.to_thread(self.create_run, None)
        except ConflictError:
            log.info("Scheduled collection skipped: a run is already in progress")
            return None
        except InvalidRequestError as exc:
            log.warning("Scheduled collection skipped: %s", exc)
            return None
        await self.execute(run.id, names)
        return run.id
