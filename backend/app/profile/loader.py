"""Load, validate, normalise and cache the candidate profile (`master_cv.json`).

Independent from scoring: it only knows the profile file and the skill vocabulary.
"""

import hashlib
import json
import logging
import threading
from datetime import UTC, date, datetime
from pathlib import Path

from pydantic import ValidationError

import re

from app.matching.skills import TAG_EVIDENCE_SKILLS, canonical, normalize_skill_entry

from .models import (
    ExperienceEntry,
    MasterCV,
    Profile,
    ProfileEducation,
    ProfileExperience,
    WorkPreferences,
)

log = logging.getLogger(__name__)

# Education levels shared with job analysis.
LEVEL_NONE, LEVEL_ASSOCIATE, LEVEL_BACHELOR, LEVEL_MASTER, LEVEL_DOCTORATE = 0, 5, 6, 7, 8


class ProfileError(Exception):
    """Base class: the profile cannot be used."""


class ProfileNotFoundError(ProfileError):
    pass


class ProfileInvalidError(ProfileError):
    pass


def education_level(degree: str) -> int:
    d = degree.lower()
    if any(k in d for k in ("doctorat", "phd", "ph.d", "doctorate")):
        return LEVEL_DOCTORATE
    if any(k in d for k in ("master", "msc", "ingénieur", "ingenieur", "engineer's degree", "bac+5", "bac +5")):
        return LEVEL_MASTER
    if any(k in d for k in ("licence", "bachelor", "bsc", "bac+3", "bac +3", "bac+4", "bac +4")):
        return LEVEL_BACHELOR
    if any(k in d for k in ("dut", "bts", "associate", "deug", "bac+2", "bac +2", "diplôme universitaire de technologie")):
        return LEVEL_ASSOCIATE
    return LEVEL_NONE


def _month_start(value: str) -> date:
    y, m = value.split("-")
    return date(int(y), int(m), 1)


def _month_index(d: date) -> int:
    return d.year * 12 + d.month - 1


def union_months(periods: list[tuple[date, date]]) -> int:
    """Total months covered by (start, end) periods, overlaps counted once. End month inclusive."""
    spans = sorted((_month_index(s), _month_index(e)) for s, e in periods)
    total, cur_end = 0, None
    cur_start = 0
    for s, e in spans:
        if cur_end is None or s > cur_end + 1:
            if cur_end is not None:
                total += cur_end - cur_start + 1
            cur_start, cur_end = s, e
        else:
            cur_end = max(cur_end, e)
    if cur_end is not None:
        total += cur_end - cur_start + 1
    return total


def _experience_skills(exp: ExperienceEntry) -> set[str]:
    """Skills evidenced by an experience: only its explicit `technologies` list.

    Free text (achievements) is deliberately NOT mined: it often names systems that were
    migrated or coordinated, not skills practised (e.g. "migration of an Angular/PHP app").
    """
    skills: set[str] = set()
    for tech in exp.technologies:
        skills |= normalize_skill_entry(tech)
    return {s for s in skills if s}


_INTERNSHIP = re.compile(r"stagiaire|\bintern(?:ship)?\b|\bstage\b|\bpfe\b|apprenti|alternan", re.I)


def is_internship(role: str) -> bool:
    return bool(_INTERNSHIP.search(role))


def _tag_skills(exp: ExperienceEntry) -> dict[str, str]:
    """Skills evidenced by a tag (experience tags and achievement tags) -> source description.

    Only practices / architecture styles (agile, microservices, ...) are accepted: a *product* name in
    a tag can be context (e.g. "azure" on a migration achievement), so products must be listed in
    `technologies`. Every accepted skill keeps a pointer to the tag that proves it.
    """
    found: dict[str, str] = {}
    where = f"{exp.company} ({exp.start_date}..{exp.end_date or 'now'})"
    for tag in exp.tags:
        c = canonical(tag)
        if c in TAG_EVIDENCE_SKILLS:
            found.setdefault(c, f"{where}: experience tag '{tag}'")
    for ach in exp.achievements:
        for tag in ach.tags:
            c = canonical(tag)
            if c in TAG_EVIDENCE_SKILLS:
                found.setdefault(c, f"{where}: achievement tag '{tag}'")
    return found


def _parse_preferences(cv: MasterCV) -> WorkPreferences:
    p = cv.profile
    explicit = p.preferences
    text = (p.work_preferences or "").lower()
    modes: list[str] = list(explicit.work_modes) if explicit else []
    for mode, markers in (
        ("hybrid", ("hybrid", "hybride")),
        ("remote", ("remote", "télétravail", "teletravail")),
        ("onsite", ("on-site", "onsite", "sur site", "présentiel")),
    ):
        if mode not in modes and any(m in text for m in markers):
            modes.append(mode)
    scope = explicit.remote_scope if explicit and explicit.remote_scope else None
    if scope is None and "remote" in modes and any(k in text for k in ("international", "worldwide")):
        scope = "international"
    home: list[str] = []
    for token in (p.location or "").lower().replace("/", ",").split(","):
        token = token.strip()
        if token:
            home.append({"maroc": "morocco"}.get(token, token))
    if "morocco" in home and "maroc" not in home:
        home.append("maroc")
    return WorkPreferences(
        work_modes=modes,
        remote_scope=scope,
        home_locations=home,
        employment_types=list(explicit.employment_types) if explicit else [],
        min_salary_usd_year=explicit.min_salary_usd_year if explicit else None,
    )


def build_profile(data: object, *, today: date | None = None) -> Profile:
    """Validate raw JSON data and derive the normalised profile. Raises ProfileInvalidError."""
    try:
        cv = MasterCV.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()[:5]
        )
        raise ProfileInvalidError(f"master_cv.json is invalid: {problems}") from exc

    today = today or datetime.now(UTC).date()
    listed: set[str] = set()
    for category in cv.skills:
        for item in category.items:
            listed |= normalize_skill_entry(item.name)

    experiences: list[ProfileExperience] = []
    evidenced: set[str] = set()
    skill_evidence: dict[str, list[str]] = {}
    periods: list[tuple[date, date]] = []
    pro_periods: list[tuple[date, date]] = []
    for exp in cv.experiences:
        start = _month_start(exp.start_date)
        end = _month_start(exp.end_date) if exp.end_date else date(today.year, today.month, 1)
        if end < start:
            end = start
        skills = _experience_skills(exp)
        tagged = _tag_skills(exp)
        for skill, source in tagged.items():
            skill_evidence.setdefault(skill, []).append(source)
        tag_only = sorted(set(tagged) - skills)
        skills = skills | set(tagged)
        evidenced |= skills
        periods.append((start, end))
        internship = is_internship(exp.role)
        if not internship:
            pro_periods.append((start, end))
        experiences.append(
            ProfileExperience(
                role=exp.role, company=exp.company, start=start,
                end=_month_start(exp.end_date) if exp.end_date else None,
                months=_month_index(end) - _month_index(start) + 1,
                skills=sorted(skills), tag_skills=tag_only, internship=internship,
                text=" ".join([exp.role, *[a.text for a in exp.achievements]]),
            )
        )

    education: list[ProfileEducation] = []
    for ed in cv.education:
        end_year = int(ed.end_date[:4]) if ed.end_date else None
        education.append(
            ProfileEducation(
                degree=ed.degree, institution=ed.institution, level=education_level(ed.degree),
                completed=end_year is None or end_year <= today.year,
            )
        )
    levels = [e.level for e in education if e.completed]
    canonical_json = json.dumps(cv.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    roles = list(dict.fromkeys([cv.profile.title, *[e.role for e in cv.experiences]]))

    return Profile(
        full_name=cv.profile.full_name,
        headline=cv.profile.title,
        location=cv.profile.location,
        preferences=_parse_preferences(cv),
        skills=sorted(listed | evidenced),
        listed_skills=sorted(listed),
        roles=roles,
        experiences=experiences,
        total_years=round(union_months(periods) / 12, 1),
        professional_years=round(union_months(pro_periods) / 12, 1),
        skill_evidence=skill_evidence,
        education=education,
        highest_education_level=max(levels, default=LEVEL_NONE),
        languages=cv.languages,
        profile_hash=hashlib.sha256(canonical_json.encode()).hexdigest()[:16],
    )


def load_profile_file(path: Path, *, today: date | None = None) -> Profile:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ProfileNotFoundError(f"Profile file not found: {path.name}") from exc
    except OSError as exc:
        raise ProfileNotFoundError(f"Profile file cannot be read: {path.name}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProfileInvalidError(f"{path.name} is not valid JSON (line {exc.lineno})") from exc
    return build_profile(data, today=today)


_cache_lock = threading.Lock()
_cache: dict[Path, tuple[tuple[int, int, date], Profile]] = {}


def get_profile(path: Path) -> Profile:
    """Cached load: re-read only when the file changes (mtime/size) or the day changes
    (ongoing experiences grow with time)."""
    try:
        st = path.stat()
    except OSError as exc:
        raise ProfileNotFoundError(f"Profile file not found: {path.name}") from exc
    key = (st.st_mtime_ns, st.st_size, datetime.now(UTC).date())
    with _cache_lock:
        hit = _cache.get(path)
        if hit is not None and hit[0] == key:
            return hit[1]
    profile = load_profile_file(path)
    with _cache_lock:
        _cache[path] = (key, profile)
    log.info("Profile loaded (%d skills, %.1f years)", len(profile.skills), profile.total_years)
    return profile


def clear_profile_cache() -> None:
    with _cache_lock:
        _cache.clear()
