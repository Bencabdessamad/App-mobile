import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError
from app.models import Application, ApplicationStatus, Job
from app.models.base import utcnow
from app.schemas import ApplicationCreate, ApplicationUpdate
from app.schemas.common import dump_for_db


def create_application(db: Session, data: ApplicationCreate) -> Application:
    if db.get(Job, data.job_id) is None:
        raise NotFoundError("Job", data.job_id)
    application = Application(**dump_for_db(data))
    if application.status == ApplicationStatus.APPLIED.value and application.applied_at is None:
        application.applied_at = utcnow()
    db.add(application)
    db.commit()
    db.refresh(application)
    return application


def get_application(db: Session, application_id: uuid.UUID) -> Application:
    application = db.get(Application, application_id)
    if application is None:
        raise NotFoundError("Application", application_id)
    return application


def list_applications(
    db: Session,
    *,
    status: ApplicationStatus | None = None,
    job_id: uuid.UUID | None = None,
    skip: int = 0,
    limit: int = 50,
) -> Sequence[Application]:
    stmt = select(Application)
    if status is not None:
        stmt = stmt.where(Application.status == status.value)
    if job_id is not None:
        stmt = stmt.where(Application.job_id == job_id)
    stmt = stmt.order_by(Application.created_at.desc(), Application.id).offset(skip).limit(limit)
    return db.scalars(stmt).all()


def update_application(db: Session, application_id: uuid.UUID, data: ApplicationUpdate) -> Application:
    application = get_application(db, application_id)
    changes = dump_for_db(data, exclude_unset=True)
    for key, value in changes.items():
        setattr(application, key, value)
    if (
        application.status == ApplicationStatus.APPLIED.value
        and application.applied_at is None
    ):
        application.applied_at = utcnow()
    db.commit()
    db.refresh(application)
    return application
