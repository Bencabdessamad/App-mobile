import asyncio
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError
from app.models import Application, Job
from app.models.base import utcnow
from app.schemas.scoring import BatchScoringRequest, Recommendation, ScoringOutcome
from app.services.scoring_service import SCORING_VERSION, ScoringService, job_fingerprint

from .conftest import make_settings
from .fakes_ai import JAVA_JOB, FakeAnalyzer, failing_analyzer

Factory = Callable[[], Session]


def make_job(factory: Factory, **kw: Any) -> uuid.UUID:
    fields = {k: v for k, v in JAVA_JOB.items()}
    fields["source_url"] = f"https://example.com/{uuid.uuid4()}"
    fields.update(kw)
    with factory() as db:
        job = Job(**fields)
        db.add(job)
        db.commit()
        return job.id


def svc(factory: Factory, profile, analyzer: Any = None, **settings: Any) -> ScoringService:  # type: ignore[no-untyped-def]
    return ScoringService(factory, make_settings(**settings), lambda: profile, analyzer)


def load(factory: Factory, job_id: uuid.UUID) -> Job:
    with factory() as db:
        job = db.get(Job, job_id)
        assert job is not None
        return job


# ---- single job, deterministic -----------------------------------------------------------------------------------
def test_score_one_persists_everything(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    jid = make_job(session_factory)
    res = asyncio.run(svc(session_factory, profile).score_one(jid))
    assert res.item.outcome is ScoringOutcome.SCORED and res.item.provider == "deterministic"
    job = load(session_factory, jid)
    assert job.score == res.item.score and job.score is not None and job.score >= 70
    assert job.score_reason and job.scoring_provider == "deterministic"
    assert job.scored_at is not None and job.scored_at.tzinfo is not None
    d = job.scoring_details
    assert d is not None and d["result"]["recommendation"] == res.item.recommendation.value  # type: ignore[union-attr]
    assert d["meta"]["job_hash"] == job_fingerprint(job) and d["meta"]["version"] == SCORING_VERSION
    assert d["meta"]["profile_hash"] == profile.profile_hash
    assert {x["name"] for x in d["result"]["dimensions"]} >= {"skills", "experience"}
    assert res.scoring is not None and res.scoring.is_stale is False


def test_unknown_job(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    res = asyncio.run(svc(session_factory, profile).score_one(uuid.uuid4()))
    assert res.item.outcome is ScoringOutcome.NOT_FOUND
    with pytest.raises(NotFoundError):
        svc(session_factory, profile).get_scoring(uuid.uuid4())


def test_insufficient_information_stores_no_score(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    jid = make_job(session_factory, title="Developer", description="Great team!", location=None)
    res = asyncio.run(svc(session_factory, profile).score_one(jid))
    assert res.item.recommendation is Recommendation.INSUFFICIENT_INFORMATION and res.item.score is None
    job = load(session_factory, jid)
    assert job.score is None and job.scored_at is not None  # scored (and fresh), just without a number
    again = asyncio.run(svc(session_factory, profile).score_one(jid))
    assert again.item.outcome is ScoringOutcome.UNCHANGED


# ---- freshness / re-scoring -------------------------------------------------------------------------------------------
def test_fresh_score_is_not_recomputed(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    ai = FakeAnalyzer()
    s = svc(session_factory, profile, ai)
    jid = make_job(session_factory)
    asyncio.run(s.score_one(jid))
    assert ai.calls == 1
    second = asyncio.run(s.score_one(jid))
    assert second.item.outcome is ScoringOutcome.UNCHANGED and ai.calls == 1  # no repeated AI call
    forced = asyncio.run(s.score_one(jid, force=True))
    assert forced.item.outcome is ScoringOutcome.SCORED and ai.calls == 2


def test_rescoring_when_description_changes(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    s = svc(session_factory, profile)
    jid = make_job(session_factory)
    asyncio.run(s.score_one(jid))
    before = load(session_factory, jid).score
    with session_factory() as db:
        job = db.get(Job, jid)
        assert job is not None
        job.description = "Requirements:\n- Rust\n- C++\n- Linux kernel\n- 8+ years of experience"
        db.commit()
    assert s.get_scoring(jid).stale_reasons == ["job_changed"]
    res = asyncio.run(s.score_one(jid))
    assert res.item.outcome is ScoringOutcome.SCORED
    after = load(session_factory, jid).score
    assert before is not None and after is not None and after < before - 20
    assert s.get_scoring(jid).is_stale is False


def test_rescoring_when_profile_changes(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    jid = make_job(session_factory)
    asyncio.run(svc(session_factory, profile).score_one(jid))
    changed = profile.model_copy(update={"profile_hash": "different-hash"})
    s2 = svc(session_factory, changed)
    assert s2.get_scoring(jid).stale_reasons == ["profile_changed"]
    assert asyncio.run(s2.score_one(jid)).item.outcome is ScoringOutcome.SCORED
    assert s2.get_scoring(jid).is_stale is False


def test_engine_version_bump_makes_scores_stale(session_factory: Factory, profile, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    jid = make_job(session_factory)
    asyncio.run(svc(session_factory, profile).score_one(jid))
    monkeypatch.setattr("app.services.scoring_service.SCORING_VERSION", SCORING_VERSION + 1)
    assert svc(session_factory, profile).get_scoring(jid).stale_reasons == ["engine_updated"]


def test_never_scored_job_is_stale(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    jid = make_job(session_factory)
    r = svc(session_factory, profile).get_scoring(jid)
    assert r.scored is False and r.is_stale and r.stale_reasons == ["never_scored"]


# ---- AI: hybrid, fallback ----------------------------------------------------------------------------------------------------
def test_ai_used_when_available(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    ai = FakeAnalyzer()
    jid = make_job(session_factory)
    res = asyncio.run(svc(session_factory, profile, ai).score_one(jid))
    assert res.item.provider == "fake-ai" and res.item.ai_error is None
    job = load(session_factory, jid)
    assert job.scoring_provider == "fake-ai"
    assert job.scoring_details["result"]["ai_used"] is True  # type: ignore[index]
    assert job.scoring_details["meta"]["ai_model"] == "fake-model"  # type: ignore[index]
    assert "Strong backend fit" in job.scoring_details["result"]["strengths"]  # type: ignore[index]
    assert ai.seen[0].title == "Senior Backend Engineer"


def test_ai_failure_falls_back_to_deterministic(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    ai = failing_analyzer()
    jid = make_job(session_factory)
    res = asyncio.run(svc(session_factory, profile, ai).score_one(jid))
    assert res.item.outcome is ScoringOutcome.SCORED and res.item.provider == "deterministic"
    assert res.item.ai_error == "fake provider unavailable" and res.item.score is not None
    job = load(session_factory, jid)
    assert job.scoring_details["meta"]["ai_error"] and job.scoring_details["result"]["ai_used"] is False  # type: ignore[index]
    # a failed AI attempt is not retried on every call...
    assert asyncio.run(svc(session_factory, profile, ai).score_one(jid)).item.outcome is ScoringOutcome.UNCHANGED
    assert ai.calls == 1


def test_ai_timeout_falls_back(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    ai = FakeAnalyzer(error=asyncio.TimeoutError())
    jid = make_job(session_factory)
    res = asyncio.run(svc(session_factory, profile, ai).score_one(jid))
    assert res.item.provider == "deterministic" and "time limit" in (res.item.ai_error or "")


def test_ai_retried_after_cooldown_and_upgrade_when_configured_later(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    failing = failing_analyzer()
    jid = make_job(session_factory)
    asyncio.run(svc(session_factory, profile, failing).score_one(jid))
    with session_factory() as db:  # pretend the failure was an hour ago
        job = db.get(Job, jid)
        assert job is not None
        job.scored_at = utcnow() - timedelta(minutes=61)
        db.commit()
    assert svc(session_factory, profile, failing).get_scoring(jid).stale_reasons == ["ai_retry"]

    # deterministic score computed while AI was off becomes stale once AI is configured
    jid2 = make_job(session_factory)
    asyncio.run(svc(session_factory, profile).score_one(jid2))
    assert svc(session_factory, profile, FakeAnalyzer()).get_scoring(jid2).stale_reasons == ["ai_now_available"]
    # ...but an AI score is never "downgraded" when AI is later switched off
    jid3 = make_job(session_factory)
    asyncio.run(svc(session_factory, profile, FakeAnalyzer()).score_one(jid3))
    assert svc(session_factory, profile).get_scoring(jid3).is_stale is False


# ---- user data is preserved ------------------------------------------------------------------------------------------------------
def test_scoring_preserves_favorite_status_and_applications(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    jid = make_job(session_factory, is_favorite=True, status="applied")
    with session_factory() as db:
        db.add(Application(job_id=jid, status="applied"))
        db.commit()
    asyncio.run(svc(session_factory, profile).score_one(jid, force=True))
    job = load(session_factory, jid)
    assert (job.is_favorite, job.status) == (True, "applied")
    with session_factory() as db:
        assert db.scalar(select(func.count()).select_from(Application)) == 1


def test_manual_score_is_never_overwritten_without_force(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    jid = make_job(session_factory, score=42, score_reason="my gut feeling")
    s = svc(session_factory, profile)
    res = asyncio.run(s.score_one(jid))
    assert res.item.outcome is ScoringOutcome.SKIPPED_MANUAL and res.scoring is not None and res.scoring.manual_score
    job = load(session_factory, jid)
    assert (job.score, job.score_reason, job.scored_at) == (42, "my gut feeling", None)
    assert asyncio.run(s.score_one(jid, force=True)).item.outcome is ScoringOutcome.SCORED
    assert load(session_factory, jid).score != 42


# ---- batch -------------------------------------------------------------------------------------------------------------------------
def test_batch_scores_only_stale_jobs_and_is_idempotent(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    ids = [make_job(session_factory) for _ in range(4)]
    manual = make_job(session_factory, score=10)
    s = svc(session_factory, profile)
    first = asyncio.run(s.score_batch(BatchScoringRequest()))
    assert first.requested == 4 and first.counts["scored"] == 4 and first.truncated is False
    assert {i.job_id for i in first.items} == set(ids) and manual not in {i.job_id for i in first.items}
    second = asyncio.run(s.score_batch(BatchScoringRequest()))
    assert second.requested == 0 and second.items == []
    assert load(session_factory, manual).score == 10


def test_batch_with_explicit_ids(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    a, b = make_job(session_factory), make_job(session_factory)
    s = svc(session_factory, profile)
    asyncio.run(s.score_one(a))
    ghost = uuid.uuid4()
    res = asyncio.run(s.score_batch(BatchScoringRequest(job_ids=[a, b, ghost, b])))
    outcomes = {i.job_id: i.outcome for i in res.items}
    assert outcomes == {a: ScoringOutcome.UNCHANGED, b: ScoringOutcome.SCORED, ghost: ScoringOutcome.NOT_FOUND}
    forced = asyncio.run(s.score_batch(BatchScoringRequest(job_ids=[a], force=True)))
    assert forced.counts["scored"] == 1


def test_batch_is_bounded(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    for _ in range(6):
        make_job(session_factory)
    s = svc(session_factory, profile, scoring_batch_max_jobs=3)
    res = asyncio.run(s.score_batch(BatchScoringRequest(limit=100)))
    assert res.requested == 3 and res.truncated is True and res.counts["scored"] == 3
    res2 = asyncio.run(s.score_batch(BatchScoringRequest(limit=2)))
    assert res2.requested == 2 and res2.truncated is True
    res3 = asyncio.run(s.score_batch(BatchScoringRequest()))
    assert res3.requested == 1 and res3.truncated is False


def test_batch_defers_work_when_time_budget_is_exhausted(session_factory: Factory, profile, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    for _ in range(3):
        make_job(session_factory)
    s = svc(session_factory, profile, scoring_batch_time_budget_seconds=1)

    ticks = iter([0.0])  # first reading computes the deadline; every later one is far past it
    monkeypatch.setattr("app.services.scoring_service._now", lambda: next(ticks, 10_000.0))

    async def run() -> Any:
        return await s.score_batch(BatchScoringRequest())

    res = asyncio.run(run())
    assert res.counts["deferred"] == 3 and res.truncated is True and res.counts["scored"] == 0


def test_batch_survives_ai_failures_and_limits_concurrency(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    for _ in range(5):
        make_job(session_factory)
    active = peak = 0

    class SlowAI(FakeAnalyzer):
        async def analyze(self, job, profile, deterministic):  # type: ignore[no-untyped-def]
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return await super().analyze(job, profile, deterministic)

    res = asyncio.run(svc(session_factory, profile, SlowAI(), scoring_ai_concurrency=2).score_batch(BatchScoringRequest()))
    assert res.counts["scored"] == 5 and peak <= 2

    for _ in range(2):
        make_job(session_factory)
    res = asyncio.run(svc(session_factory, profile, failing_analyzer()).score_batch(BatchScoringRequest()))
    assert res.counts["scored"] == 2 and all(i.provider == "deterministic" and i.ai_error for i in res.items)


# ---- stats --------------------------------------------------------------------------------------------------------------------------
def test_stats(session_factory: Factory, profile) -> None:  # type: ignore[no-untyped-def]
    good = make_job(session_factory)
    make_job(session_factory, title="Developer", description="Great team!", location=None)
    make_job(session_factory, score=33)  # manual
    make_job(session_factory)  # never scored
    s = svc(session_factory, profile)
    asyncio.run(s.score_one(good))
    asyncio.run(s.score_batch(BatchScoringRequest(job_ids=[i for i in [load_ids(session_factory)[1]]])))
    st = s.stats()
    assert (st.total_jobs, st.scored, st.manual_scores, st.unscored) == (4, 2, 1, 1)
    assert st.insufficient_information == 1 and st.stale == 1
    assert st.by_provider == {"deterministic": 2} and st.last_scored_at is not None
    assert st.by_recommendation["insufficient_information"] == 1
    assert sum(st.score_distribution.values()) == 2 and st.average_score is not None
    assert st.ai["configured"] is False and st.profile["available"] is True


def load_ids(factory: Factory) -> list[uuid.UUID]:
    with factory() as db:
        return [j.id for j in db.scalars(select(Job).order_by(Job.created_at, Job.id))]
