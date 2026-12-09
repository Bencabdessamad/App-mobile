"""Deterministic extraction of structured requirements from a job posting."""

import re
from dataclasses import dataclass, field

from app.profile.loader import (
    LEVEL_ASSOCIATE,
    LEVEL_BACHELOR,
    LEVEL_DOCTORATE,
    LEVEL_MASTER,
)

from .geo import GeoSignals, analyze_geo
from .skills import GENERIC_SKILLS, find_skill_spans, find_skills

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
    (LEVEL_MASTER, re.compile(r"\bmaster(?:'?s|’s)?\b|\bm\.?sc\b|bac\s*\+\s*5|diplôme d'ingénieur|engineering degree|ingénieur d'état", re.I)),
    (LEVEL_BACHELOR, re.compile(r"\bbachelor(?:'?s|’s)?\b|\bb\.?sc\b|licence|bac\s*\+\s*[34]\b", re.I)),
    (LEVEL_ASSOCIATE, re.compile(r"\bassociate(?:'?s|’s)? degree\b|\bdut\b|\bbts\b|bac\s*\+\s*2", re.I)),
]
_EDU_GENERIC = re.compile(r"\b(?:university |college )?degree\b|\bdiplôme\b", re.I)
_EDU_ALTERNATIVE = re.compile(r"\bor\b|\bou\b|/|\band/or\b|\bequivalent\b", re.I)
_EDU_CUMULATIVE = re.compile(r"\band\b(?!/or)|\bet\b|&", re.I)


def _education_requirement(line: str) -> int | None:
    """Minimum level a line asks for. "Master's or PhD" -> Master (alternatives: lowest accepted);
    "Bachelor's and Master's" -> Master (cumulative: highest); a lone "degree" -> Bachelor."""
    levels = [lvl for lvl, pat in _EDU_PATTERNS if pat.search(line)]
    if not levels:
        return LEVEL_BACHELOR if _EDU_GENERIC.search(line) else None
    if len(levels) == 1:
        return levels[0]
    if _EDU_CUMULATIVE.search(line) and not _EDU_ALTERNATIVE.search(line):
        return max(levels)
    return min(levels)


_EMPLOYMENT = [
    ("internship", re.compile(r"internship|\bintern\b|stage\b|stagiaire", re.I)),
    ("freelance", re.compile(r"freelance|independent contractor", re.I)),
    ("contract", re.compile(r"\bcontract(?:or)?\b|\bcdd\b|fixed[- ]term", re.I)),
    ("part_time", re.compile(r"part[- ]time|temps partiel", re.I)),
    ("full_time", re.compile(r"full[- ]time|temps plein|\bcdi\b", re.I)),
]

# Role families: keyword signals in a job title/description, and the profile skills proving the family.
ROLE_FAMILIES: dict[str, tuple[re.Pattern[str], frozenset[str], int]] = {
    "backend": (re.compile(
        r"back[- ]?end|server[- ]side|api (developer|engineer)|"
        r"\b(?:java|python|node(?:\.?js)?|spring(?: boot)?|golang|\.net|c#|php|ruby|kotlin|scala)\b"
        r"[\w\s/+.#&-]{0,30}?\b(?:software\s+)?(?:developer|engineer|programmer)\b", re.I),
                frozenset({"java", "spring boot", "python", "fastapi", "node.js", "rest"}), 2),
    "frontend": (re.compile(
        r"front[- ]?end|ui developer|\b(?:react|vue|angular|svelte|next\.?js)\b[\w\s/+.#&-]{0,20}?"
        r"\b(?:developer|engineer)\b|web developer", re.I),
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
    # "A or B or C": one matching member is enough. Members also appear in the flat lists above.
    required_groups: list[list[str]] = field(default_factory=list)
    preferred_groups: list[list[str]] = field(default_factory=list)
    # Skills the job is *about*: named in the title, asked with a years requirement / strength word,
    # or repeated. Generic skills (SQL, REST, Git...) are never core.
    core_skills: list[str] = field(default_factory=list)
    title_skills: list[str] = field(default_factory=list)
    years_required: int | None = None
    seniority: str | None = None  # junior | senior | lead
    education_level: int | None = None
    remote: bool = False
    hybrid: bool = False
    onsite: bool = False
    geography: str = "unknown"  # global | compatible | restricted | local | unknown
    geo: GeoSignals = field(default_factory=GeoSignals)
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


_OR_JOINER = re.compile(r"\s*(?:,\s*)?\b(?:or|ou)\b\s*(?:either\s+)?", re.I)
_CORE_MARK = re.compile(
    r"\bstrong\b|\badvanced\b|\bexpert(?:ise)?\b|\bproficien\w*|\bdeep\b|\bsolid\b|\bextensive\b|\bin-depth\b|"
    r"\bproven\b|\bhands-on\b|\bmastery\b|\bconfirmé\b|\bmaîtrise\b|\bsolide\b|\bavancé\b", re.I)


def _alternative_groups(line: str) -> list[list[str]]:
    """Skills joined by "or" on one line: ["java", "python", "c++"] for "Java or Python or C++"."""
    spans = find_skill_spans(line)
    groups: list[list[str]] = []
    chain: list[str] = []
    for i, (skill, start, end) in enumerate(spans):
        if chain and i > 0 and _OR_JOINER.fullmatch(line[spans[i - 1][2]:start]):
            if skill not in chain:
                chain.append(skill)
            continue
        if len(chain) > 1:
            groups.append(chain)
        chain = [skill]
    if len(chain) > 1:
        groups.append(chain)
    return groups


def _years_in(line: str) -> list[int]:
    out: list[int] = []
    for lo, _hi in _YEARS_RANGE.findall(line):
        out.append(int(lo))
    if not _YEARS_RANGE.search(line):
        out.extend(int(n) for n in _YEARS_SINGLE.findall(line))
    return out


# Core skills -> role family they imply when the title itself is only "engineer/developer".
_SKILL_FAMILY: dict[str, str] = {
    **{k: "backend" for k in ("java", "spring boot", "spring", "python", "fastapi", "django", "flask", "node.js",
                              "express", "nestjs", ".net", "golang", "php", "laravel", "symfony", "kotlin")},
    **{k: "frontend" for k in ("react", "vue", "angular", "svelte", "next.js")},
    **{k: "mobile" for k in ("react native", "flutter", "android", "ios", "swift")},
    **{k: "bpm" for k in ("appian", "camunda", "pega", "bpmn", "bpm")},
    **{k: "ai_ml" for k in ("machine learning", "deep learning", "pytorch", "tensorflow", "nlp", "llm")},
    **{k: "devops" for k in ("kubernetes", "terraform", "ansible", "jenkins")},
    **{k: "identity_security" for k in ("microsoft entra id", "saml", "keycloak", "okta")},
}


def analyze_job(
    *, title: str, description: str | None, location: str | None, employment_type: str | None,
    source: str = "",
) -> JobRequirements:
    desc = (description or "").strip()
    req = JobRequirements(description_length=len(desc), has_title=bool(title.strip()))
    lines = _classify_lines(desc)

    required: dict[str, int] = {}
    preferred: dict[str, int] = {}
    singles: set[str] = set()  # skills asked for on their own (not only inside an "A or B" group)
    req_groups: list[list[str]] = []
    pref_groups: list[list[str]] = []
    core: set[str] = set()
    mentions: dict[str, int] = {}  # number of distinct lines naming a skill (title included)

    title_found = find_skills(title)
    for skill in title_found:
        required[skill] = 0  # a skill named in the title is always required
        singles.add(skill)
        mentions[skill] = 1
        if skill not in GENERIC_SKILLS:
            core.add(skill)
    req.title_skills = sorted(title_found)

    for mode, line in lines:
        found = find_skills(line)
        if not found or mode == "ignore":
            continue
        for skill in found:
            mentions[skill] = mentions.get(skill, 0) + 1
        if _INLINE_PREFERRED.search(line):
            bucket, is_pref = preferred, True
        elif _INLINE_REQUIRED.search(line) or mode == "required":
            bucket, is_pref = required, False
        elif mode == "preferred":
            bucket, is_pref = preferred, True
        else:
            bucket, is_pref = required, False  # default: a skill asked for in the body is a requirement
        for skill, pos in found.items():
            bucket.setdefault(skill, pos)
        groups = _alternative_groups(line)
        grouped = {m for g in groups for m in g}
        (pref_groups if is_pref else req_groups).extend(groups)
        if not is_pref:
            singles.update(set(found) - grouped)
            strong = bool(_CORE_MARK.search(line) or _years_in(line))
            if strong:
                core.update(sk for sk in found if sk not in GENERIC_SKILLS)
    # a skill repeated in the posting (intro, duties, requirements) is what the job is about
    for skill, n in mentions.items():
        if n >= 2 and skill in required and skill not in GENERIC_SKILLS:
            core.add(skill)

    # groups: a member also required on its own makes the group moot; keep each group once
    def clean(groups: list[list[str]], pool: dict[str, int]) -> list[list[str]]:
        out: list[list[str]] = []
        for g in groups:
            members = [m for m in dict.fromkeys(g) if m in pool]
            if len(members) > 1 and not (set(members) & singles) and members not in out:
                out.append(members)
        return out

    req.required_groups = clean(req_groups, required)
    req.preferred_groups = clean([g for g in pref_groups if not (set(g) & set(required))], preferred)
    req.required_skills = sorted(required)
    req.preferred_skills = sorted(s for s in preferred if s not in required)
    req.core_skills = sorted(core & set(required))

    # experience
    years: list[int] = []
    for _, line in lines:
        if _EXPERIENCE_WORD.search(line):
            years.extend(_years_in(line))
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

    # education: lowest level among the non-"preferred" lines; alternatives on one line -> lowest accepted
    levels: list[int] = []
    for _, line in lines:
        if _INLINE_PREFERRED.search(line):
            continue
        level = _education_requirement(line)
        if level is not None:
            levels.append(level)
    req.education_level = min(levels) if levels else None

    geo = analyze_geo(title=title, location=location, description=desc, source=source)
    req.geo = geo
    req.location_text = geo.location_text
    req.remote = geo.work_mode == "remote"
    req.hybrid = geo.work_mode == "hybrid"
    req.onsite = geo.work_mode == "onsite"
    req.geography = geo.geography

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
    if fams == [GENERIC_FAMILY] and req.core_skills:
        # "Software Engineer": the technologies it is about say which kind
        votes: dict[str, int] = {}
        for sk in req.core_skills:
            if fam := _SKILL_FAMILY.get(sk):
                votes[fam] = votes.get(fam, 0) + 1
        if votes:
            best = max(votes.values())
            fams = [f for f, v in votes.items() if v == best][:1]
            req.notes.append(f"role family '{fams[0]}' inferred from the core technologies")
    req.role_families = fams
    return req
