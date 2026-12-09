from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.deps import get_current_profile
from app.profile import Profile
from app.schemas.profile import EducationRead, ExperienceRead, ProfileRead

router = APIRouter(tags=["profile"])


@router.get("/profile", response_model=ProfileRead)
def read_profile(profile: Annotated[Profile, Depends(get_current_profile)]) -> ProfileRead:
    return ProfileRead(
        full_name=profile.full_name, headline=profile.headline, location=profile.location,
        preferences=profile.preferences, skills=profile.skills, listed_skills=profile.listed_skills,
        experiences=[ExperienceRead(role=e.role, company=e.company, start=e.start.isoformat()[:7],
                                    end=e.end.isoformat()[:7] if e.end else None, months=e.months,
                                    skills=e.skills) for e in profile.experiences],
        total_years=profile.total_years,
        education=[EducationRead(degree=e.degree, institution=e.institution, level=e.level,
                                 completed=e.completed) for e in profile.education],
        languages=profile.languages, profile_hash=profile.profile_hash,
    )
