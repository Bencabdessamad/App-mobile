import uuid
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .common import UTCDatetime


class Recommendation(StrEnum):
    STRONG_MATCH = "strong_match"
    POSSIBLE_MATCH = "possible_match"
    WEAK_MATCH = "weak_match"
    INSUFFICIENT_INFORMATION = "insufficient_information"


class DimensionScore(BaseModel):
    name: str
    weight: float  # nominal points out of 100
    evaluated: bool  # False when the job (or profile) gives no basis for this dimension
    ratio: float | None = None  # 0..1 when evaluated
    points: float | None = None  # weight * ratio (nominal, before redistribution)
    notes: list[str] = []


class TransferableSkill(BaseModel):
    required: str
    covered_by: list[str]


class SkillAnalysis(BaseModel):
    required: list[str] = []
    preferred: list[str] = []
    matching_required: list[str] = []
    matching_preferred: list[str] = []
    missing_required: list[str] = []
    missing_preferred: list[str] = []
    transferable: list[TransferableSkill] = []


class ScoreResult(BaseModel):
    """Explainable outcome of one scoring run (stored in `Job.scoring_details`)."""

    score: int | None = Field(
        default=None, ge=0, le=100,
        description="0-100, or null when the job gives too little information to score honestly.",
    )
    confidence: float = Field(ge=0, le=1)
    recommendation: Recommendation
    summary: str
    matching_skills: list[str]
    missing_skills: list[str]
    strengths: list[str]
    concerns: list[str]
    dimensions: list[DimensionScore]
    skills: SkillAnalysis
    ai_used: bool = False


class ScoringRead(BaseModel):
    """Stored scoring of a job, plus freshness information."""

    model_config = ConfigDict(from_attributes=True)

    job_id: uuid.UUID
    scored: bool
    score: int | None = None
    confidence: float | None = None
    recommendation: Recommendation | None = None
    summary: str | None = None
    matching_skills: list[str] = []
    missing_skills: list[str] = []
    strengths: list[str] = []
    concerns: list[str] = []
    scoring_provider: str | None = None
    scored_at: UTCDatetime | None = None
    is_stale: bool
    stale_reasons: list[str] = []
    manual_score: bool = False
    details: dict[str, Any] | None = None


class ScoringOutcome(StrEnum):
    SCORED = "scored"
    UNCHANGED = "unchanged"  # fresh score already stored: nothing recomputed, no AI call
    SKIPPED_MANUAL = "skipped_manual_score"
    NOT_FOUND = "not_found"
    DEFERRED = "deferred"  # batch time budget exhausted
    FAILED = "failed"


class ScoringRunItem(BaseModel):
    job_id: uuid.UUID
    outcome: ScoringOutcome
    score: int | None = None
    recommendation: Recommendation | None = None
    provider: str | None = None
    ai_error: str | None = None
    error: str | None = None


class ScoringJobResponse(BaseModel):
    item: ScoringRunItem
    scoring: ScoringRead | None = None


class BatchScoringRequest(BaseModel):
    job_ids: list[uuid.UUID] | None = Field(default=None, max_length=100)
    limit: int = Field(default=25, ge=1, le=100, description="Max jobs when job_ids is omitted.")
    force: bool = Field(default=False, description="Re-score even if fresh or manually scored.")


class BatchScoringResponse(BaseModel):
    requested: int
    counts: dict[str, int]
    items: list[ScoringRunItem]
    truncated: bool = False  # more eligible jobs exist than were processed


class ScoringStats(BaseModel):
    total_jobs: int
    scored: int
    unscored: int
    insufficient_information: int
    manual_scores: int
    stale: int
    average_score: float | None
    by_recommendation: dict[str, int]
    by_provider: dict[str, int]
    score_distribution: dict[str, int]
    last_scored_at: UTCDatetime | None
    ai: dict[str, Any]
    profile: dict[str, Any]
