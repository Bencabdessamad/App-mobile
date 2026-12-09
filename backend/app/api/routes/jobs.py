import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models import JobStatus
from app.schemas import JobCreate, JobRead, JobUpdate
from app.services import job_service

router = APIRouter(prefix="/jobs", tags=["jobs"])
DbSession = Annotated[Session, Depends(get_db)]


@router.post("", response_model=JobRead, status_code=status.HTTP_201_CREATED)
def create_job(data: JobCreate, db: DbSession) -> JobRead:
    return JobRead.model_validate(job_service.create_job(db, data))


@router.get("", response_model=list[JobRead])
def list_jobs(
    db: DbSession,
    status: JobStatus | None = None,
    source: str | None = None,
    min_score: Annotated[int | None, Query(ge=0, le=100)] = None,
    is_favorite: bool | None = None,
    search: Annotated[str | None, Query(max_length=200)] = None,
    skip: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[JobRead]:
    jobs = job_service.list_jobs(
        db, status=status, source=source, min_score=min_score,
        is_favorite=is_favorite, search=search, skip=skip, limit=limit,
    )
    return [JobRead.model_validate(j) for j in jobs]


@router.get("/{job_id}", response_model=JobRead)
def get_job(job_id: uuid.UUID, db: DbSession) -> JobRead:
    return JobRead.model_validate(job_service.get_job(db, job_id))


@router.patch("/{job_id}", response_model=JobRead)
def update_job(job_id: uuid.UUID, data: JobUpdate, db: DbSession) -> JobRead:
    return JobRead.model_validate(job_service.update_job(db, job_id, data))


@router.delete("/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_job(job_id: uuid.UUID, db: DbSession) -> None:
    job_service.delete_job(db, job_id)
