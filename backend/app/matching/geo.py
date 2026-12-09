"""Work-mode, geography and work-authorisation analysis of a posting, and eligibility.

Two independent steps:

* `analyze_geo` reads the *whole* posting (title, location field, description) and extracts
  signals: remote / hybrid / on-site (with negations such as "No remote work"), the place, and
  explicit restrictions (residency, work authorisation, visa sponsorship).
* `assess_geo` confronts those signals with the candidate's documented preferences and says
  whether the job is `eligible`, `ineligible` or `unknown` (needs verification), with reasons.

The engine never invents a legal situation: a foreign work-authorisation requirement that the
profile does not document yields `unknown` ("to verify"); only an explicit restriction that
contradicts what the profile states (Rabat, hybrid Morocco or international remote) yields
`ineligible`.
"""

import re
from dataclasses import dataclass, field

from app.profile.models import WorkPreferences
from app.schemas.scoring import EligibilityStatus

# ---- places -------------------------------------------------------------------------------------
# Moroccan cities (lower case, accent-folded forms are added by `_fold`).
MOROCCAN_CITIES: tuple[str, ...] = (
    "rabat", "salé", "sale", "témara", "temara", "skhirat", "casablanca", "casa", "tanger", "tangier",
    "marrakech", "marrakesh", "fès", "fes", "fez", "meknès", "meknes", "agadir", "kénitra", "kenitra",
    "oujda", "tétouan", "tetouan", "el jadida", "mohammedia", "nador", "safi", "laâyoune", "laayoune",
    "béni mellal", "beni mellal", "essaouira", "settat", "berrechid", "nouaceur", "technopolis",
)
# Cities commutable from Rabat: "home area" for a hybrid arrangement.
HOME_AREA: dict[str, frozenset[str]] = {
    "rabat": frozenset({"rabat", "salé", "sale", "témara", "temara", "skhirat", "technopolis"}),
}
_AMBIGUOUS_CITIES = frozenset({"sale", "casa", "safi", "fes", "fez"})  # only accepted next to Morocco/in a location field

_COMPATIBLE = re.compile(r"\bmorocco\b|\bmaroc\b|\bafrica\b|\bafrique\b|\bemea\b|\bmena\b|north africa", re.I)
_GLOBAL = re.compile(r"worldwide|world[- ]wide|anywhere|\bglobal(?:ly)?\b|international|\bworld\b|any ?where|"
                     r"\bglobal\b|remote[- ]first", re.I)

_ACRONYM = r"(?-i:US|USA|U\.S\.A?\.?|UK|U\.K\.|EU|EEA)"
_REGION = (
    rf"(?:{_ACRONYM}|united states(?: of america)?|america|canada|united kingdom|great britain|england|"
    r"europe(?:an union)?|germany|france|spain|italy|netherlands|ireland|poland|portugal|belgium|"
    r"switzerland|sweden|norway|denmark|finland|austria|brazil|mexico|argentina|colombia|latam|"
    r"latin america|india|australia|new zealand|singapore|japan|uae|united arab emirates|"
    r"saudi arabia|qatar|apac|asia|north america|americas?|pakistan|philippines|turkey|israel)"
)
_FOREIGN_CITIES = (
    "paris|london|berlin|munich|madrid|barcelona|lisbon|amsterdam|dublin|new york|san francisco|seattle|"
    "austin|boston|chicago|los angeles|san jose|palo alto|toronto|vancouver|montreal|dubai|abu dhabi|riyadh|"
    "doha|sydney|melbourne|bangalore|bengaluru|brussels|zurich|geneva|luxembourg|milan|rome|stockholm|"
    "copenhagen|oslo|warsaw|prague|vienna|lyon|toulouse|manchester|denver|atlanta|miami|dallas|houston"
)
_FOREIGN = re.compile(rf"(?<![A-Za-z0-9]){_REGION}(?![A-Za-z0-9])|\b(?:{_FOREIGN_CITIES})\b", re.I)
_REGION_RE = re.compile(rf"(?<![A-Za-z0-9]){_REGION}(?![A-Za-z0-9])", re.I)

# ---- work mode ----------------------------------------------------------------------------------
_REMOTE_WORD = re.compile(r"\bremote(?:ly)?\b|télétravail|teletravail|work from (?:home|anywhere)|\bwfh\b|"
                          r"telecommut|fully distributed|distributed team", re.I)
_REMOTE_NEGATED = re.compile(
    r"\bno\s+(?:remote|telework|telecommut\w*|work[- ]from[- ]home|wfh|home[- ]office)\b|"
    r"\bnot\s+remote\b|\bnon[- ]remote\b|\bwithout\s+remote\b|"
    r"\bremote(?:\s+work(?:ing)?)?\s+(?:is\s+|are\s+)?(?:not|n't)\s+"
    r"(?:available|possible|offered|allowed|supported|permitted|an\s+option|accepted)\b|"
    r"\bremote(?:\s+work(?:ing)?)?\s+(?:is\s+)?unavailable\b|"
    r"\b(?:do(?:es)?\s+not|don'?t|doesn'?t|cannot|can'?t|unable\s+to|not\s+able\s+to|won'?t|will\s+not)\s+"
    r"(?:offer|allow|support|provide|accept)\s+(?:any\s+)?(?:remote|telework|work[- ]from[- ]home|wfh)\b|"
    r"\bpas\s+de\s+télétravail|\btélétravail\s+(?:non|impossible|pas\s+possible|exclu)|"
    r"\bsans\s+télétravail", re.I)
_ONSITE_ONLY = re.compile(
    r"\bon[- ]?site\s+only\b|\bonly\s+on[- ]?site\b|\bin[- ]office\s+only\b|\boffice[- ]only\b|"
    r"\b(?:fully|100\s*%|entirely|strictly|exclusively|purely)\s+(?:on[- ]?site|in[- ]office|office[- ]based)\b|"
    r"\bmust\s+(?:work|be)\s+(?:from|in|at)\s+(?:the|our)\s+(?:[\w-]+\s+)?office\b|"
    r"\b100\s*%\s*présentiel|présentiel\s+(?:uniquement|obligatoire|exclusivement)|\bsur\s+site\s+uniquement", re.I)
_ONSITE_WORD = re.compile(r"\bon[- ]?site\b|\bsur\s+site\b|\bin[- ]office\b|\bprésentiel\b|\boffice[- ]based\b", re.I)
_HYBRID_WORD = re.compile(r"\bhybrid(?!\s+(?:cloud|app|apps|mobile|application|applications|search|model|models|ai|"
                          r"framework|integration|solutions?))|\bhybride\b", re.I)
_OFFICE_DAYS = re.compile(
    r"\b([1-5])\s*(?:days?|jours?|j)\s*(?:per\s+week|a\s+week|/\s*week|each\s+week|weekly|par\s+semaine|/\s*sem)?\s*"
    r"(?:in|at|on|au|en|from)\s+(?:the\s+|our\s+|le\s+)?(?:office|on[- ]?site|bureau|présentiel|site)\b|"
    r"\b(?:office|on[- ]?site|bureau)\s+(?:for\s+)?([1-5])\s*(?:days?|jours?)", re.I)

# ---- restrictions -------------------------------------------------------------------------------
_RESIDENCY_ONLY = re.compile(
    rf"(?<![A-Za-z0-9])({_REGION})(?:[- ]based)?(?:\s+(?:residents?|citizens?|nationals?|candidates?|"
    rf"applicants?|talent|workers|only))*\s*\bonly\b|"
    rf"\bonly\s+(?:open|available)\s+to\s+(?:candidates?\s+|applicants?\s+)?(?:(?:residing|living|based|located)\s+in|"
    rf"residents?\s+of|citizens?\s+of)\s+(?:the\s+)?({_REGION})|"
    rf"(?<![A-Za-z0-9])({_REGION})\s+(?:residents?|citizens?|nationals?)(?![A-Za-z0-9])", re.I)
_MUST_RESIDE = re.compile(
    rf"\b(?:must|need\s+to|have\s+to|required\s+to|should)\s+(?:currently\s+)?(?:be\s+)?"
    rf"(?:(?:located|based|living|residing|resident|reside|live|working)\s+(?:and\s+\w+\s+)?(?:in|within)|"
    rf"(?:a\s+)?(?:resident|citizen)\s+of)\s+(?:the\s+)?({_REGION})(?![A-Za-z0-9])", re.I)
_REMOTE_REGION = re.compile(
    rf"\bremote\s*[-–—,:/(]\s*(?:based\s+in\s+|within\s+|in\s+)?(?:the\s+)?({_REGION})(?![A-Za-z0-9])|"
    rf"\bremote\s+(?:position|role|job|work)?\s*(?:within|in|from)\s+(?:the\s+)?({_REGION})(?![A-Za-z0-9])", re.I)
_WORK_AUTH = re.compile(
    rf"(?:authori[sz]ed|eligible|permitted|legally\s+entitled|legal\s+right|right)\s+to\s+work\s+(?:legally\s+)?in\s+"
    rf"(?:the\s+)?({_REGION})(?![A-Za-z0-9])|"
    rf"\b(?:work\s+(?:authori[sz]ation|permit)|right\s+to\s+work|work\s+visa)\s+(?:in|for)\s+(?:the\s+)?({_REGION})"
    rf"(?![A-Za-z0-9])|"
    r"\b(?:valid|current)\s+work\s+(?:permit|authori[sz]ation|visa)\b|\bsecurity\s+clearance\b|\bclearance\s+required\b",
    re.I)
_NO_SPONSOR = re.compile(
    r"\bno\s+(?:visa|work[- ]permit|immigration)(?:\s+(?:sponsorship|support))?\b|\bno\s+sponsorship\b|"
    r"\b(?:do(?:es)?\s+not|don'?t|doesn'?t|cannot|can'?t|won'?t|will\s+not|unable\s+to|not\s+able\s+to|"
    r"not\s+willing\s+to)\s+(?:offer\s+|provide\s+)?(?:visa\s+|immigration\s+|work\s+permit\s+)?sponsor\w*|"
    r"\bsponsorship\s+(?:is\s+)?(?:not\s+(?:available|provided|offered|possible)|unavailable)|"
    r"\bwithout\s+(?:visa\s+)?sponsorship\b", re.I)
_SPONSOR_OFFERED = re.compile(
    r"\b(?:visa|relocation)\s+(?:sponsorship|support|assistance|package)\s+(?:is\s+)?(?:available|provided|offered)|"
    r"\bwe\s+(?:sponsor|offer\s+(?:visa|relocation))|\brelocation\s+(?:assistance|package|support|bonus)\b|"
    r"\bvisa\s+sponsorship\s+available", re.I)

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?;])\s+|[\r\n]+")


@dataclass
class Restriction:
    kind: str  # residency | work_authorization | no_sponsorship | security_clearance
    region: str | None
    evidence: str


@dataclass
class GeoSignals:
    work_mode: str = "unknown"  # remote | hybrid | onsite | unknown
    remote_negated: bool = False
    location_text: str = ""
    place_kind: str = "none"  # global | compatible | morocco | foreign | named | none
    moroccan_city: str | None = None
    place_label: str = ""
    restrictions: list[Restriction] = field(default_factory=list)
    sponsorship_offered: bool = False
    evidence: list[str] = field(default_factory=list)  # short quotes explaining the mode

    @property
    def geography(self) -> str:
        """Legacy 5-value classification used by `JobRequirements.geography`."""
        if any(r.kind == "residency" for r in self.restrictions):
            return "restricted"
        return {"global": "global", "compatible": "compatible", "morocco": "compatible", "foreign": "restricted",
                "named": "local", "none": "unknown"}[self.place_kind]


def _fold(text: str) -> str:
    return (text.lower().replace("é", "e").replace("è", "e").replace("â", "a").replace("ê", "e"))


def _snippet(sentence: str) -> str:
    s = " ".join(sentence.split())
    return s if len(s) <= 140 else s[:137] + "..."


def find_moroccan_city(text: str, *, strict: bool) -> str | None:
    """A Moroccan city named in `text`. `strict` drops names that are also common words (Sale, Casa...)
    unless Morocco itself is mentioned."""
    folded = _fold(text)
    morocco = bool(re.search(r"\bmorocco\b|\bmaroc\b", folded))
    for city in MOROCCAN_CITIES:
        f = _fold(city)
        if re.search(rf"(?<![a-z]){re.escape(f)}(?![a-z])", folded):
            if city in _AMBIGUOUS_CITIES and strict and not morocco:
                continue
            return city
    return None


_MODE_WORDS = re.compile(r"\b(?:remote(?:ly)?|hybrid|hybride|on[- ]?site|onsite|télétravail|full[- ]time|office)\b", re.I)
_PURE_GLOBAL = re.compile(r"worldwide|world[- ]wide|anywhere|\bglobal(?:ly)?\b", re.I)
_EXCLUSION = re.compile(r"\b(?:only|excluding|except|exclude[sd]?|not|outside)\b", re.I)


def _classify_place(loc: str) -> tuple[str, str | None]:
    """(kind, moroccan city) of the location field."""
    cleaned = re.sub(r"[\s,;:/()\-–—|]+", " ", _MODE_WORDS.sub(" ", loc)).strip()
    if not cleaned:
        return "none", None
    city = find_moroccan_city(loc, strict=False)
    if city:
        return "morocco", city
    if _COMPATIBLE.search(loc):
        return ("morocco" if re.search(r"morocco|maroc", loc, re.I) else "compatible"), None
    if _PURE_GLOBAL.search(loc) and not _EXCLUSION.search(loc):
        return "global", None
    if _FOREIGN.search(loc):
        return "foreign", None
    if _GLOBAL.search(loc):
        return "global", None
    return "named", None


def _sentences(text: str) -> list[str]:
    return [s.strip(" \t•-*–·▪●") for s in _SENTENCE_SPLIT.split(text) if s and s.strip(" \t•-*–·▪●")]


def analyze_geo(*, title: str, location: str | None, description: str | None, source: str = "") -> GeoSignals:
    loc = (location or "").strip()
    desc = description or ""
    sig = GeoSignals(location_text=loc)
    sig.place_kind, sig.moroccan_city = _classify_place(loc)
    sig.place_label = loc

    sentences = [*_sentences(f"{title}. {loc}"), *_sentences(desc)]
    remote_pos: list[str] = []
    negated: list[str] = []
    onsite_only: list[str] = []
    onsite_word: list[str] = []
    hybrid: list[str] = []
    office_days: list[tuple[int, str]] = []

    for s in sentences:
        neg = _REMOTE_NEGATED.search(s)
        if neg:
            negated.append(_snippet(s))
        elif _REMOTE_WORD.search(s):
            remote_pos.append(_snippet(s))
        if _ONSITE_ONLY.search(s):
            onsite_only.append(_snippet(s))
        elif _ONSITE_WORD.search(s):
            onsite_word.append(_snippet(s))
        if _HYBRID_WORD.search(s) and not neg:
            hybrid.append(_snippet(s))
        for m in _OFFICE_DAYS.finditer(s):
            office_days.append((int(m.group(1) or m.group(2)), _snippet(s)))

    explicit_onsite = bool(negated or onsite_only or any(n >= 5 for n, _ in office_days))
    partial_office = [e for n, e in office_days if n < 5]
    if explicit_onsite and not (hybrid or partial_office):
        sig.work_mode = "onsite"
        sig.remote_negated = bool(negated)
        sig.evidence = (negated or onsite_only or [e for n, e in office_days if n >= 5])[:2]
    elif hybrid or partial_office:
        sig.work_mode = "hybrid"
        sig.evidence = (hybrid or partial_office)[:2]
    elif remote_pos:
        sig.work_mode = "remote"
        sig.evidence = remote_pos[:2]
    elif onsite_word:
        sig.work_mode = "onsite"
        sig.evidence = onsite_word[:2]
    elif source == "remotive":
        sig.work_mode = "remote"  # the whole board is remote
        sig.evidence = ["posting comes from a remote-only job board"]

    # Place hints in the text when the location field says nothing usable.
    if sig.place_kind in ("none", "named") and desc:
        for s in sentences[1:]:
            if not (_HYBRID_WORD.search(s) or _ONSITE_WORD.search(s) or _REMOTE_WORD.search(s)
                    or re.search(r"\b(?:based|located|office|headquartered)\b", s, re.I)):
                continue
            city = find_moroccan_city(s, strict=True)
            if city:
                sig.place_kind, sig.moroccan_city, sig.place_label = "morocco", city, city
                break
            if _FOREIGN.search(s) and sig.place_kind == "none":
                sig.place_kind, sig.place_label = "foreign", _FOREIGN.search(s).group(0)  # type: ignore[union-attr]
                break

    # Restrictions, from the full text.
    seen: set[tuple[str, str | None]] = set()

    def add(kind: str, region: str | None, sentence: str) -> None:
        key = (kind, (region or "").lower() or None)
        if key not in seen:
            seen.add(key)
            sig.restrictions.append(Restriction(kind, region, _snippet(sentence)))

    for s in sentences:
        for rx in (_RESIDENCY_ONLY, _MUST_RESIDE, _REMOTE_REGION):
            for m in rx.finditer(s):
                region = next((g for g in m.groups() if g), None)
                if region and not _COMPATIBLE.search(s):
                    add("residency", region.strip(), s)
        for m in _WORK_AUTH.finditer(s):
            region = next((g for g in m.groups() if g), None)
            kind = "security_clearance" if re.search("clearance", m.group(0), re.I) else "work_authorization"
            add(kind, region.strip() if region else None, s)
        if _NO_SPONSOR.search(s):
            add("no_sponsorship", None, s)
        if _SPONSOR_OFFERED.search(s) and not _NO_SPONSOR.search(s):
            sig.sponsorship_offered = True

    # A remote job whose location field is a foreign region is restricted to that region.
    if sig.work_mode == "remote" and sig.place_kind == "foreign":
        m = _REGION_RE.search(loc) or _FOREIGN.search(loc)
        add("residency", m.group(0) if m else loc, f"Location: {loc}")
    return sig


@dataclass
class GeoAssessment:
    status: EligibilityStatus
    ratio: float | None  # location dimension, 0..1 (None = nothing to evaluate)
    notes: list[str]
    reasons: list[str] = field(default_factory=list)  # why ineligible / unknown
    to_verify: list[str] = field(default_factory=list)


def assess_geo(sig: GeoSignals, prefs: WorkPreferences) -> GeoAssessment:
    """Eligibility of the posting for the documented profile + location dimension ratio."""
    modes = set(prefs.work_modes)
    home = set(prefs.home_locations)
    home_city = next((h for h in home if h in HOME_AREA), None)
    home_area = HOME_AREA.get(home_city or "", frozenset(home))
    remote_ok = "remote" in modes
    hybrid_ok = "hybrid" in modes
    onsite_ok = "onsite" in modes
    where = sig.place_label or sig.location_text or "the stated location"
    base_label = f"profile is based in {(prefs.home_locations or ['an unspecified place'])[0].title()}"

    foreign_res = [r for r in sig.restrictions if r.kind == "residency"]
    auth = [r for r in sig.restrictions if r.kind in ("work_authorization", "security_clearance")]
    nosponsor = [r for r in sig.restrictions if r.kind == "no_sponsorship"]
    mode = sig.work_mode

    def inel(reason: str, *extra: str) -> GeoAssessment:
        return GeoAssessment(EligibilityStatus.INELIGIBLE, 0.0, [reason], [reason, *extra])

    # 1. explicit residency restriction to a place the profile is not in.
    if foreign_res:
        r = foreign_res[0]
        region = (r.region or "a foreign region").upper() if len(r.region or "") <= 3 else (r.region or "a foreign region")
        extra = [f"{x.kind.replace('_', ' ')}: {x.evidence}" for x in [*auth, *nosponsor]]
        return inel(f"Restricted to candidates located in/resident of {region} ({base_label}; no such "
                    f"residency is documented). \"{r.evidence}\"", *extra)

    foreign_place = sig.place_kind == "foreign"
    # 2. physical presence abroad (on-site / hybrid) contradicts "hybrid Morocco or international remote".
    if mode in ("onsite", "hybrid") and foreign_place:
        label = where
        if sig.sponsorship_offered:
            note = f"{mode} role in {label}, but relocation/visa support is mentioned: relocation is not documented in the profile"
            return GeoAssessment(EligibilityStatus.UNKNOWN, 0.2, [note], [note],
                                 [f"Confirm willingness/ability to relocate to {label} and the visa terms."])
        why = (f"{'On-site only' if mode == 'onsite' else 'Hybrid'} role in {label}: the profile only states "
               f"hybrid work in Morocco or remote work internationally ({base_label}).")
        extra = [f"{x.kind.replace('_', ' ')}: {x.evidence}" for x in [*auth, *nosponsor]]
        if sig.remote_negated:
            extra.append("Remote work is explicitly excluded by the posting.")
        return inel(why, *extra)

    # 3. a foreign work authorisation is required, but nothing contradicts the profile outright.
    if auth or (nosponsor and foreign_place):
        verify = []
        for r in auth:
            verify.append(("Work authorisation" if r.kind == "work_authorization" else "Security clearance")
                          + (f" for {r.region.upper() if len(r.region) <= 3 else r.region}" if r.region else "")
                          + " is required and is not documented in the profile.")
        if nosponsor:
            verify.append("The employer does not sponsor visas.")
        note = "Work authorisation to verify: " + " ".join(verify)
        ratio = 0.4 if mode == "remote" else 0.2
        return GeoAssessment(EligibilityStatus.UNKNOWN, ratio, [note], [note], verify)

    # 4. foreign place for a *remote* job already became a residency restriction (handled above);
    #    remote everywhere / compatible regions:
    if mode == "remote" or (mode == "unknown" and sig.place_kind in ("global", "compatible")):
        if sig.place_kind in ("global", "compatible", "morocco"):
            r = 1.0 if remote_ok else 0.5
            return GeoAssessment(EligibilityStatus.ELIGIBLE, r,
                                 [f"remote, compatible geography ({where})" if remote_ok
                                  else "remote, but remote work is not among stated preferences"])
        if sig.place_kind == "named":
            return GeoAssessment(EligibilityStatus.UNKNOWN, 0.4,
                                 [f"remote but tied to a named place ({where})"],
                                 [f"Remote role tied to {where}: geography could not be classified."],
                                 [f"Check whether candidates located in Morocco are accepted ({where})."])
        return GeoAssessment(EligibilityStatus.ELIGIBLE, 0.8 if remote_ok else 0.3,
                             ["remote with no stated geographic restriction"])

    # 5. hybrid / on-site in Morocco.
    if sig.place_kind == "morocco":
        city = sig.moroccan_city or "Morocco"
        in_home = bool(sig.moroccan_city and sig.moroccan_city in home_area) or (
            sig.moroccan_city is None and bool(home & {"morocco", "maroc"}))
        if mode == "hybrid":
            r = 1.0 if in_home else 0.85
            area = "home area" if in_home else "another Moroccan city"
            return GeoAssessment(EligibilityStatus.ELIGIBLE, r if hybrid_ok else r * 0.6,
                                 [f"hybrid in Morocco ({city.title()}): {area}, matches the hybrid-Morocco preference"])
        if mode == "onsite":
            r = 0.6 if in_home else 0.5
            return GeoAssessment(EligibilityStatus.ELIGIBLE, r if not onsite_ok else 1.0,
                                 [f"on-site in Morocco ({city.title()}); the profile states a hybrid/remote preference"])
        r = 0.8 if in_home else 0.7
        return GeoAssessment(EligibilityStatus.ELIGIBLE, r,
                             [f"located in Morocco ({city.title()}); work mode not stated"])

    if mode == "unknown" and foreign_place:
        note = f"location is {where} and the work mode is not stated"
        return GeoAssessment(EligibilityStatus.UNKNOWN, 0.1, [note], [note],
                             [f"Check whether the role is remote; otherwise it requires presence in {where}."])
    if mode in ("onsite", "hybrid") and sig.place_kind == "named":
        note = f"{mode} at a place that cannot be classified ({where})"
        return GeoAssessment(EligibilityStatus.UNKNOWN, 0.0, [note], [note],
                             [f"Confirm that {where} is in Morocco or that the role can be done remotely."])
    if sig.place_kind == "named":
        return GeoAssessment(EligibilityStatus.UNKNOWN, 0.3, [f"unclassified location ({where})"],
                             [f"Unclassified location ({where})."], [f"Confirm where the role is based ({where})."])
    return GeoAssessment(EligibilityStatus.UNKNOWN, None, ["no location or work-mode information in the posting"],
                         ["No location or work-mode information."], ["Ask where the role is based and whether it is remote."])
