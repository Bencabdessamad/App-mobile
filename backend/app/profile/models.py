"""Schema of `master_cv.json` (validated input) and the normalised `Profile` (derived output)."""

import re
from datetime import date
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

MonthStr = Annotated[str, StringConstraints(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")]
YearOrMonth = Annotated[str, StringConstraints(pattern=r"^\d{4}(-(0[1-9]|1[0-2]))?$")]


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="ignore")


class SkillEntry(_Lenient):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    tags: list[str] = []


class SkillCategory(_Lenient):
    category: str
    items: list[SkillEntry] = []


class Achievement(_Lenient):
    text: str
    tags: list[str] = []


class ExperienceEntry(_Lenient):
    id: str | None = None
    company: str
    client: str | None = None
    role: str
    location: str | None = None
    start_date: MonthStr
    end_date: MonthStr | None = None  # null = ongoing
    tags: list[str] = []
    achievements: list[Achievement] = []
    technologies: list[str] = []

    @field_validator("end_date")
    @classmethod
    def _order(cls, v: str | None, info: object) -> str | None:
        start = getattr(info, "data", {}).get("start_date")
        if v is not None and start is not None and v < start:
            raise ValueError("end_date is before start_date")
        return v


class EducationEntry(_Lenient):
    institution: str
    degree: str
    distinction: str | None = None
    start_date: YearOrMonth | None = None
    end_date: YearOrMonth | None = None


class LanguageEntry(_Lenient):
    name: str
    level: str | None = None


class Preferences(_Lenient):
    """Optional explicit preferences. Anything not stated is simply unknown (never guessed)."""

    work_modes: list[str] = []  # subset of: remote, hybrid, onsite
    remote_scope: str | None = None  # "international" | "country" | None
    employment_types: list[str] = []  # e.g. full_time, contract, freelance
    min_salary_usd_year: int | None = Field(default=None, ge=0)


class ProfileSection(_Lenient):
    full_name: str
    title: str
    location: str | None = None
    work_preferences: str | None = None
    email: str | None = None
    phone: str | None = None
    links: dict[str, str] = {}
    summary_variants: dict[str, str] = {}
    preferences: Preferences | None = None


class MasterCV(_Lenient):
    """Top-level structure of backend/data/master_cv.json."""

    profile: ProfileSection
    skills: list[SkillCategory] = Field(min_length=1)
    experiences: list[ExperienceEntry] = Field(min_length=1)
    education: list[EducationEntry] = []
    certifications: list[object] = []
    projects: list[object] = []
    languages: list[LanguageEntry] = []


# ---- normalised output ---------------------------------------------------------------
class WorkPreferences(BaseModel):
    work_modes: list[str]  # remote / hybrid / onsite
    remote_scope: str | None  # "international" | "country" | None
    home_locations: list[str]  # lower-case tokens, e.g. ["rabat", "morocco"]
    employment_types: list[str]
    min_salary_usd_year: int | None


class ProfileExperience(BaseModel):
    role: str
    company: str
    start: date
    end: date | None
    months: int
    skills: list[str]  # canonical skills evidenced by this experience (technologies + allow-listed tags)
    tag_skills: list[str] = []  # the subset evidenced only by a tag (traceable via Profile.skill_evidence)
    internship: bool = False  # internship / PFE: counted at reduced weight in experience years
    text: str  # role + achievements (for matching)


class ProfileEducation(BaseModel):
    degree: str
    institution: str
    level: int  # see matching.job_analysis.EDUCATION_LEVELS
    completed: bool


class Profile(BaseModel):
    full_name: str
    headline: str
    location: str | None
    preferences: WorkPreferences
    skills: list[str]  # canonical, sorted: listed skills + skills evidenced in experiences
    listed_skills: list[str]  # canonical skills explicitly listed in the CV
    roles: list[str]
    experiences: list[ProfileExperience]
    total_years: float  # union of all experience periods (overlaps counted once)
    professional_years: float = 0.0  # same, internships excluded
    skill_evidence: dict[str, list[str]] = {}  # skills proven by CV tags -> where (traceability)
    education: list[ProfileEducation]
    highest_education_level: int
    languages: list[LanguageEntry]
    profile_hash: str


_MONTH = re.compile(r"^(\d{4})-(\d{2})$")
