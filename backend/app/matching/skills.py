"""Skill vocabulary: canonical names, aliases, relationships and text extraction.

Used both to normalise the candidate profile and to find skills in job postings, so the two
sides always speak the same vocabulary.
"""

import re
from functools import lru_cache

# canonical -> aliases (surface forms, lower case)
_CATALOG: dict[str, tuple[str, ...]] = {
    # languages
    "python": (), "java": (), "javascript": ("js", "ecmascript"), "typescript": ("ts",),
    "kotlin": (), "swift": (), "golang": ("go lang",), "rust": (), "php": (), "ruby": (),
    "c#": ("csharp",), "c++": ("cpp",), "scala": (), "sql": ("pl/sql", "t-sql"), "bash": ("shell scripting",),
    # backend frameworks
    "spring boot": ("springboot",), "spring": ("spring framework",), "spring security": (),
    "spring data jpa": ("spring data",), "spring cloud gateway": (), "hibernate": (), "jpa": (),
    "fastapi": (), "flask": (), "django": (), "node.js": ("nodejs", "node js"), "express": ("express.js", "expressjs"),
    "nestjs": ("nest.js",), ".net": ("dotnet", ".net core", "asp.net"), "laravel": (), "symfony": (),
    # frontend / mobile
    "react": ("reactjs", "react.js", "react 18"), "react native": ("react-native",), "vue": ("vue.js", "vuejs"),
    "angular": ("angularjs",), "svelte": (), "next.js": ("nextjs",), "ionic": (), "flutter": (),
    "android": (), "ios": (), "tailwind css": ("tailwind", "tailwindcss"), "html": ("html5",), "css": ("css3",),
    # data
    "postgresql": ("postgres", "psql"), "mysql": ("mariadb",), "oracle": ("oracle db", "oracle database"),
    "mongodb": ("mongo",), "sqlite": (), "redis": (), "elasticsearch": ("opensearch",),
    "kafka": ("apache kafka",), "rabbitmq": (), "sql server": ("mssql", "microsoft sql server"),
    "cassandra": (), "firebase": (), "snowflake": (), "bigquery": (),
    # devops / cloud / architecture
    "docker": (), "kubernetes": ("k8s",), "aws": ("amazon web services",), "azure": ("microsoft azure",),
    "gcp": ("google cloud", "google cloud platform"), "terraform": (), "ansible": (), "jenkins": (),
    "gitlab ci": (), "github actions": (), "ci/cd": ("cicd", "ci cd"), "linux": (), "git": (),
    "microservices": ("microservice", "micro-services"), "rest": ("rest api", "restful", "rest apis", "restful api"),
    "graphql": (), "soap": ("soap api", "soap web services"), "openapi": ("swagger",), "grpc": (),
    # security / identity
    "microsoft entra id": ("entra id", "azure ad", "azure active directory", "entra"),
    "saml": ("saml 2.0", "saml2"), "oauth2": ("oauth", "oauth 2.0"), "jwt": (), "sso": ("single sign-on", "single sign on"),
    "mfa": ("multi-factor authentication", "2fa"), "rbac": (), "keycloak": (), "okta": (),
    # BPM / enterprise integration
    "appian": ("appian cloud",), "bpmn": ("bpmn 2.0",), "camunda": (), "pega": ("pegasystems",),
    "servicenow": (), "jira": (), "sap": (), "sap gateway": ("sap netweaver gateway",), "odata": (),
    "salesforce": (), "mulesoft": (), "bpm": ("business process management",),
    # AI / data science
    "machine learning": ("ml",), "deep learning": (), "nlp": ("natural language processing",),
    "llm": ("llms", "large language models", "large language model"), "rag": ("retrieval-augmented generation",),
    "pytorch": (), "tensorflow": (), "scikit-learn": ("sklearn",), "opencv": (), "prophet": (),
    "sarima": (), "bert": (), "bm25": (), "tf-idf": ("tfidf",), "pandas": (), "numpy": (),
    "langchain": (), "openai": (), "hugging face": ("huggingface",), "ai agents": ("agents ia", "ai agent", "agentic"),
    # practices / testing / IoT
    "agile": (), "scrum": (), "kanban": (), "junit": (), "pytest": (), "selenium": (), "cypress": (),
    "rfid": (), "iot": ("internet of things",), "mqtt": (),
}

# Hierarchy: having X also satisfies a requirement for Y.
IMPLIES: dict[str, frozenset[str]] = {
    "tailwind css": frozenset({"css"}),  # Tailwind is a CSS framework
    "sap gateway": frozenset({"sap"}),  # SAP Gateway is an SAP product: having it evidences SAP integration
    "spring boot": frozenset({"spring"}),
    "spring security": frozenset({"spring"}),
    "spring data jpa": frozenset({"spring", "jpa"}),
    "spring cloud gateway": frozenset({"spring"}),
    "hibernate": frozenset({"jpa"}),
}

# Transferable families: a missing skill is only *partially* covered by a family sibling.
FAMILIES: dict[str, frozenset[str]] = {
    "relational databases": frozenset({"postgresql", "mysql", "oracle", "sqlite", "sql server", "sql"}),
    # Redis (key-value cache) and Firebase (BaaS) are deliberately NOT siblings of the document stores.
    "document / wide-column stores": frozenset({"mongodb", "cassandra"}),
    "python web frameworks": frozenset({"fastapi", "flask", "django"}),
    # Angular and Svelte are deliberately absent: owning React/Vue does not evidence them (see NO_TRANSFER).
    "react ecosystem": frozenset({"react", "next.js"}),
    "cross-platform mobile": frozenset({"react native", "ionic"}),  # Flutter (Dart) is a different stack
    "native mobile": frozenset({"android", "ios", "kotlin", "swift"}),
    "jvm languages": frozenset({"java", "kotlin", "scala"}),
    "cloud platforms": frozenset({"aws", "azure", "gcp"}),
    "message brokers": frozenset({"kafka", "rabbitmq", "mqtt"}),
    "bpm platforms": frozenset({"appian", "camunda", "pega", "bpm", "bpmn"}),
    "identity providers": frozenset({"microsoft entra id", "keycloak", "okta"}),
    "auth protocols": frozenset({"saml", "oauth2", "jwt", "sso"}),
    "api styles": frozenset({"rest", "soap", "graphql", "grpc", "openapi"}),
    "node backend": frozenset({"node.js", "express", "nestjs"}),
    "containers": frozenset({"docker", "kubernetes"}),
    "ci tooling": frozenset({"jenkins", "gitlab ci", "github actions", "ci/cd"}),
    "ml frameworks": frozenset({"pytorch", "tensorflow", "scikit-learn"}),
    "llm tooling": frozenset({"llm", "rag", "langchain", "openai", "hugging face", "ai agents"}),
    "agile methods": frozenset({"agile", "scrum", "kanban"}),
    "test frameworks": frozenset({"junit", "pytest", "selenium", "cypress"}),
}

# Skills that are never credited as "transferable" from a sibling: they are framework/stack specific,
# so owning a neighbour (React for Angular, React Native for Flutter...) proves nothing about them.
NO_TRANSFER: frozenset[str] = frozenset({"angular", "svelte", "flutter"})

# Skills too generic to be evidence of specialised experience (years) or to be a job's core.
GENERIC_SKILLS: frozenset[str] = frozenset({
    "sql", "rest", "soap", "openapi", "git", "html", "css", "jira", "servicenow", "linux", "bash",
    "agile", "scrum", "kanban", "jwt", "ci/cd",
})

# Profile skills that may be evidenced by an experience/achievement *tag* (practices and
# architecture styles, not products): products must appear in `technologies`.
TAG_EVIDENCE_SKILLS: frozenset[str] = frozenset({"agile", "scrum", "kanban", "microservices", "rfid", "iot"})

_ALIAS_TO_CANONICAL: dict[str, str] = {}
for _canon, _aliases in _CATALOG.items():
    _ALIAS_TO_CANONICAL[_canon] = _canon
    for _a in _aliases:
        _ALIAS_TO_CANONICAL[_a] = _canon

CATALOG_SKILLS: frozenset[str] = frozenset(_CATALOG)

_VERSION_SUFFIX = re.compile(r"(?:\s+|-)v?\d+(?:\.\d+)*\+?$", re.IGNORECASE)
_BOUNDARY_BEFORE = r"(?<![A-Za-z0-9_+#])"
_BOUNDARY_AFTER = r"(?![A-Za-z0-9_+#]|\.[A-Za-z0-9])"


# Everyday words that are also skill names: never match their bare lower-case form.
_NO_SELF_MATCH = frozenset({"spring", "express"})  # still reachable via aliases ("spring framework", "express.js")
_UPPERCASE_ONLY = frozenset({"rest"})  # only "REST" (not "the rest of the team"); aliases like "restful" are fine
_CAPITALISED = frozenset({"swift"})  # "Swift" (not the adjective)


def _surface_ok(surface: str, canon: str) -> bool:
    if surface.lower() != canon:  # an alias: always fine
        return True
    if canon in _NO_SELF_MATCH:
        return False
    if canon in _UPPERCASE_ONLY:
        return surface.isupper()
    if canon in _CAPITALISED:
        return surface[:1].isupper()
    return True


@lru_cache(maxsize=1)
def _finder() -> re.Pattern[str]:
    forms = sorted(_ALIAS_TO_CANONICAL, key=len, reverse=True)
    body = "|".join(re.escape(f) for f in forms)
    return re.compile(f"{_BOUNDARY_BEFORE}({body}){_BOUNDARY_AFTER}", re.IGNORECASE)


def canonical(name: str) -> str:
    """Canonical form of one skill name: lower-case, version suffix removed, alias resolved."""
    cleaned = re.sub(r"\s+", " ", name.strip().lower())
    if cleaned in _ALIAS_TO_CANONICAL:
        return _ALIAS_TO_CANONICAL[cleaned]
    stripped = _VERSION_SUFFIX.sub("", cleaned).strip()
    return _ALIAS_TO_CANONICAL.get(stripped, stripped)


def find_skills(text: str) -> dict[str, int]:
    """Catalogue skills mentioned in `text` -> position of first mention (each counted once)."""
    found: dict[str, int] = {}
    for match in _finder().finditer(text):
        surface = match.group(1)
        canon = _ALIAS_TO_CANONICAL[surface.lower()]
        if _surface_ok(surface, canon):
            found.setdefault(canon, match.start())
    return found


def find_skill_spans(text: str) -> list[tuple[str, int, int]]:
    """Every catalogue skill mention in `text` as (canonical, start, end), in reading order."""
    spans: list[tuple[str, int, int]] = []
    for match in _finder().finditer(text):
        surface = match.group(1)
        canon = _ALIAS_TO_CANONICAL[surface.lower()]
        if _surface_ok(surface, canon):
            spans.append((canon, match.start(), match.end()))
    return spans


def normalize_skill_entry(entry: str) -> set[str]:
    """Normalise one profile skill entry such as 'Spring Data JPA/Hibernate' or 'Android (Java)'.

    Slash/comma separated parts are split, versions are dropped, and skills mentioned inside
    parentheses are added when they are in the catalogue.
    """
    result: set[str] = set()
    inner = re.findall(r"\(([^)]*)\)", entry)
    main = re.sub(r"\([^)]*\)", " ", entry)
    for part in re.split(r"[/,;]", main):
        part = part.strip()
        if part:
            result.add(canonical(part))
    for chunk in inner:
        result.update(find_skills(chunk))
    return {s for s in result if s}


def expand_implied(skills: set[str]) -> set[str]:
    out = set(skills)
    for s in skills:
        out |= IMPLIES.get(s, frozenset())
    return out


def families_of(skill: str) -> set[str]:
    return {name for name, members in FAMILIES.items() if skill in members}


def contains_skill(text: str, skill: str) -> bool:
    """True if `skill` (canonical or alias) is mentioned in `text` as a whole word."""
    forms = {skill, *(a for a, c in _ALIAS_TO_CANONICAL.items() if c == skill)}
    pattern = "|".join(re.escape(f) for f in sorted(forms, key=len, reverse=True))
    regex = re.compile(f"{_BOUNDARY_BEFORE}({pattern}){_BOUNDARY_AFTER}", re.IGNORECASE)
    return any(_surface_ok(m.group(1), _ALIAS_TO_CANONICAL.get(m.group(1).lower(), skill))
               for m in regex.finditer(text))


def transfer_siblings(skill: str, profile_skills: set[str]) -> list[str]:
    """Profile skills of the same family as `skill` (empty when `skill` never accepts transfer)."""
    if skill in NO_TRANSFER:
        return []
    return sorted({m for fam in families_of(skill) for m in FAMILIES[fam]
                   if m in profile_skills and m != skill})
