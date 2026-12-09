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
TRANSFERABLE_CREDIT = 0.25  # share of a requirement credited for a same-family skill (never for a core skill)
REQUIRED_SHARE = 0.8  # skills dimension: required vs preferred

# Eligibility / core-skill adjustments applied on top of the technical score.
INELIGIBLE_SCORE_CAP = 35  # explicit, profile-incompatible restriction
CORE_MISSING_PENALTY = 12  # points per missing core skill (max CORE_MISSING_MAX_PENALTY)
CORE_MISSING_MAX_PENALTY = 36
CORE_FAIL_SCORE_CAP = 45  # a title skill, or two+ core skills, missing: weak_match territory
INTERNSHIP_EXPERIENCE_WEIGHT = 0.5  # share of an internship-only month counted as experience
STRONG_MIN_LOCATION = 0.6  # location ratio below which a job is never a strong match (e.g. on-site in another city)
