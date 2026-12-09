from pydantic import BaseModel

from app.profile.models import LanguageEntry, WorkPreferences


class EducationRead(BaseModel):
    degree: str
    institution: str
    level: int
    completed: bool


class ExperienceRead(BaseModel):
    role: str
    company: str
    start: str
    end: str | None
    months: int
    skills: list[str]


class ProfileRead(BaseModel):
    """Normalised profile. Contact details (e-mail, phone, links) are deliberately omitted."""

    full_name: str
    headline: str
    location: str | None
    preferences: WorkPreferences
    skills: list[str]
    listed_skills: list[str]
    experiences: list[ExperienceRead]
    total_years: float
    education: list[EducationRead]
    languages: list[LanguageEntry]
    profile_hash: str
