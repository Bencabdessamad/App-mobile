from dataclasses import dataclass


@dataclass(frozen=True)
class ScoringWeights:
    """Nominal points per dimension (must sum to 100). Change here to re-balance the engine."""

    skills: float = 30
    experience: float = 20
    role: float = 20
    education: float = 10
    location: float = 10
    preferences: float = 10

    def __post_init__(self) -> None:
        total = self.skills + self.experience + self.role + self.education + self.location + self.preferences
        if abs(total - 100) > 1e-9:
            raise ValueError(f"Scoring weights must sum to 100, got {total}")

    def as_dict(self) -> dict[str, float]:
        return {"skills": self.skills, "experience": self.experience, "role": self.role,
                "education": self.education, "location": self.location, "preferences": self.preferences}


DEFAULT_WEIGHTS = ScoringWeights()

# Thresholds (score is 0-100, confidence 0-1)
STRONG_MIN_SCORE = 75
POSSIBLE_MIN_SCORE = 50
STRONG_MIN_CONFIDENCE = 0.5
STRONG_MIN_REQUIRED_COVERAGE = 0.6
INSUFFICIENT_CONFIDENCE = 0.35  # below: no score is produced
MIN_EVALUATED_WEIGHT = 40  # fewer evaluable points than this (of 100): no score is produced
TRANSFERABLE_CREDIT = 0.5  # share of a requirement credited for a same-family skill
REQUIRED_SHARE = 0.8  # skills dimension: required vs preferred
