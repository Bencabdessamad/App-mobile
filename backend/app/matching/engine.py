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
    EligibilityResult,
    EligibilityStatus,
    Recommendation,
    ScoreAdjustment,
    ScoreResult,
    SkillAnalysis,
    TransferableSkill,
)

from . import weights as W
from .geo import assess_geo
from .job_analysis import GENERIC_FAMILY, ROLE_FAMILIES, JobRequirements, analyze_job
from .skills import GENERIC_SKILLS, canonical, expand_implied, transfer_siblings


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
) -> tuple[DimensionScore, SkillAnalysis, set[str]]:
    """Skills dimension over *requirement units*: a single skill, or an "A or B" group (one match is enough).

    Returns (dimension, analysis, matched members). A transferable skill earns a small partial credit but
    never counts as possessed: a missing *core* skill stays visible in `missing_core`.
    """
    sa = SkillAnalysis(core=list(req.core_skills))
    core = set(req.core_skills)

    def units(skills: list[str], groups: list[list[str]]) -> list[list[str]]:
        grouped = {m for g in groups for m in g}
        return [*groups, *[[s] for s in skills if s not in grouped]]

    matched_members: set[str] = set()

    def classify(us: list[list[str]], *, is_required: bool) -> tuple[list[str], list[str], list[TransferableSkill], list[str]]:
        match: list[str] = []
        missing: list[str] = []
        transfer: list[TransferableSkill] = []
        missing_core: list[str] = []
        labels: list[str] = []
        for members in us:
            label = " or ".join(members)
            labels.append(label)
            if len(members) > 1:
                sa.alternatives.append(members)
            hits = [m for m in members if m in profile_skills]
            if hits:
                matched_members.update(hits)
                match.append(hits[0])
                continue
            transferred = next((TransferableSkill(required=m, covered_by=sib) for m in members
                                if (sib := transfer_siblings(m, profile_skills))), None)
            if transferred:
                transfer.append(transferred)
            else:
                missing.append(label)
            if is_required and any(m in core for m in members):
                missing_core.append(label)
        return match, missing, transfer, labels

    req_units = units(req.required_skills, req.required_groups)
    pref_units = units([p for p in req.preferred_skills], req.preferred_groups)
    m_req, x_req, t_req, req_labels = classify(req_units, is_required=True)
    m_pref, x_pref, t_pref, pref_labels = classify(pref_units, is_required=False)
    sa.required, sa.preferred = req_labels, pref_labels
    sa.matching_required, sa.matching_preferred = m_req, m_pref
    sa.missing_required, sa.missing_preferred = x_req, x_pref
    sa.transferable = t_req + t_pref
    # core skills the profile does not hold (transferable cover included: it is not mastery)
    sa.missing_core = sorted({" or ".join(u) for u in req_units
                              if any(m in core for m in u) and not any(m in profile_skills for m in u)})

    def ratio(n: int, match: list[str], transfer: list[TransferableSkill]) -> float:
        return (len(match) + W.TRANSFERABLE_CREDIT * len(transfer)) / n

    notes: list[str] = []
    if req_units and pref_units:
        r = (W.REQUIRED_SHARE * ratio(len(req_units), m_req, t_req)
             + (1 - W.REQUIRED_SHARE) * ratio(len(pref_units), m_pref, t_pref))
    elif req_units:
        r = ratio(len(req_units), m_req, t_req)
    elif pref_units:
        r = ratio(len(pref_units), m_pref, t_pref)
        notes.append("only preferred skills were found in the posting")
    else:
        return DimensionScore(name="skills", weight=weight, evaluated=False,
                              notes=["no recognisable skills in the posting"]), sa, matched_members
    notes.append(f"required: {len(m_req)} matched, {len(t_req)} transferable (credit "
                 f"{W.TRANSFERABLE_CREDIT:g}), {len(x_req)} missing")
    if pref_units:
        notes.append(f"preferred: {len(m_pref)} matched, {len(t_pref)} transferable, {len(x_pref)} missing")
    if sa.alternatives:
        notes.append("alternatives (one is enough): " + "; ".join(" / ".join(g) for g in sa.alternatives))
    if sa.missing_core:
        notes.append("core skills missing: " + ", ".join(sa.missing_core))
    return DimensionScore(name="skills", weight=weight, evaluated=True, ratio=_r(r),
                          points=round(weight * _r(r), 1), notes=notes), sa, matched_members


def _today_floor() -> date:
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    return date(now.year, now.month, 1)


def _mi(d: date) -> int:
    return d.year * 12 + d.month - 1


@dataclass
class SkillYears:
    effective: float  # professional years + internship-only years at reduced weight
    professional: float
    internship_only: float
    per_skill: dict[str, float]  # years of (any) experience evidencing each skill, internships weighted


def skill_years(profile: Profile, skills: set[str]) -> SkillYears:
    """Years of experience in `skills`: the union of the experiences that really list one of them
    (technologies or allow-listed tags). Overlaps count once; internship-only months count at
    INTERNSHIP_EXPERIENCE_WEIGHT. Generic skills (SQL, REST...) should not be passed in."""
    floor = _today_floor()

    def months(exps: list) -> set[int]:  # type: ignore[type-arg]
        out: set[int] = set()
        for e in exps:
            out.update(range(_mi(e.start), _mi(e.end or floor) + 1))
        return out

    def calc(wanted: set[str]) -> tuple[float, float, float]:
        rel = [e for e in profile.experiences if wanted & set(e.skills)]
        pro = months([e for e in rel if not e.internship])
        intern_only = months([e for e in rel if e.internship]) - pro
        return (len(pro) + W.INTERNSHIP_EXPERIENCE_WEIGHT * len(intern_only)) / 12, len(pro) / 12, len(intern_only) / 12

    eff, pro, intern = calc(skills)
    per = {s: round(calc({s})[0], 1) for s in sorted(skills)}
    return SkillYears(round(eff, 1), round(pro, 1), round(intern, 1), per)


def _experience_dimension(
    req: JobRequirements, profile: Profile, sa: SkillAnalysis, matched: set[str], weight: float
) -> tuple[DimensionScore, str | None]:
    """(dimension, reliability warning). The warning is set when the years could not be derived reliably."""
    if req.years_required is None:
        if req.seniority == "junior":
            return DimensionScore(name="experience", weight=weight, evaluated=True, ratio=1.0, points=weight,
                                  notes=["junior / entry-level role: profile qualifies"]), None
        return DimensionScore(name="experience", weight=weight, evaluated=False,
                              notes=["the posting states no experience requirement"]), None
    core_held = {s for s in matched if s in req.core_skills}
    specialised = {s for s in matched if s not in GENERIC_SKILLS}
    warning: str | None = None
    if core_held:
        basis_skills, basis = core_held, "core skills"
    elif req.core_skills:
        basis_skills, basis = set(), "core skills (none held)"
    elif specialised:
        basis_skills, basis = specialised, "matched specialised skills"
    else:
        basis_skills, basis = set(), "total professional experience"
    if basis_skills:
        sy = skill_years(profile, basis_skills)
        eff = sy.effective
        detail = ", ".join(f"{k} {v:g}y" for k, v in sy.per_skill.items())
        notes = [f"{eff:g} years of experience in the {basis} vs {req.years_required} required "
                 f"(professional {sy.professional:g}y + internship-only {sy.internship_only:g}y at "
                 f"{W.INTERNSHIP_EXPERIENCE_WEIGHT:g} weight)", f"per skill: {detail}"]
        if eff == 0:
            warning = ("Experience could not be established: the matched skills are listed in the CV but "
                       "no dated experience uses them.")
    elif basis == "core skills (none held)":
        eff = 0.0
        notes = [f"0 years of experience in the core skills ({', '.join(req.core_skills)}) vs {req.years_required} required"]
    else:
        eff = profile.professional_years
        notes = [f"{eff:g} years of total professional experience vs {req.years_required} required"]
        warning = ("Experience was compared on total years only: the posting names no specialised skill "
                   "to measure it against.")
    r = _r(eff / req.years_required)
    notes.extend(req.notes)
    return DimensionScore(name="experience", weight=weight, evaluated=True, ratio=r,
                          points=round(weight * r, 1), notes=notes), warning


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


def _location_dimension(req: JobRequirements, profile: Profile, weight: float) -> tuple[DimensionScore, EligibilityResult]:
    geo = assess_geo(req.geo, profile.preferences)
    eligibility = EligibilityResult(
        status=geo.status, work_mode=req.geo.work_mode, reasons=geo.reasons, to_verify=geo.to_verify,
        evidence=req.geo.evidence)
    if geo.ratio is None:
        return DimensionScore(name="location", weight=weight, evaluated=False, notes=geo.notes), eligibility
    return DimensionScore(name="location", weight=weight, evaluated=True, ratio=_r(geo.ratio),
                          points=round(weight * _r(geo.ratio), 1), notes=geo.notes), eligibility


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


def _information_quality(req: JobRequirements) -> float:
    """How much usable information the posting carries (not how long it is)."""
    specific = [x for x in {*req.required_skills, *req.preferred_skills} if x not in GENERIC_SKILLS]
    generic = [x for x in {*req.required_skills, *req.preferred_skills} if x in GENERIC_SKILLS]
    skills_signal = min(1.0, (len(specific) + 0.5 * len(generic)) / 5)
    structure = 0.5 * (req.years_required is not None) + 0.5 * (req.education_level is not None)
    geo_signal = 1.0 if (req.geo.work_mode != "unknown" and req.geo.place_kind != "none") else \
        0.5 if (req.geo.work_mode != "unknown" or req.geo.place_kind != "none") else 0.0
    return (0.3 * min(1.0, req.description_length / 600) + 0.3 * skills_signal
            + 0.1 * (1.0 if req.has_title else 0.0) + 0.15 * geo_signal + 0.15 * structure)


def score_job(
    job: JobInput, profile: Profile, *, weights: W.ScoringWeights = W.DEFAULT_WEIGHTS,
    ai: AIRefinement | None = None,
) -> ScoreResult:
    req = build_requirements(job, ai)
    pskills = expand_implied(set(profile.skills))
    w = weights

    skills_dim, sa, matched = _skills_dimension(req, pskills, w.skills)
    exp_dim, exp_warning = _experience_dimension(req, profile, sa, matched, w.experience)
    loc_dim, eligibility = _location_dimension(req, profile, w.location)
    dims = [
        skills_dim,
        exp_dim,
        _role_dimension(req, profile, pskills, w.role, ai.role_fit_score if ai else None),
        _education_dimension(req, profile, w.education),
        loc_dim,
        _preferences_dimension(req, profile, job.salary, w.preferences),
    ]
    evaluated = [d for d in dims if d.evaluated]
    eval_weight = sum(d.weight for d in evaluated)
    raw = (sum(d.weight * (d.ratio or 0) for d in evaluated) / eval_weight * 100) if eval_weight else 0.0

    # --- confidence: quality of the information and reliability of the assessment ------------
    info = _information_quality(req)
    coverage = eval_weight / 100
    confidence = 0.65 * info + 0.35 * coverage
    factors: list[str] = []
    if exp_warning:
        confidence -= 0.08
        factors.append("experience years could not be derived reliably (-0.08)")
    if req.role_families == [GENERIC_FAMILY]:
        confidence -= 0.05
        factors.append("role is only a generic 'engineer/developer' title (-0.05)")
    if ai is not None and ai.confidence is not None:
        confidence = 0.7 * confidence + 0.3 * ai.confidence
    if eligibility.status is EligibilityStatus.UNKNOWN:
        confidence = min(confidence, 0.65)
        factors.append("eligibility cannot be established from the posting: confidence capped at 0.65")
    confidence = round(max(0.0, min(1.0, confidence)), 2)

    req_cov = ((len(sa.matching_required) + W.TRANSFERABLE_CREDIT * len(sa.transferable)) / len(sa.required)
               if sa.required else 1.0)
    insufficient = (confidence < W.INSUFFICIENT_CONFIDENCE or eval_weight < W.MIN_EVALUATED_WEIGHT
                    or not skills_dim.evaluated and info < 0.5)
    ineligible = eligibility.status is EligibilityStatus.INELIGIBLE

    # --- adjusted score: technical score, then core-skill and eligibility rules ---------------
    technical: int | None = None if (insufficient and not ineligible) else round(raw)
    score: int | None = technical
    adjustments: list[ScoreAdjustment] = []
    missing_core = sa.missing_core
    title_missing = [m for m in missing_core if any(t in m.split(" or ") for t in req.title_skills)]
    core_fail = bool(title_missing or len(missing_core) >= 2)
    if score is not None and missing_core:
        if core_fail:
            # the job is about skills the profile lacks: cap instead of stacking penalties
            if score > W.CORE_FAIL_SCORE_CAP:
                score = W.CORE_FAIL_SCORE_CAP
            adjustments.append(ScoreAdjustment(
                kind="core_skill_cap", cap=W.CORE_FAIL_SCORE_CAP,
                reason=("the skill named in the job title is missing: " + ", ".join(title_missing)
                        if title_missing else f"{len(missing_core)} core skills are missing: "
                        + ", ".join(missing_core))))
        else:
            pen = min(W.CORE_MISSING_PENALTY * len(missing_core), W.CORE_MISSING_MAX_PENALTY)
            score = max(0, score - pen)
            adjustments.append(ScoreAdjustment(
                kind="core_skill_penalty", points=float(pen),
                reason=f"core skill missing: {', '.join(missing_core)}"))
    if score is not None and ineligible and score > W.INELIGIBLE_SCORE_CAP:
        score = W.INELIGIBLE_SCORE_CAP
        adjustments.append(ScoreAdjustment(kind="ineligible_cap", cap=W.INELIGIBLE_SCORE_CAP,
                                           reason="; ".join(eligibility.reasons[:1]) or "not eligible"))

    loc_blocked = loc_dim.evaluated and (loc_dim.ratio or 0) < W.STRONG_MIN_LOCATION
    if ineligible:
        rec = Recommendation.WEAK_MATCH  # an explicit blocker is itself sufficient information
    elif insufficient:
        rec = Recommendation.INSUFFICIENT_INFORMATION
    elif core_fail:
        rec = Recommendation.WEAK_MATCH
    elif (score or 0) >= W.STRONG_MIN_SCORE and confidence >= W.STRONG_MIN_CONFIDENCE \
            and req_cov >= W.STRONG_MIN_REQUIRED_COVERAGE and not loc_blocked \
            and eligibility.status is EligibilityStatus.ELIGIBLE and not missing_core:
        rec = Recommendation.STRONG_MATCH
    elif (score or 0) >= W.POSSIBLE_MIN_SCORE:
        rec = Recommendation.POSSIBLE_MATCH
    else:
        rec = Recommendation.WEAK_MATCH

    warnings = _warnings(eligibility, sa, exp_warning, req, profile)
    strengths, concerns = _narrative(req, sa, dims, profile, confidence, insufficient)
    for wmsg in warnings:
        if wmsg not in concerns:
            if wmsg.startswith(("NOT ELIGIBLE", "ELIGIBILITY")):
                concerns.insert(0, wmsg)
            else:
                concerns.append(wmsg)
    if ai is not None:
        strengths += [x for x in ai.strengths if x not in strengths]
        concerns += [c for c in ai.concerns if c not in concerns]
    summary = _summary(score, technical, confidence, rec, sa, dims, eligibility)
    return ScoreResult(
        score=score, technical_score=technical, confidence=confidence, recommendation=rec, summary=summary,
        matching_skills=sorted(matched), missing_skills=sa.missing_required + sa.missing_preferred,
        strengths=strengths[:8], concerns=concerns[:10], dimensions=dims, skills=sa,
        eligibility=eligibility, adjustments=adjustments, warnings=warnings, confidence_factors=factors,
        ai_used=ai is not None,
    )


def _warnings(eligibility: EligibilityResult, sa: SkillAnalysis, exp_warning: str | None,
              req: JobRequirements, profile: Profile) -> list[str]:
    out: list[str] = []
    if eligibility.status is EligibilityStatus.INELIGIBLE:
        out.append("NOT ELIGIBLE: " + " ".join(eligibility.reasons[:1]))
        out.extend(f"Also: {r}" for r in eligibility.reasons[1:3])
    elif eligibility.status is EligibilityStatus.UNKNOWN:
        out.append("ELIGIBILITY TO VERIFY before applying: " + " ".join(eligibility.to_verify or eligibility.reasons))
    if sa.missing_core:
        out.append("Core skills missing from the profile: " + ", ".join(sa.missing_core)
                   + (" (partial transferable experience does not replace them)" if sa.transferable else ""))
    if exp_warning:
        out.append(exp_warning)
    return out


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
        strengths.append(f"Partially transferable (not mastery): {t.required} (via {', '.join(t.covered_by)})")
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


def _summary(score: int | None, technical: int | None, confidence: float, rec: Recommendation, sa: SkillAnalysis,
             dims: list[DimensionScore], eligibility: EligibilityResult) -> str:
    parts: list[str] = []
    if eligibility.status is EligibilityStatus.INELIGIBLE:
        reason = eligibility.reasons[0] if eligibility.reasons else "explicit restriction"
        parts.append("Not eligible: " + reason.rstrip(" .") + ".")
    elif eligibility.status is EligibilityStatus.UNKNOWN:
        parts.append("Eligibility to verify.")
    if rec is Recommendation.INSUFFICIENT_INFORMATION:
        parts.append(f"Not enough information in the posting to score it reliably (confidence {confidence:.2f}). "
                     "No score was assigned.")
        return " ".join(parts)
    adj = f", technical {technical}" if technical is not None and technical != score else ""
    parts.append(f"{rec.value.replace('_', ' ').capitalize()}: {score}/100{adj} (confidence {confidence:.2f}).")
    if sa.required:
        parts.append(f"{len(sa.matching_required)}/{len(sa.required)} required skills matched"
                     + (f", missing {', '.join(sa.missing_required)}" if sa.missing_required else "") + ".")
    if sa.missing_core:
        parts.append("Core skills missing: " + ", ".join(sa.missing_core) + ".")
    weak = [x.name for x in dims if x.evaluated and (x.ratio or 0) < 0.5]
    if weak:
        parts.append("Weak dimensions: " + ", ".join(weak) + ".")
    return " ".join(parts)
