"""Deterministic extraction of structured requirements from a job posting."""

import re
from dataclasses import dataclass, field

from app.profile.loader import (
    LEVEL_ASSOCIATE,
    LEVEL_BACHELOR,
    LEVEL_DOCTORATE,
    LEVEL_MASTER,
)

from .skills import find_skills

_HEADING_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("ignore", re.compile(
        r"^(about (us|the company|the team)|who we are|our (culture|mission|values)|benefits|perks|"
        r"what we offer|we offer|why join|equal opportunity|à propos|avantages|nous offrons|notre société)", re.I)),
    ("preferred", re.compile(
        r"^(nice[- ]to[- ]haves?|preferred|bonus|desired|a plus|pluses|good to have|souhaité|atouts?|apprécié)", re.I)),
    ("required", re.compile(
        r"^(requirements?|qualifications?|what you('|’)?ll need|what we('|’)?re looking for|must[- ]haves?|"
        r"you have|your profile|skills|minimum|profil recherché|compétences|exigences|prérequis|required)", re.I)),
    ("responsibilities", re.compile(
        r"^(responsibilities|what you('|’)?ll do|your role|the role|missions?|tâches|about the role|key duties)", re.I)),
]
_INLINE_PREFERRED = re.compile(
    r"nice[- ]to[- ]have|preferred|bonus|a plus|is a plus|desirable|souhait|atout|apprécié|"
    r"would be (?:great|an advantage)|advantage|ideally|familiarity", re.I)
_INLINE_REQUIRED = re.compile(r"\bmust\b|required|requirement|mandatory|exigé|obligatoire|essential|strong experience", re.I)

_YEARS_RANGE = re.compile(r"(\d{1,2})\s*\+?\s*(?:-|–|to|à)\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?|ans)\b", re.I)
_YEARS_SINGLE = re.compile(r"(\d{1,2})\s*\+?\s*(?:years?|yrs?|ans)\b", re.I)
_EXPERIENCE_WORD = re.compile(r"experience|expérience|expertise|background|minimum|at least", re.I)

_SENIOR_TITLE = re.compile(r"\b(senior|sr\.?|confirmé|expérimenté)\b", re.I)
_LEAD_TITLE = re.compile(r"\b(lead|principal|staff|head of|architect|architecte|manager)\b", re.I)
_JUNIOR_TITLE = re.compile(r"\b(junior|jr\.?|intern(ship)?|stagiaire|entry[- ]level|graduate|trainee|apprenti)\b", re.I)

_EDU_PATTERNS: list[tuple[int, re.Pattern[str]]] = [
    (LEVEL_DOCTORATE, re.compile(r"\bph\.?d\b|doctorate|doctorat", re.I)),
    (LEVEL_MASTER, re.compile(r"\bmaster'?s?\b|\bm\.?sc\b|bac\s*\+\s*5|diplôme d'ingénieur|engineering degree|ingénieur d'état", re.I)),
    (LEVEL_BACHELOR, re.compile(r"\bbachelor'?s?\b|\bb\.?sc\b|licence|bac\s*\+\s*[34]\b|\b(?:university |college )?degree\b", re.I)),
    (LEVEL_ASSOCIATE, re.compile(r"\bassociate'?s? degree\b|\bdut\b|\bbts\b|bac\s*\+\s*2", re.I)),
]

_REMOTE = re.compile(r"\bremote(?:ly)?\b|télétravail|work from home|\bwfh\b|fully distributed|work from anywhere", re.I)
_HYBRID = re.compile(r"\bhybrid|hybride", re.I)
_ONSITE = re.compile(r"on[- ]?site|sur site|in[- ]office|présentiel|office[- ]based", re.I)
_GLOBAL_LOC = re.compile(r"worldwide|anywhere|global|international|\bworld\b|any ?where", re.I)
_COMPATIBLE_REGIONS = re.compile(r"morocco|maroc|africa|afrique|\bemea\b|\bmena\b|north africa", re.I)
_RESTRICTED_REGIONS = re.compile(
    r"\busa?\b|u\.s\.|united states|\bcanada\b|\buk\b|united kingdom|\beurope\b|\beu\b|european union|"
    r"\blatam\b|latin america|\bapac\b|\basia\b|\bindia\b|\baustralia\b|\bgermany\b|\bfrance\b|\bspain\b|"
    r"\bnetherlands\b|\bbrazil\b|\bmexico\b|\bargentina\b|\bpoland\b|\bportugal\b|\bireland\b|\bsingapore\b|"
    r"\bnorth america\b|\bamericas?\b", re.I)

_EMPLOYMENT = [
    ("internship", re.compile(r"internship|\bintern\b|stage\b|stagiaire", re.I)),
    ("freelance", re.compile(r"freelance|independent contractor", re.I)),
    ("contract", re.compile(r"\bcontract(?:or)?\b|\bcdd\b|fixed[- ]term", re.I)),
    ("part_time", re.compile(r"part[- ]time|temps partiel", re.I)),
    ("full_time", re.compile(r"full[- ]time|temps plein|\bcdi\b", re.I)),
]

# Role families: keyword signals in a job title/description, and the profile skills proving the family.
ROLE_FAMILIES: dict[str, tuple[re.Pattern[str], frozenset[str], int]] = {
    "backend": (re.compile(r"back[- ]?end|server[- ]side|api (developer|engineer)|java developer|python developer|java engineer", re.I),
                frozenset({"java", "spring boot", "python", "fastapi", "node.js", "rest"}), 2),
    "frontend": (re.compile(r"front[- ]?end|ui developer|react developer|vue developer|web developer", re.I),
                 frozenset({"react", "vue", "angular", "typescript", "javascript"}), 2),
    "fullstack": (re.compile(r"full[- ]?stack", re.I),
                  frozenset({"react", "vue", "java", "spring boot", "python", "node.js"}), 3),
    "mobile": (re.compile(r"mobile|android|\bios\b|react native|flutter", re.I),
               frozenset({"react native", "android", "ios", "ionic", "swift"}), 1),
    "integration": (re.compile(r"integration|intégration|middleware|\bapi\b.*engineer|esb|interface", re.I),
                    frozenset({"rest", "soap", "sap gateway", "openapi", "kafka"}), 2),
    "bpm": (re.compile(r"appian|\bbpm\b|process automation|workflow|low[- ]?code|camunda|pega", re.I),
            frozenset({"appian", "bpmn", "bpm", "process models"}), 1),
    "ai_ml": (re.compile(r"machine learning|\bml\b|\bai\b|data scientist|nlp|\bllm\b|artificial intelligence|intelligence artificielle", re.I),
              frozenset({"pytorch", "nlp", "llm", "rag", "opencv", "prophet", "ai agents", "bert"}), 2),
    "identity_security": (re.compile(r"identity|\biam\b|security engineer|sécurité|entra|\bsso\b|access management", re.I),
                          frozenset({"microsoft entra id", "saml", "oauth2", "sso", "mfa", "rbac"}), 2),
    "devops": (re.compile(r"devops|\bsre\b|site reliability|platform engineer|infrastructure|cloud engineer", re.I),
               frozenset({"docker", "kubernetes", "terraform", "jenkins", "aws", "ci/cd"}), 2),
    "data_engineering": (re.compile(r"data engineer|etl|data pipeline|big data|analytics engineer", re.I),
                         frozenset({"kafka", "sql", "postgresql", "python"}), 3),
    "software_engineer": (re.compile(r"software (engineer|developer)|ingénieur (logiciel|d'études)|développeur|developer|engineer|programmer", re.I),
                          frozenset(), 0),
}
GENERIC_FAMILY = "software_engineer"

EDUCATION_LEVELS = {"associate": LEVEL_ASSOCIATE, "bachelor": LEVEL_BACHELOR,
                    "master": LEVEL_MASTER, "doctorate": LEVEL_DOCTORATE}


@dataclass
class JobRequirements:
    required_skills: list[str] = field(default_factory=list)
    preferred_skills: list[str] = field(default_factory=list)
    years_required: int | None = None
    seniority: str | None = None  # junior | senior | lead
    education_level: int | None = None
    remote: bool = False
    hybrid: bool = False
    onsite: bool = False
    geography: str = "unknown"  # global | compatible | restricted | local | unknown
    location_text: str = ""
    employment_type: str | None = None
    role_families: list[str] = field(default_factory=list)
    description_length: int = 0
    has_title: bool = False
    notes: list[str] = field(default_factory=list)


def _heading_mode(text: str) -> str | None:
    for name, pattern in _HEADING_RULES:
        if pattern.match(text):
            return name
    return None


def _classify_lines(description: str) -> list[tuple[str, str]]:
    """(mode, line) pairs, where mode is the section mode in force for the line.

    A heading may stand alone ("Requirements:") or prefix content ("What we offer: remote, AWS").
    """
    mode = "default"
    out: list[tuple[str, str]] = []
    for raw in re.split(r"[\r\n]+", description):
        line = raw.strip(" \t•-*–·▪●")
        if not line:
            continue
        inline = re.match(r"^([^:]{2,50}):\s*(.*)$", line)
        if inline and (new_mode := _heading_mode(inline.group(1).strip())):
            mode = new_mode
            line = inline.group(2).strip()
            if not line:
                continue
        elif len(line) <= 60 and (new_mode := _heading_mode(line.rstrip(":").strip())):
            mode = new_mode  # standalone heading line
            continue
        elif line.endswith(":") and len(line) <= 60:
            mode = "default"  # unknown heading resets the section
            continue
        out.append((mode, line))
    return out


def _detect_location(req: JobRequirements, location: str, text_head: str, source: str) -> None:
    loc = location.strip()
    req.location_text = loc
    combined = f"{loc} {text_head}"
    req.remote = bool(_REMOTE.search(combined)) or source == "remotive"
    req.hybrid = bool(_HYBRID.search(combined))
    req.onsite = bool(_ONSITE.search(combined)) and not req.remote
    if not loc:
        req.geography = "unknown"
        return
    if _COMPATIBLE_REGIONS.search(loc):
        req.geography = "compatible"
    elif _GLOBAL_LOC.search(loc) and not _RESTRICTED_REGIONS.search(loc):
        req.geography = "global"
    elif _RESTRICTED_REGIONS.search(loc):
        req.geography = "restricted"
    else:
        req.geography = "local"  # a named place we cannot classify; compared with the profile's home


def analyze_job(
    *, title: str, description: str | None, location: str | None, employment_type: str | None,
    source: str = "",
) -> JobRequirements:
    desc = (description or "").strip()
    req = JobRequirements(description_length=len(desc), has_title=bool(title.strip()))

    required: dict[str, int] = {}
    preferred: dict[str, int] = {}
    for skill in find_skills(title):
        required[skill] = 0  # a skill named in the title is always required
    for mode, line in _classify_lines(desc):
        found = find_skills(line)
        if not found:
            continue
        if mode == "ignore":
            continue
        if _INLINE_PREFERRED.search(line):
            bucket = preferred
        elif _INLINE_REQUIRED.search(line) or mode == "required":
            bucket = required
        elif mode == "preferred":
            bucket = preferred
        else:
            bucket = required  # default: a skill asked for in the body is a requirement
        for skill, pos in found.items():
            bucket.setdefault(skill, pos)
    req.required_skills = sorted(required)
    req.preferred_skills = sorted(s for s in preferred if s not in required)

    # experience
    years: list[int] = []
    for _, line in _classify_lines(desc):
        if not _EXPERIENCE_WORD.search(line):
            continue
        for lo, _hi in _YEARS_RANGE.findall(line):
            years.append(int(lo))
        if not _YEARS_RANGE.search(line):
            years.extend(int(n) for n in _YEARS_SINGLE.findall(line))
    years = [y for y in years if 0 < y <= 20]
    req.years_required = max(years) if years else None
    if _LEAD_TITLE.search(title):
        req.seniority = "lead"
    elif _SENIOR_TITLE.search(title):
        req.seniority = "senior"
    elif _JUNIOR_TITLE.search(title):
        req.seniority = "junior"
    if req.years_required is None:
        req.years_required = {"lead": 7, "senior": 5}.get(req.seniority or "")
        if req.years_required:
            req.notes.append(f"experience inferred from the {req.seniority} title")

    # education: lowest level among non-"preferred" mentions
    levels: list[int] = []
    for _, line in _classify_lines(desc):
        if _INLINE_PREFERRED.search(line):
            continue
        for level, pattern in _EDU_PATTERNS:
            if pattern.search(line):
                levels.append(level)
                break
    req.education_level = min(levels) if levels else None

    _detect_location(req, location or "", f"{title}\n{desc[:600]}", source)

    if employment_type:
        req.employment_type = employment_type
    else:
        blob = f"{title}\n{desc[:1500]}"
        for name, pattern in _EMPLOYMENT:
            if pattern.search(blob):
                req.employment_type = name
                break

    head = f"{title}\n{desc[:500]}"
    fams = [n for n, (pat, _, _) in ROLE_FAMILIES.items() if n != GENERIC_FAMILY and pat.search(title)]
    if not fams:
        fams = [n for n, (pat, _, _) in ROLE_FAMILIES.items() if n != GENERIC_FAMILY and pat.search(head)][:2]
    if not fams and ROLE_FAMILIES[GENERIC_FAMILY][0].search(title):
        fams = [GENERIC_FAMILY]
    req.role_families = fams
    return req
