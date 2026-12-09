import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models import ApplicationStatus
from app.schemas import ApplicationCreate, ApplicationRead, ApplicationUpdate
from app.services import application_service

router = APIRouter(prefix="/applications", tags=["applications"])
DbSession = Annotated[Session, Depends(get_db)]


@router.post("", response_model=ApplicationRead, status_code=status.HTTP_201_CREATED)
def create_application(data: ApplicationCreate, db: DbSession) -> ApplicationRead:
    return ApplicationRead.model_validate(application_service.create_application(db, data))


@router.get("", response_model=list[ApplicationRead])
def list_applications(
    db: DbSession,
    status: ApplicationStatus | None = None,
    job_id: uuid.UUID | None = None,
    skip: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[ApplicationRead]:
    items = application_service.list_applications(
        db, status=status, job_id=job_id, skip=skip, limit=limit
    )
    return [ApplicationRead.model_validate(a) for a in items]


@router.get("/{application_id}", response_model=ApplicationRead)
def get_application(application_id: uuid.UUID, db: DbSession) -> ApplicationRead:
    return ApplicationRead.model_validate(application_service.get_application(db, application_id))


@router.patch("/{application_id}", response_model=ApplicationRead)
def update_application(
    application_id: uuid.UUID, data: ApplicationUpdate, db: DbSession
) -> ApplicationRead:
    return ApplicationRead.model_validate(
        application_service.update_application(db, application_id, data)
    )
