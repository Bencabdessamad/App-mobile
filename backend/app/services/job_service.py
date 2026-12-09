import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import ConflictError, NotFoundError
from app.models import Job, JobStatus
from app.schemas import JobCreate, JobUpdate
from app.schemas.common import dump_for_db


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _url_exists(db: Session, url: str, exclude_id: uuid.UUID | None = None) -> bool:
    stmt = select(Job.id).where(Job.source_url == url)
    if exclude_id is not None:
        stmt = stmt.where(Job.id != exclude_id)
    return db.scalar(stmt) is not None


def create_job(db: Session, data: JobCreate) -> Job:
    payload = dump_for_db(data)
    payload["source_url"] = str(data.source_url) if data.source_url is not None else None
    if payload["source_url"] is not None and _url_exists(db, payload["source_url"]):
        raise ConflictError("A job with this source_url already exists")
    job = Job(**payload)
    db.add(job)
    try:
        db.commit()
    except IntegrityError as exc:  # concurrent duplicate
        db.rollback()
        raise ConflictError("A job with this source_url already exists") from exc
    db.refresh(job)
    return job


def get_job(db: Session, job_id: uuid.UUID) -> Job:
    job = db.get(Job, job_id)
    if job is None:
        raise NotFoundError("Job", job_id)
    return job


def list_jobs(
    db: Session,
    *,
    status: JobStatus | None = None,
    source: str | None = None,
    min_score: int | None = None,
    is_favorite: bool | None = None,
    search: str | None = None,
    skip: int = 0,
    limit: int = 50,
) -> Sequence[Job]:
    stmt = select(Job)
    if status is not None:
        stmt = stmt.where(Job.status == status.value)
    if source is not None:
        stmt = stmt.where(Job.source == source)
    if min_score is not None:
        stmt = stmt.where(Job.score >= min_score)
    if is_favorite is not None:
        stmt = stmt.where(Job.is_favorite == is_favorite)
    if search:
        pattern = f"%{_escape_like(search.strip())}%"
        stmt = stmt.where(
            Job.title.ilike(pattern, escape="\\")
            | Job.company.ilike(pattern, escape="\\")
            | Job.location.ilike(pattern, escape="\\")
            | Job.description.ilike(pattern, escape="\\")
        )
    stmt = stmt.order_by(Job.created_at.desc(), Job.id).offset(skip).limit(limit)
    return db.scalars(stmt).all()


def update_job(db: Session, job_id: uuid.UUID, data: JobUpdate) -> Job:
    job = get_job(db, job_id)
    changes = dump_for_db(data, exclude_unset=True)
    if "source_url" in changes:
        changes["source_url"] = str(data.source_url) if data.source_url is not None else None
        if changes["source_url"] is not None and _url_exists(
            db, changes["source_url"], exclude_id=job.id
        ):
            raise ConflictError("A job with this source_url already exists")
    for key, value in changes.items():
        setattr(job, key, value)
    if "score" in changes:
        # A hand-set score is the user's: detach it from the scoring engine's metadata so it is
        # recognised as manual and never silently overwritten by automatic scoring.
        job.scoring_details = None
        job.scoring_provider = None
        job.scored_at = None
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ConflictError("A job with this source_url already exists") from exc
    db.refresh(job)
    return job


def delete_job(db: Session, job_id: uuid.UUID) -> None:
    job = get_job(db, job_id)
    db.delete(job)
    db.commit()
