import uuid
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Query, status
from sqlalchemy import select

from app.api.deps import DbSession, get_connector_registry, get_discovery_service
from app.connectors import ConnectorRegistry
from app.core.exceptions import NotFoundError
from app.models import CollectionRun, CollectionRunStatus
from app.schemas.discovery import CollectionRunCreate, CollectionRunRead, SourceRead
from app.services.discovery_service import DiscoveryService

router = APIRouter(tags=["discovery"])


@router.get("/sources", response_model=list[SourceRead])
def list_sources(
    registry: Annotated[ConnectorRegistry, Depends(get_connector_registry)],
) -> list[SourceRead]:
    out: list[SourceRead] = []
    for connector in registry.all():
        st = connector.status()
        out.append(
            SourceRead(
                name=connector.source_name,
                display_name=connector.display_name,
                available=st.available,
                configured=st.configured,
                reason=st.reason,
                capabilities=sorted(connector.capabilities),
            )
        )
    return out


@router.post(
    "/collection/runs", response_model=CollectionRunRead, status_code=status.HTTP_202_ACCEPTED
)
def start_collection(
    data: CollectionRunCreate,
    background: BackgroundTasks,
    service: Annotated[DiscoveryService, Depends(get_discovery_service)],
) -> CollectionRunRead:
    """Queue a collection and return immediately; poll `GET /collection/runs/{id}`."""
    run, names = service.create_run(data.sources)
    background.add_task(service.execute, run.id, names, data.query, data.limit)
    return CollectionRunRead.model_validate(run)


@router.get("/collection/runs", response_model=list[CollectionRunRead])
def list_runs(
    db: DbSession,
    status: CollectionRunStatus | None = None,
    skip: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> list[CollectionRunRead]:
    stmt = select(CollectionRun)
    if status is not None:
        stmt = stmt.where(CollectionRun.status == status.value)
    stmt = stmt.order_by(CollectionRun.created_at.desc(), CollectionRun.id).offset(skip).limit(limit)
    return [CollectionRunRead.model_validate(r) for r in db.scalars(stmt).all()]


@router.get("/collection/runs/{run_id}", response_model=CollectionRunRead)
def get_run(run_id: uuid.UUID, db: DbSession) -> CollectionRunRead:
    run = db.get(CollectionRun, run_id)
    if run is None:
        raise NotFoundError("Collection run", run_id)
    return CollectionRunRead.model_validate(run)
