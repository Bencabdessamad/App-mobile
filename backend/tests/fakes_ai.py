from typing import Any

from app.ai import AIError, GroundedAnalysis
from app.matching.engine import JobInput
from app.profile.models import Profile
from app.schemas.scoring import ScoreResult


class FakeAnalyzer:
    """Stands in for AIAnalyzer: no HTTP, fully scriptable, counts calls."""

    name = "fake-ai"
    model = "fake-model"

    def __init__(self, analysis: GroundedAnalysis | None = None, error: Exception | None = None) -> None:
        self.analysis = analysis or GroundedAnalysis(
            role_fit_score=80, confidence=0.9, strengths=["Strong backend fit"], concerns=["Check team size"],
            summary="Good fit.")
        self.error = error
        self.calls = 0
        self.seen: list[JobInput] = []

    async def analyze(self, job: JobInput, profile: Profile, deterministic: ScoreResult) -> GroundedAnalysis:
        self.calls += 1
        self.seen.append(job)
        if self.error is not None:
            raise self.error
        return self.analysis


def failing_analyzer() -> FakeAnalyzer:
    return FakeAnalyzer(error=AIError("fake provider unavailable"))


JAVA_JOB: dict[str, Any] = {
    "title": "Senior Backend Engineer",
    "company": "Acme",
    "source_url": "https://example.com/jobs/java",
    "location": "Worldwide",
    "description": (
        "Requirements:\n- 2+ years of experience with Java and Spring Boot\n"
        "- PostgreSQL and REST API skills\n- Bachelor's degree\nNice to have:\n- Kafka\n- Docker is a plus\n"
    ),
}
