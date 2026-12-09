import uuid
from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.deps import get_scoring_service
from app.core.exceptions import NotFoundError
from app.schemas.scoring import (
    BatchScoringRequest,
    BatchScoringResponse,
    ScoringJobResponse,
    ScoringOutcome,
    ScoringRead,
    ScoringStats,
)
from app.services.scoring_service import ScoringService

router = APIRouter(prefix="/scoring", tags=["scoring"])
Service = Annotated[ScoringService, Depends(get_scoring_service)]


@router.post("/jobs/{job_id}", response_model=ScoringJobResponse)
async def score_job(job_id: uuid.UUID, service: Service, force: bool = False) -> ScoringJobResponse:
    """Score one job. A fresh stored score is returned as-is (no recomputation, no AI call)
    unless `force=true`. Manually entered scores are never overwritten without `force=true`."""
    response = await service.score_one(job_id, force=force)
    if response.item.outcome is ScoringOutcome.NOT_FOUND:
        raise NotFoundError("Job", job_id)
    return response


@router.post("/batch", response_model=BatchScoringResponse)
async def score_batch(data: BatchScoringRequest, service: Service) -> BatchScoringResponse:
    """Bounded batch: at most SCORING_BATCH_MAX_JOBS jobs, limited concurrency and time budget."""
    return await service.score_batch(data)


@router.get("/jobs/{job_id}", response_model=ScoringRead)
def get_job_scoring(job_id: uuid.UUID, service: Service) -> ScoringRead:
    return service.get_scoring(job_id)


@router.get("/stats", response_model=ScoringStats)
def scoring_stats(service: Service) -> ScoringStats:
    return service.stats()
