"""Scoring orchestration: freshness, AI-with-fallback, persistence, batches and statistics."""

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai import AIAnalyzer, AIError, GroundedAnalysis, ai_status
from app.core.config import Settings
from app.core.exceptions import NotFoundError
from app.matching.engine import JobInput, score_job
from app.models import Job
from app.models.base import utcnow
from app.profile import Profile, ProfileError
from app.schemas.scoring import (
    BatchScoringRequest,
    BatchScoringResponse,
    Recommendation,
    ScoreResult,
    ScoringJobResponse,
    ScoringOutcome,
    ScoringRead,
    ScoringRunItem,
    ScoringStats,
)

log = logging.getLogger(__name__)

SCORING_VERSION = 2  # bump when scoring rules change: stored scores then become stale
DETERMINISTIC = "deterministic"
def _now() -> float:  # indirection so tests can move the clock
    return time.monotonic()


SessionFactory = Callable[[], Session]
ProfileProvider = Callable[[], Profile]


def job_fingerprint(job: Job) -> str:
    """Hash of everything the score depends on in the job."""
    payload = json.dumps(
        [job.title, job.company, job.location, job.description, job.employment_type, job.salary, job.source],
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def to_input(job: Job) -> JobInput:
    return JobInput(title=job.title, company=job.company, location=job.location,
                    description=job.description, employment_type=job.employment_type,
                    salary=job.salary, source=job.source)


def is_manual_score(job: Job) -> bool:
    """A score without engine metadata was entered by the user."""
    return job.score is not None and job.scored_at is None


class ScoringService:
    def __init__(
        self, session_factory: SessionFactory, settings: Settings, profile_provider: ProfileProvider,
        analyzer: AIAnalyzer | None = None,
    ) -> None:
        self._factory = session_factory
        self._settings = settings
        self._profile = profile_provider
        self._analyzer = analyzer
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

    @property
    def _db_lock(self) -> asyncio.Lock:
        """Serialises DB worker threads (SQLite). Bound lazily to the running event loop."""
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock, self._lock_loop = asyncio.Lock(), loop
        return self._lock

    # ---- freshness ------------------------------------------------------------------------
    def stale_reasons(self, job: Job, profile: Profile) -> list[str]:
        if is_manual_score(job):
            return []  # not engine-managed
        details = job.scoring_details
        if job.scored_at is None or not details:
            return ["never_scored"]
        meta: dict[str, Any] = details.get("meta", {})
        reasons: list[str] = []
        if meta.get("job_hash") != job_fingerprint(job):
            reasons.append("job_changed")
        if meta.get("profile_hash") != profile.profile_hash:
            reasons.append("profile_changed")
        if meta.get("version") != SCORING_VERSION:
            reasons.append("engine_updated")
        ai_error = meta.get("ai_error")
        if self._analyzer is not None and job.scoring_provider == DETERMINISTIC:
            if ai_error is None:
                reasons.append("ai_now_available")
            elif utcnow() - job.scored_at >= timedelta(minutes=self._settings.scoring_ai_retry_minutes):
                reasons.append("ai_retry")  # a previous AI failure: retry, but not on every call
        return reasons

    # ---- reading ---------------------------------------------------------------------------
    def read_scoring(self, job: Job, profile: Profile) -> ScoringRead:
        reasons = self.stale_reasons(job, profile)
        manual = is_manual_score(job)
        if job.scored_at is None or not job.scoring_details:
            return ScoringRead(job_id=job.id, scored=job.score is not None, score=job.score,
                               scoring_provider=job.scoring_provider, is_stale=bool(reasons),
                               stale_reasons=reasons, manual_score=manual,
                               summary=job.score_reason if manual else None)
        d = job.scoring_details
        res = d.get("result", {})
        return ScoringRead(
            job_id=job.id, scored=True, score=res.get("score"), confidence=res.get("confidence"),
            technical_score=res.get("technical_score"),
            recommendation=res.get("recommendation"), summary=res.get("summary"),
            eligibility_status=(res.get("eligibility") or {}).get("status"),
            eligibility=res.get("eligibility"), adjustments=res.get("adjustments", []),
            warnings=res.get("warnings", []),
            matching_skills=res.get("matching_skills", []), missing_skills=res.get("missing_skills", []),
            strengths=res.get("strengths", []), concerns=res.get("concerns", []),
            scoring_provider=job.scoring_provider, scored_at=job.scored_at, is_stale=bool(reasons),
            stale_reasons=reasons, manual_score=False, details=d,
        )

    def get_scoring(self, job_id: uuid.UUID) -> ScoringRead:
        profile = self._profile()
        with self._factory() as db:
            job = db.get(Job, job_id)
            if job is None:
                raise NotFoundError("Job", job_id)
            return self.read_scoring(job, profile)

    # ---- scoring ---------------------------------------------------------------------------
    async def _compute(self, job_in: JobInput, profile: Profile) -> tuple[ScoreResult, str, dict[str, Any]]:
        """Deterministic score, refined by AI when available; AI failure falls back silently."""
        base = score_job(job_in, profile)
        extra: dict[str, Any] = {}
        if self._analyzer is None:
            return base, DETERMINISTIC, extra
        try:
            analysis: GroundedAnalysis = await self._analyzer.analyze(job_in, profile, base)
        except (AIError, asyncio.TimeoutError) as exc:
            # message holds the provider name + status only: never credentials or prompts
            reason = str(exc) if isinstance(exc, AIError) else "AI request exceeded the time limit"
            log.warning("AI scoring failed, using deterministic score: %s", reason)
            extra["ai_error"] = reason[:200]
            return base, DETERMINISTIC, extra
        result = score_job(job_in, profile, ai=analysis)
        if analysis.summary:
            result.summary = f"{result.summary} AI: {analysis.summary}"
        extra.update(ai_provider=self._analyzer.name, ai_model=self._analyzer.model,
                     ai_dropped_items=analysis.dropped)
        return result, self._analyzer.name, extra

    def _persist(self, job_id: uuid.UUID, result: ScoreResult, provider: str, meta: dict[str, Any]) -> Job:
        with self._factory() as db:
            job = db.get(Job, job_id)
            if job is None:
                raise NotFoundError("Job", job_id)
            job.score = result.score
            job.score_reason = result.summary
            job.scoring_provider = provider
            job.scored_at = utcnow()
            job.scoring_details = {"result": result.model_dump(mode="json"), "meta": meta}
            db.commit()
            db.refresh(job)
            return job

    async def score_one(self, job_id: uuid.UUID, *, force: bool = False) -> ScoringJobResponse:
        profile = self._profile()
        async with self._db_lock:
            job = await asyncio.to_thread(self._load, job_id)
        if job is None:
            return ScoringJobResponse(item=ScoringRunItem(job_id=job_id, outcome=ScoringOutcome.NOT_FOUND))
        if is_manual_score(job) and not force:
            return ScoringJobResponse(
                item=ScoringRunItem(job_id=job_id, outcome=ScoringOutcome.SKIPPED_MANUAL, score=job.score),
                scoring=self.read_scoring(job, profile))
        if not force and not self.stale_reasons(job, profile):
            rec = (job.scoring_details or {}).get("result", {}).get("recommendation")
            return ScoringJobResponse(
                item=ScoringRunItem(job_id=job_id, outcome=ScoringOutcome.UNCHANGED, score=job.score,
                                    recommendation=rec, provider=job.scoring_provider),
                scoring=self.read_scoring(job, profile))

        result, provider, extra = await self._compute(to_input(job), profile)
        meta = {"job_hash": job_fingerprint(job), "profile_hash": profile.profile_hash,
                "version": SCORING_VERSION, **extra}
        async with self._db_lock:
            saved = await asyncio.to_thread(self._persist, job_id, result, provider, meta)
        return ScoringJobResponse(
            item=ScoringRunItem(job_id=job_id, outcome=ScoringOutcome.SCORED, score=result.score,
                                recommendation=result.recommendation, provider=provider,
                                ai_error=extra.get("ai_error")),
            scoring=self.read_scoring(saved, profile))

    def _load(self, job_id: uuid.UUID) -> Job | None:
        with self._factory() as db:
            return db.get(Job, job_id)

    # ---- batch -----------------------------------------------------------------------------
    def _select_candidates(self, req: BatchScoringRequest, profile: Profile, cap: int) -> tuple[list[uuid.UUID], bool]:
        with self._factory() as db:
            if req.job_ids is not None:
                return list(dict.fromkeys(req.job_ids))[:cap], len(set(req.job_ids)) > cap
            picked: list[uuid.UUID] = []
            truncated = False
            stmt = select(Job).order_by(Job.created_at.desc(), Job.id)
            for job in db.scalars(stmt):
                if is_manual_score(job) and not req.force:
                    continue
                if not req.force and not self.stale_reasons(job, profile):
                    continue
                if len(picked) >= min(req.limit, cap):
                    truncated = True
                    break
                picked.append(job.id)
            return picked, truncated

    async def score_batch(self, req: BatchScoringRequest) -> BatchScoringResponse:
        profile = self._profile()
        cap = self._settings.scoring_batch_max_jobs
        async with self._db_lock:
            ids, truncated = await asyncio.to_thread(self._select_candidates, req, profile, cap)
        deadline = _now() + self._settings.scoring_batch_time_budget_seconds
        sem = asyncio.Semaphore(self._settings.scoring_ai_concurrency)

        async def work(job_id: uuid.UUID) -> ScoringRunItem:
            async with sem:
                if _now() > deadline:  # budget spent: leave the rest for a later call
                    return ScoringRunItem(job_id=job_id, outcome=ScoringOutcome.DEFERRED)
                try:
                    return (await self.score_one(job_id, force=req.force)).item
                except Exception as exc:  # one job failing must not abort the batch
                    log.exception("Scoring job %s failed", job_id)
                    return ScoringRunItem(job_id=job_id, outcome=ScoringOutcome.FAILED,
                                          error=type(exc).__name__)

        items = list(await asyncio.gather(*(work(i) for i in ids)))
        counts: dict[str, int] = {o.value: 0 for o in ScoringOutcome}
        for it in items:
            counts[it.outcome.value] += 1
        truncated = truncated or counts[ScoringOutcome.DEFERRED.value] > 0
        return BatchScoringResponse(requested=len(ids), counts=counts, items=items, truncated=truncated)

    # ---- statistics --------------------------------------------------------------------------
    def stats(self) -> ScoringStats:
        try:
            profile: Profile | None = self._profile()
            profile_info: dict[str, Any] = {"available": True, "profile_hash": profile.profile_hash,
                                           "skills": len(profile.skills), "years": profile.total_years}
        except ProfileError as exc:
            profile, profile_info = None, {"available": False, "reason": str(exc)}
        by_rec: dict[str, int] = {}
        by_elig: dict[str, int] = {}
        by_provider: dict[str, int] = {}
        dist = {"0-24": 0, "25-49": 0, "50-74": 0, "75-100": 0}
        scores: list[int] = []
        last = None
        stale = manual = insufficient = scored = total = 0
        with self._factory() as db:
            for job in db.scalars(select(Job)):
                total += 1
                if job.score is not None:
                    scores.append(job.score)
                    dist["0-24" if job.score < 25 else "25-49" if job.score < 50 else "50-74" if job.score < 75 else "75-100"] += 1
                if is_manual_score(job):
                    manual += 1
                    continue
                if job.scored_at is None:
                    continue
                scored += 1
                last = job.scored_at if last is None or job.scored_at > last else last
                by_provider[job.scoring_provider or "unknown"] = by_provider.get(job.scoring_provider or "unknown", 0) + 1
                rec = ((job.scoring_details or {}).get("result", {})).get("recommendation", "unknown")
                by_rec[rec] = by_rec.get(rec, 0) + 1
                elig = ((job.scoring_details or {}).get("result", {}).get("eligibility") or {}).get("status")
                if elig:
                    by_elig[elig] = by_elig.get(elig, 0) + 1
                if rec == Recommendation.INSUFFICIENT_INFORMATION.value:
                    insufficient += 1
                if profile is not None and self.stale_reasons(job, profile):
                    stale += 1
            unscored = total - scored - manual
            if profile is not None:  # never-scored jobs are stale by definition
                stale += unscored
        return ScoringStats(
            total_jobs=total, scored=scored, unscored=unscored, insufficient_information=insufficient,
            manual_scores=manual, stale=stale,
            average_score=round(sum(scores) / len(scores), 1) if scores else None,
            by_recommendation=by_rec, by_provider=by_provider, by_eligibility=by_elig, score_distribution=dist,
            last_scored_at=last, ai=ai_status(self._settings), profile=profile_info,
        )
