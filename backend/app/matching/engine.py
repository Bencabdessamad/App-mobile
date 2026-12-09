"""Explainable deterministic scoring, optionally refined by a validated AI analysis.

Every dimension returns a 0..1 ratio or "not evaluated". The final score is the weighted
average over evaluated dimensions only (weights of unevaluated ones are redistributed), so
missing information never turns into free points - it lowers confidence instead.
"""

import re
from datetime import date
from dataclasses import dataclass
from typing import Protocol

from app.profile.models import Profile
from app.schemas.scoring import (
    DimensionScore,
    Recommendation,
    ScoreResult,
    SkillAnalysis,
    TransferableSkill,
)

from . import weights as W
from .job_analysis import GENERIC_FAMILY, ROLE_FAMILIES, JobRequirements, analyze_job
from .skills import canonical, expand_implied, families_of


@dataclass(frozen=True)
class JobInput:
    title: str
    company: str = ""
    location: str | None = None
    description: str | None = None
    employment_type: str | None = None
    salary: str | None = None
    source: str = ""


class AIRefinement(Protocol):
    """What the engine needs from a validated, grounded AI analysis."""

    required_skills: list[str]
    preferred_skills: list[str]
    role_fit_score: int | None
    strengths: list[str]
    concerns: list[str]
    confidence: float | None


GENERIC_ROLE_CAP = 0.4  # a bare 'engineer/developer' title says little about fit


def _r(x: float) -> float:
    return round(max(0.0, min(1.0, x)), 3)


# ---- dimensions ------------------------------------------------------------------------------
def _skills_dimension(
    req: JobRequirements, profile_skills: set[str], weight: float
) -> tuple[DimensionScore, SkillAnalysis]:
    sa = SkillAnalysis(required=req.required_skills, preferred=req.preferred_skills)

    def classify(skills: list[str]) -> tuple[list[str], list[str], list[TransferableSkill]]:
        match: list[str] = []
        missing: list[str] = []
        transfer: list[TransferableSkill] = []
        for skill in skills:
            if skill in profile_skills:
                match.append(skill)
                continue
            siblings = sorted({s for fam in families_of(skill) for s in _family_members(fam)
                               if s in profile_skills and s != skill})
            if siblings:
                transfer.append(TransferableSkill(required=skill, covered_by=siblings))
            else:
                missing.append(skill)
        return match, missing, transfer

    m_req, x_req, t_req = classify(req.required_skills)
    m_pref, x_pref, t_pref = classify(req.preferred_skills)
    sa.matching_required, sa.matching_preferred = m_req, m_pref
    sa.missing_required, sa.missing_preferred = x_req, x_pref
    sa.transferable = t_req + t_pref

    def ratio(n: int, match: list[str], transfer: list[TransferableSkill]) -> float:
        return (len(match) + W.TRANSFERABLE_CREDIT * len(transfer)) / n

    notes: list[str] = []
    if req.required_skills and req.preferred_skills:
        r = (W.REQUIRED_SHARE * ratio(len(req.required_skills), m_req, t_req)
             + (1 - W.REQUIRED_SHARE) * ratio(len(req.preferred_skills), m_pref, t_pref))
    elif req.required_skills:
        r = ratio(len(req.required_skills), m_req, t_req)
    elif req.preferred_skills:
        r = ratio(len(req.preferred_skills), m_pref, t_pref)
        notes.append("only preferred skills were found in the posting")
    else:
        return DimensionScore(name="skills", weight=weight, evaluated=False,
                              notes=["no recognisable skills in the posting"]), sa
    notes.append(f"required: {len(m_req)} matched, {len([t for t in t_req])} transferable, {len(x_req)} missing")
    if req.preferred_skills:
        notes.append(f"preferred: {len(m_pref)} matched, {len(t_pref)} transferable, {len(x_pref)} missing")
    return DimensionScore(name="skills", weight=weight, evaluated=True, ratio=_r(r),
                          points=round(weight * _r(r), 1), notes=notes), sa


def _family_members(family: str) -> frozenset[str]:
    from .skills import FAMILIES
    return FAMILIES[family]


def _relevant_years(profile: Profile, matched: set[str]) -> float:
    from app.profile.loader import union_months

    periods = [(e.start, e.end or _today_floor()) for e in profile.experiences if matched & set(e.skills)]
    return round(union_months(periods) / 12, 1)


def _today_floor() -> date:
    from datetime import UTC, date, datetime

    now = datetime.now(UTC)
    return date(now.year, now.month, 1)


def _experience_dimension(
    req: JobRequirements, profile: Profile, matched: set[str], weight: float
) -> DimensionScore:
    if req.years_required is None:
        if req.seniority == "junior":
            return DimensionScore(name="experience", weight=weight, evaluated=True, ratio=1.0,
                                  points=weight, notes=["junior / entry-level role: profile qualifies"])
        return DimensionScore(name="experience", weight=weight, evaluated=False,
                              notes=["the posting states no experience requirement"])
    if req.required_skills:
        eff = _relevant_years(profile, matched)
        basis = "years of experience using the matched skills"
    else:
        eff = profile.total_years
        basis = "total years of experience"
    r = _r(eff / req.years_required)
    return DimensionScore(
        name="experience", weight=weight, evaluated=True, ratio=r, points=round(weight * r, 1),
        notes=[f"{eff:g} {basis} vs {req.years_required} required", *req.notes])


def _profile_has_family(name: str, profile: Profile, pskills: set[str]) -> tuple[bool, bool]:
    """(full match, partial match)."""
    if name == GENERIC_FAMILY:
        has = any(ROLE_FAMILIES[GENERIC_FAMILY][0].search(r) for r in profile.roles)
        return has, has
    _, signals, need = ROLE_FAMILIES[name]
    hits = len(signals & pskills)
    return hits >= need, hits >= 1


def _role_dimension(req: JobRequirements, profile: Profile, pskills: set[str],
                    weight: float, ai_role: int | None) -> DimensionScore:
    notes: list[str] = []
    det: float | None = None
    if req.role_families:
        credit = 0.0
        for fam in req.role_families:
            full, part = _profile_has_family(fam, profile, pskills)
            credit += 1.0 if full else 0.5 if part else 0.0
            notes.append(f"{fam}: {'match' if full else 'partial' if part else 'no evidence in profile'}")
        det = credit / len(req.role_families)
        if req.role_families == [GENERIC_FAMILY]:
            det = min(det, GENERIC_ROLE_CAP)
            notes.append("only a generic 'engineer/developer' title: limited evidence")
    if det is None and ai_role is None:
        return DimensionScore(name="role", weight=weight, evaluated=False,
                              notes=["job role could not be classified"])
    if det is not None and ai_role is not None:
        r = 0.5 * det + 0.5 * ai_role / 100
        notes.append(f"blended with AI role-fit {ai_role}/100")
    elif det is not None:
        r = det
    else:
        assert ai_role is not None
        r = 0.8 * ai_role / 100  # AI alone: damped, nothing deterministic corroborates it
        notes.append(f"AI role-fit {ai_role}/100 only (damped)")
    return DimensionScore(name="role", weight=weight, evaluated=True, ratio=_r(r),
                          points=round(weight * _r(r), 1), notes=notes)


def _education_dimension(req: JobRequirements, profile: Profile, weight: float) -> DimensionScore:
    if req.education_level is None:
        return DimensionScore(name="education", weight=weight, evaluated=False,
                              notes=["the posting states no education requirement"])
    have, need = profile.highest_education_level, req.education_level
    r = 1.0 if have >= need else 0.5 if have == need - 1 else 0.0
    return DimensionScore(name="education", weight=weight, evaluated=True, ratio=r,
                          points=round(weight * r, 1),
                          notes=[f"profile level {have} vs required level {need}"])


def _location_dimension(req: JobRequirements, profile: Profile, weight: float) -> DimensionScore:
    prefs = profile.preferences
    remote_ok = "remote" in prefs.work_modes
    hybrid_ok = "hybrid" in prefs.work_modes
    onsite_ok = "onsite" in prefs.work_modes
    home = set(prefs.home_locations)
    loc = req.location_text.lower()
    at_home = any(h in loc for h in home)
    notes: list[str] = []
    r: float | None
    if req.geography == "restricted":
        r, notes = 0.1, [f"location restricted to a region that excludes Morocco ({req.location_text})"]
    elif req.geography == "compatible":
        r = 0.7 if req.onsite and not onsite_ok else 1.0
        notes = [f"location compatible ({req.location_text})"
                 + ("; on-site, whereas the profile states a hybrid/remote preference" if r < 1 else "")]
    elif req.geography == "global":
        r = 1.0 if remote_ok else 0.5
        notes = ["remote/worldwide" if remote_ok else "worldwide, but remote work is not among stated preferences"]
    elif req.geography == "local":
        if at_home:
            if req.onsite and not onsite_ok:
                r = 0.6 if hybrid_ok else 0.4
                notes = ["on-site in the home area; profile states a hybrid/remote preference"]
            else:
                r, notes = 1.0, ["located in the home area"]
        elif req.remote and prefs.remote_scope == "international":
            r, notes = 0.4, [f"remote but tied to a named place ({req.location_text})"]
        else:
            r, notes = 0.0, [f"on-site/hybrid outside the home area ({req.location_text})"]
    elif req.remote:  # remote, no geography stated
        r = 0.8 if remote_ok else 0.3
        notes = ["remote with no stated geographic restriction"]
    else:
        return DimensionScore(name="location", weight=weight, evaluated=False,
                              notes=["no location information in the posting"])
    return DimensionScore(name="location", weight=weight, evaluated=True, ratio=_r(r),
                          points=round(weight * _r(r), 1), notes=notes)


def _salary_upper_usd(salary: str | None) -> int | None:
    if not salary or "$" not in salary:
        return None
    nums = [int(n.replace(",", "")) for n in re.findall(r"\$\s*([\d,]{3,})", salary)]
    return max(nums) if nums else None


def _preferences_dimension(
    req: JobRequirements, profile: Profile, salary: str | None, weight: float
) -> DimensionScore:
    prefs = profile.preferences
    checks: list[float] = []
    notes: list[str] = []
    if prefs.employment_types and req.employment_type:
        ok = req.employment_type in prefs.employment_types
        checks.append(1.0 if ok else 0.0)
        notes.append(f"employment type {req.employment_type} {'is' if ok else 'is not'} among preferences")
    if prefs.min_salary_usd_year is not None:
        upper = _salary_upper_usd(salary)
        if upper is not None:
            ok = upper >= prefs.min_salary_usd_year
            checks.append(1.0 if ok else 0.0)
            notes.append(f"salary up to ${upper:,} vs minimum ${prefs.min_salary_usd_year:,}")
    if not checks:
        why = ("the profile states no employment-type or salary preferences"
               if not prefs.employment_types and prefs.min_salary_usd_year is None
               else "the posting gives no comparable employment type or salary")
        return DimensionScore(name="preferences", weight=weight, evaluated=False, notes=[why])
    r = sum(checks) / len(checks)
    return DimensionScore(name="preferences", weight=weight, evaluated=True, ratio=_r(r),
                          points=round(weight * _r(r), 1), notes=notes)


# ---- assembly -------------------------------------------------------------------------------
def build_requirements(job: JobInput, ai: AIRefinement | None = None) -> JobRequirements:
    req = analyze_job(title=job.title, description=job.description, location=job.location,
                      employment_type=job.employment_type, source=job.source)
    if ai is not None:  # AI-extracted skills were already checked against the posting text
        for s in ai.required_skills:
            c = canonical(s)
            if c not in req.required_skills:
                req.required_skills.append(c)
                if c in req.preferred_skills:
                    req.preferred_skills.remove(c)
        for s in ai.preferred_skills:
            c = canonical(s)
            if c not in req.required_skills and c not in req.preferred_skills:
                req.preferred_skills.append(c)
        req.required_skills.sort()
        req.preferred_skills.sort()
    return req


def score_job(
    job: JobInput, profile: Profile, *, weights: W.ScoringWeights = W.DEFAULT_WEIGHTS,
    ai: AIRefinement | None = None,
) -> ScoreResult:
    req = build_requirements(job, ai)
    pskills = expand_implied(set(profile.skills))
    w = weights

    skills_dim, sa = _skills_dimension(req, pskills, w.skills)
    matched = set(sa.matching_required) | set(sa.matching_preferred)
    dims = [
        skills_dim,
        _experience_dimension(req, profile, matched, w.experience),
        _role_dimension(req, profile, pskills, w.role, ai.role_fit_score if ai else None),
        _education_dimension(req, profile, w.education),
        _location_dimension(req, profile, w.location),
        _preferences_dimension(req, profile, job.salary, w.preferences),
    ]
    evaluated = [d for d in dims if d.evaluated]
    eval_weight = sum(d.weight for d in evaluated)
    raw = (sum(d.weight * (d.ratio or 0) for d in evaluated) / eval_weight * 100) if eval_weight else 0.0

    # --- confidence: how much do we actually know? -------------------------------------------
    info = (0.4 * min(1.0, req.description_length / 600)
            + 0.4 * min(1.0, (len(req.required_skills) + len(req.preferred_skills)) / 5)
            + 0.1 * (1.0 if req.has_title else 0.0)
            + 0.1 * (1.0 if (req.location_text or req.remote) else 0.0))
    coverage = eval_weight / 100
    confidence = 0.65 * info + 0.35 * coverage
    if ai is not None and ai.confidence is not None:
        confidence = 0.7 * confidence + 0.3 * ai.confidence
    confidence = round(max(0.0, min(1.0, confidence)), 2)

    req_cov = (len(sa.matching_required) + W.TRANSFERABLE_CREDIT * len(sa.transferable)) / len(sa.required) if sa.required else 1.0
    insufficient = (confidence < W.INSUFFICIENT_CONFIDENCE or eval_weight < W.MIN_EVALUATED_WEIGHT
                    or not skills_dim.evaluated and info < 0.5)
    loc_dim = next(d for d in dims if d.name == "location")
    blocked_location = loc_dim.evaluated and (loc_dim.ratio or 0) < 0.3  # hard geographic blocker
    score: int | None = None if insufficient else round(raw)
    if insufficient:
        rec = Recommendation.INSUFFICIENT_INFORMATION
    elif (score or 0) >= W.STRONG_MIN_SCORE and confidence >= W.STRONG_MIN_CONFIDENCE \
            and req_cov >= W.STRONG_MIN_REQUIRED_COVERAGE and not blocked_location:
        rec = Recommendation.STRONG_MATCH
    elif (score or 0) >= W.POSSIBLE_MIN_SCORE:
        rec = Recommendation.POSSIBLE_MATCH
    else:
        rec = Recommendation.WEAK_MATCH

    strengths, concerns = _narrative(req, sa, dims, profile, confidence, insufficient)
    if ai is not None:
        strengths += [s for s in ai.strengths if s not in strengths]
        concerns += [c for c in ai.concerns if c not in concerns]
    summary = _summary(score, confidence, rec, sa, dims)
    return ScoreResult(
        score=score, confidence=confidence, recommendation=rec, summary=summary,
        matching_skills=sorted(matched), missing_skills=sa.missing_required + sa.missing_preferred,
        strengths=strengths[:8], concerns=concerns[:8], dimensions=dims, skills=sa,
        ai_used=ai is not None,
    )


def _narrative(
    req: JobRequirements, sa: SkillAnalysis, dims: list[DimensionScore], profile: Profile,
    confidence: float, insufficient: bool,
) -> tuple[list[str], list[str]]:
    d = {x.name: x for x in dims}
    strengths: list[str] = []
    concerns: list[str] = []
    if sa.required:
        if sa.matching_required:
            strengths.append(f"Covers {len(sa.matching_required)} of {len(sa.required)} required skills: "
                             + ", ".join(sa.matching_required))
        if sa.missing_required:
            concerns.append("Missing required skills: " + ", ".join(sa.missing_required))
    if sa.matching_preferred:
        strengths.append("Has preferred skills: " + ", ".join(sa.matching_preferred))
    for t in sa.transferable:
        strengths.append(f"Transferable: {t.required} (via {', '.join(t.covered_by)})")
    exp = d["experience"]
    if exp.evaluated and (exp.ratio or 0) >= 1.0:
        strengths.append("Meets the experience requirement")
    elif exp.evaluated and (exp.ratio or 0) < 1.0:
        concerns.append("Experience below the requirement: " + exp.notes[0])
    if req.seniority == "junior" and profile.total_years >= 4:
        concerns.append("Entry-level role; the profile may be over-qualified")
    edu = d["education"]
    if edu.evaluated and (edu.ratio or 0) < 1.0:
        concerns.append("Education level below the stated requirement")
    elif edu.evaluated:
        strengths.append("Education requirement met")
    loc = d["location"]
    if loc.evaluated and (loc.ratio or 0) >= 0.8:
        strengths.append("Location/remote arrangement compatible: " + loc.notes[0])
    elif loc.evaluated and (loc.ratio or 0) <= 0.4:
        concerns.append("Location constraint: " + loc.notes[0])
    role = d["role"]
    if role.evaluated and (role.ratio or 0) >= 0.8:
        strengths.append("Role matches the profile (" + "; ".join(role.notes[:2]) + ")")
    if insufficient or confidence < 0.5:
        concerns.append("The posting lacks detail (confidence %.2f); treat the score with caution" % confidence)
    return strengths, concerns


def _summary(score: int | None, confidence: float, rec: Recommendation, sa: SkillAnalysis,
             dims: list[DimensionScore]) -> str:
    if rec is Recommendation.INSUFFICIENT_INFORMATION:
        return (f"Not enough information in the posting to score it reliably (confidence {confidence:.2f}). "
                "No score was assigned.")
    parts = [f"{rec.value.replace('_', ' ').capitalize()}: {score}/100 (confidence {confidence:.2f})."]
    if sa.required:
        parts.append(f"{len(sa.matching_required)}/{len(sa.required)} required skills matched"
                     + (f", missing {', '.join(sa.missing_required)}" if sa.missing_required else "") + ".")
    weak = [x.name for x in dims if x.evaluated and (x.ratio or 0) < 0.5]
    if weak:
        parts.append("Weak dimensions: " + ", ".join(weak) + ".")
    return " ".join(parts)
