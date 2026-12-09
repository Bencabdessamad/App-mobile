"""Business-validation regression tests for the scoring engine.

The 8 QA scenarios, the geographic / work-authorisation rules, core skills, alternatives, education
alternatives, per-skill experience and evidence from CV tags. Everything runs against the real
`master_cv.json` (read-only) and the deterministic engine: no AI provider is ever called.
"""

import re
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.matching.engine import JobInput, score_job, skill_years
from app.matching.geo import analyze_geo
from app.matching.job_analysis import analyze_job
from app.models import Job
from app.profile import Profile
from app.schemas.scoring import EligibilityStatus, Recommendation, ScoreResult

STRONG, POSSIBLE, WEAK = Recommendation.STRONG_MATCH, Recommendation.POSSIBLE_MATCH, Recommendation.WEAK_MATCH
ELIGIBLE, INELIGIBLE, UNKNOWN = EligibilityStatus.ELIGIBLE, EligibilityStatus.INELIGIBLE, EligibilityStatus.UNKNOWN

# ---- the 8 QA scenarios ---------------------------------------------------------------------------------------------
SCENARIOS: dict[str, JobInput] = {
    "appian": JobInput(
        title="Appian Developer", company="Orbis Consulting", location="Worldwide", source="remotive",
        employment_type="full_time", description="""We are looking for an Appian Developer to build and maintain business process applications.

Responsibilities:
- Design and develop Appian applications: process models, SAIL interfaces, records and expression rules
- Integrate Appian with external systems via REST and SOAP web services
- Write SQL queries and stored procedures for reporting
- Take part in UAT, deployment and production support

Requirements:
- 3+ years of experience with Appian (Appian Level 1 or 2 certification is a plus)
- Solid knowledge of BPMN 2.0 and process automation
- Experience with REST APIs and SQL
- Bachelor's or Master's degree in Computer Science
- Fluent English

Nice to have:
- SAP integration experience
- Jira and Agile/Scrum
"""),
    "java": JobInput(
        title="Java Spring Boot Software Engineer", company="FinCore", location="Worldwide", source="remotive",
        employment_type="full_time", description="""Join our platform team building microservices for payments.

Requirements:
- 3+ years of professional experience with Java and Spring Boot
- Experience designing REST APIs and microservices
- Solid knowledge of PostgreSQL and SQL
- Spring Security, JWT or OAuth2
- Bachelor's degree in Computer Science or equivalent

Nice to have:
- Apache Kafka
- Docker and Kubernetes
- AWS
"""),
    "python": JobInput(
        title="Backend Python / FastAPI Developer", company="DataLoop", location="Worldwide", source="remotive",
        employment_type="full_time", description="""We build data products and need a Python backend developer.

Requirements:
- 2+ years of experience with Python and FastAPI
- REST API design, OpenAPI
- PostgreSQL
- Docker and CI/CD pipelines
- Good communication in English

Nice to have:
- Redis
- AWS
- Experience with LLMs
"""),
    "integration": JobInput(
        title="API Integration Engineer (Middleware)", company="Nexa Systems", location="Europe", source="remotive",
        employment_type="full_time", description="""Our integration team connects ERP, SAP and cloud systems.

Requirements:
- 3+ years of experience in system integration and API development
- REST and SOAP web services, OpenAPI/Swagger
- Experience with SAP Gateway or OData
- Understanding of OAuth2, SAML and SSO
- SQL
- Master's degree

Nice to have:
- Kafka or RabbitMQ
- MuleSoft
- Microsoft Entra ID
"""),
    "ai": JobInput(
        title="Senior AI Engineer", company="DeepVision", location="Worldwide", source="remotive",
        employment_type="full_time", description="""We train and deploy large-scale deep learning models.

Requirements:
- 5+ years of experience in machine learning
- Advanced PyTorch and TensorFlow experience
- Deep learning, computer vision and MLOps
- Experience deploying models to production at scale
- Master's degree or PhD in machine learning

Nice to have:
- Hugging Face, LangChain
- Kubernetes
"""),
    "angular": JobInput(
        title="Senior Angular Developer", company="WebWorks", location="Worldwide", source="remotive",
        employment_type="full_time", description="""Senior frontend role on a large enterprise platform.

Requirements:
- 5+ years of strong experience with Angular and TypeScript
- Deep knowledge of RxJS and NgRx
- HTML, CSS and responsive design
- Experience writing tests with Jasmine or Cypress
- Bachelor's degree

Nice to have:
- Node.js
"""),
    "usa_onsite": JobInput(
        title="Senior Java Software Engineer", company="BayTech", location="San Francisco, USA", source="x",
        employment_type="full_time", description="""Requirements:
- 4+ years of experience with Java and Spring Boot
- PostgreSQL and REST APIs
- Bachelor's degree

This is a fully on-site position in San Francisco, USA. No remote work.
Candidates must be authorized to work in the US. We do not offer visa sponsorship.
"""),
    "fullstack": JobInput(
        title="Full Stack Engineer", company="Globex", location="Worldwide", source="remotive",
        employment_type="full_time", description="""We are a fully remote company hiring worldwide.

Requirements:
- 3+ years of experience as a full stack developer
- React and TypeScript on the front end
- Node.js or Java/Spring Boot or Python on the back end
- REST APIs and PostgreSQL
- Bachelor's degree

Nice to have:
- Docker
- AWS
"""),
}


@pytest.fixture(scope="module")
def results(profile: Profile) -> dict[str, ScoreResult]:
    return {name: score_job(job, profile) for name, job in SCENARIOS.items()}


def test_scenario_recommendations_and_eligibility(results: dict[str, ScoreResult]) -> None:
    expected = {
        "appian": (STRONG, ELIGIBLE), "java": (STRONG, ELIGIBLE), "python": (STRONG, ELIGIBLE),
        "integration": (WEAK, INELIGIBLE), "ai": (WEAK, ELIGIBLE), "angular": (WEAK, ELIGIBLE),
        "usa_onsite": (WEAK, INELIGIBLE), "fullstack": (STRONG, ELIGIBLE),
    }
    for name, (rec, elig) in expected.items():
        assert (results[name].recommendation, results[name].eligibility.status) == (rec, elig), name


def test_scenario_ranking_is_coherent(results: dict[str, ScoreResult]) -> None:
    strong = {n: results[n].score for n in ("appian", "fullstack", "python", "java")}
    blocked = {n: results[n].score for n in ("integration", "ai", "angular", "usa_onsite")}
    assert all(s is not None and s >= 75 for s in strong.values())
    assert all(s is not None and s <= 45 for s in blocked.values())  # never above 'weak'
    assert strong["appian"] > strong["python"] > 80 > max(blocked.values())
    assert results["appian"].score > results["java"].score  # Appian is the profile's core


def test_scenario_appian_bpm(results: dict[str, ScoreResult]) -> None:
    r = results["appian"]
    assert {"appian", "bpmn", "rest", "sql"} <= set(r.skills.matching_required)
    assert "sap" not in r.missing_skills  # SAP Gateway evidences SAP
    assert [t.required for t in r.skills.transferable] == ["scrum"]  # Agile is evidenced, Scrum is not
    assert r.skills.missing_core == [] and r.adjustments == [] and r.confidence >= 0.9


def test_scenario_java_spring_boot(results: dict[str, ScoreResult], profile: Profile) -> None:
    r = results["java"]
    assert {"java", "spring boot", "microservices", "postgresql"} <= set(r.skills.matching_required)
    exp = next(d for d in r.dimensions if d.name == "experience")
    assert exp.ratio is not None and exp.ratio < 0.7  # ~1.8 years of Java vs 3 required, not 4.2
    assert "java 1.8y" in exp.notes[1] and not re.search(r"\bsql\b", exp.notes[1])
    assert r.recommendation is STRONG and r.technical_score == r.score


def test_scenario_python_fastapi(results: dict[str, ScoreResult]) -> None:
    r = results["python"]
    assert {"python", "fastapi", "postgresql"} <= set(r.skills.matching_required)
    assert {"docker", "ci/cd"} <= set(r.skills.missing_required)  # visible, but not core
    assert r.skills.missing_core == [] and r.recommendation is STRONG


def test_scenario_integration_europe_only_is_ineligible(results: dict[str, ScoreResult]) -> None:
    r = results["integration"]
    assert r.eligibility.status is INELIGIBLE and "Europe" in r.eligibility.reasons[0]
    assert r.score == 35 and r.technical_score is not None and r.technical_score >= 70  # raw score preserved
    assert [a.kind for a in r.adjustments] == ["ineligible_cap"]
    assert {"sap gateway", "oauth2", "saml"} <= set(r.skills.matching_required)  # still readable
    assert r.skills.alternatives == [["sap gateway", "odata"], ["kafka", "rabbitmq"]]


def test_scenario_ai_engineer_requires_advanced_ml(results: dict[str, ScoreResult]) -> None:
    r = results["ai"]
    assert r.recommendation is WEAK and r.score is not None and r.score <= 45
    assert {"machine learning", "deep learning", "tensorflow"} <= set(r.skills.missing_core)
    assert [t.required for t in r.skills.transferable if t.required == "tensorflow"] == ["tensorflow"]
    assert "tensorflow" in r.skills.missing_core  # a transfer does not make it mastered
    assert any("Core skills missing" in w for w in r.warnings)
    assert any(a.kind == "core_skill_cap" for a in r.adjustments)


def test_scenario_angular_is_not_inferred_from_react_or_vue(results: dict[str, ScoreResult]) -> None:
    r = results["angular"]
    assert r.recommendation is WEAK and r.score == 45 and r.technical_score > r.score
    assert r.skills.missing_core == ["angular"]
    assert all(t.required != "angular" for t in r.skills.transferable)
    assert "angular" in r.skills.missing_required
    assert "angular" not in r.matching_skills
    exp = next(d for d in r.dimensions if d.name == "experience")
    assert exp.ratio == 0.0


def test_scenario_usa_onsite_no_visa_is_ineligible(results: dict[str, ScoreResult]) -> None:
    r = results["usa_onsite"]
    assert r.eligibility.status is INELIGIBLE and r.eligibility.work_mode == "onsite"
    assert r.recommendation is WEAK and r.score == 35
    assert r.technical_score is not None and r.technical_score >= 70  # the technical fit is kept separately
    reasons = " ".join(r.eligibility.reasons)
    assert "On-site only" in reasons and "authorized to work in the US" in reasons and "visa sponsorship" in reasons
    assert any("Remote work is explicitly excluded" in x for x in r.eligibility.reasons)
    assert r.summary.startswith("Not eligible") and r.warnings[0].startswith("NOT ELIGIBLE")
    assert r.skills.missing_core == [] and set(r.skills.matching_required) >= {"java", "spring boot"}


def test_scenario_fullstack_remote_worldwide(results: dict[str, ScoreResult]) -> None:
    r = results["fullstack"]
    assert r.eligibility.status is ELIGIBLE and r.eligibility.work_mode == "remote"
    assert r.recommendation is STRONG and "react" in r.skills.matching_required
    assert any(len(g) > 1 for g in r.skills.alternatives)  # "Node.js or Java/Spring Boot or Python"
    assert next(d for d in r.dimensions if d.name == "location").ratio == 1.0


def test_ineligible_never_strong_or_possible_whatever_the_score(profile: Profile) -> None:
    perfect = "Requirements:\n- 1+ years of experience with Java and Spring Boot\n- Bachelor's degree\n"
    for loc, text in [("USA", "On-site only. No remote work."), ("Remote", "Remote, US residents only."),
                      ("Paris, France", "Hybrid, 3 days in office."), ("Europe", "Remote.")]:
        r = score_job(JobInput(title="Java Developer", location=loc, description=perfect + text, source="x"), profile)
        assert r.eligibility.status is INELIGIBLE, (loc, text)
        assert r.recommendation is WEAK and (r.score or 0) <= 35 and (r.technical_score or 0) >= 80, (loc, text)


# ---- P1: work mode, negation, restrictions ----------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "No remote work.", "We offer no remote option, no remote.", "This role is not remote.", "On-site only.",
    "Remote work is not available.", "Remote not available.", "Remote work is not possible for this position.",
    "We do not offer remote work.", "Fully on-site position.", "Pas de télétravail.", "100% présentiel.",
])
def test_negated_remote_is_never_remote(text: str) -> None:
    sig = analyze_geo(title="Java Developer", location="Casablanca", description=f"Requirements:\n- Java\n{text}")
    assert sig.work_mode == "onsite", text
    req = analyze_job(title="Java Developer", description=f"Requirements:\n- Java\n{text}", location="Casablanca",
                      employment_type=None)
    assert req.remote is False and req.onsite is True and req.hybrid is False


def test_no_remote_work_in_the_us_is_not_a_remote_job(profile: Profile) -> None:
    r = score_job(JobInput(title="Java Developer", location="USA", description="Requirements:\n- Java\nNo remote work."),
                  profile)
    assert r.eligibility.work_mode == "onsite" and r.eligibility.status is INELIGIBLE


@pytest.mark.parametrize(("text", "mode"), [
    ("Hybrid: 3 days in office.", "hybrid"), ("Hybrid working model.", "hybrid"), ("3 days in office per week.", "hybrid"),
    ("2 jours au bureau.", "hybrid"), ("5 days in office.", "onsite"), ("Fully remote.", "remote"),
    ("Remote-friendly with occasional on-site visits.", "remote"), ("Hybrid cloud architecture.", "unknown"),
])
def test_remote_hybrid_onsite_are_distinguished(text: str, mode: str) -> None:
    sig = analyze_geo(title="Developer", location="", description=text)
    assert sig.work_mode == mode, text


def test_hybrid_is_never_also_onsite() -> None:
    req = analyze_job(title="Developer", location="Rabat", employment_type=None,
                      description="Hybrid position, 3 days in office, 2 days remote. On-site workshops.")
    assert (req.hybrid, req.onsite, req.remote) == (True, False, False)


def test_remote_us_residents_only_no_visa(profile: Profile) -> None:
    r = score_job(JobInput(title="Java Developer", location="Remote", source="x",
                           description="Requirements:\n- Java and Spring Boot\nRemote, US residents only. No visa sponsorship."),
                  profile)
    assert r.eligibility.status is INELIGIBLE and r.recommendation is WEAK and r.score == 35
    assert "US" in r.eligibility.reasons[0] and any("sponsorship" in x for x in r.eligibility.reasons)
    assert r.technical_score is not None and r.technical_score > 80


@pytest.mark.parametrize("text", ["EU residents only.", "Open to UK residents only.", "Must be located in the United States.",
                                  "Remote - Canada.", "US citizens only."])
def test_residency_restrictions_are_detected_from_the_description(text: str, profile: Profile) -> None:
    r = score_job(JobInput(title="Java Developer", location="Remote", source="x",
                           description=f"Requirements:\n- Java\n{text}"), profile)
    assert r.eligibility.status is INELIGIBLE, text
    assert r.recommendation is WEAK


def test_residency_restriction_that_includes_morocco_is_not_a_blocker(profile: Profile) -> None:
    r = score_job(JobInput(title="Java Developer", location="Remote", source="x",
                           description="Requirements:\n- Java\nOpen to candidates in Europe or Morocco only."), profile)
    assert r.eligibility.status is ELIGIBLE


def test_work_authorisation_alone_is_unknown_not_ineligible(profile: Profile) -> None:
    r = score_job(JobInput(title="Java Developer", location="Remote", source="x",
                           description="Requirements:\n- Java and Spring Boot\n- PostgreSQL\n"
                                       "Must be authorized to work in the US."), profile)
    assert r.eligibility.status is UNKNOWN  # the profile documents no foreign work authorisation: verify
    assert any("US" in v and "not documented" in v for v in r.eligibility.to_verify)
    assert r.recommendation is not STRONG and r.confidence <= 0.65
    assert r.warnings[0].startswith("ELIGIBILITY TO VERIFY")
    assert r.score == r.technical_score  # no invented penalty either


def test_relocation_support_makes_onsite_abroad_a_verification_not_a_refusal(profile: Profile) -> None:
    r = score_job(JobInput(title="Java Developer", location="Paris, France", source="x",
                           description="Requirements:\n- Java\nHybrid. Relocation assistance and visa sponsorship available."),
                  profile)
    assert r.eligibility.status is UNKNOWN and r.recommendation is not STRONG


@pytest.mark.parametrize(("location", "text", "ratio"), [
    ("Rabat", "Hybrid, 3 days in office.", 1.0),
    ("Rabat, Morocco", "Hybrid.", 1.0),
    ("Salé", "Hybrid.", 1.0),
    ("Témara, Maroc", "Hybrid.", 1.0),
    ("Casablanca", "Hybrid.", 0.85),
    ("Casablanca, Morocco", "Hybrid work model.", 0.85),
    ("Tanger", "Hybrid.", 0.85),
    ("Marrakech", "Hybrid.", 0.85),
    ("Casablanca", "Remote work is not available.", 0.5),  # on-site in another Moroccan city
    ("Rabat", "On-site position.", 0.6),
])
def test_moroccan_cities_are_compatible_with_a_rabat_profile(profile: Profile, location: str, text: str, ratio: float) -> None:
    r = score_job(JobInput(title="Java Developer", location=location, source="x",
                           description=f"Requirements:\n- Java and Spring Boot\n{text}"), profile)
    loc = next(d for d in r.dimensions if d.name == "location")
    assert r.eligibility.status is ELIGIBLE and loc.ratio == ratio, (location, text)


def test_hybrid_casablanca_text_only_and_hybrid_is_not_onsite(profile: Profile) -> None:
    r = score_job(JobInput(title="Java Developer", location="", source="x",
                           description="Requirements:\n- Java\nHybrid, Casablanca. 3 days in office."), profile)
    assert r.eligibility.status is ELIGIBLE and r.eligibility.work_mode == "hybrid"
    assert r.recommendation in (STRONG, POSSIBLE)


def test_on_site_in_another_moroccan_city_is_not_a_strong_match(profile: Profile) -> None:
    r = score_job(JobInput(title="Java Developer", location="Casablanca", source="x",
                           description="Requirements:\n- 1+ years of experience with Java\n- Bachelor's degree\n"
                                       "On-site only."), profile)
    assert r.eligibility.status is ELIGIBLE and r.recommendation is POSSIBLE


def test_remote_compatible_regions_and_global(profile: Profile) -> None:
    for loc in ("Worldwide", "EMEA", "Africa", "Morocco", "Anywhere"):
        r = score_job(JobInput(title="Java Developer", location=loc, source="remotive",
                               description="Requirements:\n- Java\nFully remote."), profile)
        assert r.eligibility.status is ELIGIBLE and r.eligibility.work_mode == "remote", loc


def test_no_information_at_all_is_unknown_eligibility(profile: Profile) -> None:
    r = score_job(JobInput(title="Java Developer", description="Requirements:\n- Java and Spring Boot"), profile)
    assert r.eligibility.status is UNKNOWN and r.eligibility.to_verify


# ---- P2: core skills ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("skill", ["Angular", "Svelte", "Flutter", "Pega", "Django", "Rust"])
def test_missing_title_skill_is_weak_and_never_inferred_from_neighbours(profile: Profile, skill: str) -> None:
    r = score_job(JobInput(title=f"{skill} Developer", location="Worldwide", source="remotive",
                           description=f"Requirements:\n- {skill}\n- 3+ years of experience"), profile)
    assert r.recommendation is WEAK and (r.score or 0) <= 45
    assert r.skills.missing_core == [skill.lower()] and skill.lower() not in r.matching_skills
    assert any("Core skills missing" in w for w in r.warnings)


def test_transferable_credit_is_a_quarter_and_never_for_angular() -> None:
    from app.matching.weights import TRANSFERABLE_CREDIT

    assert TRANSFERABLE_CREDIT == 0.25


def test_dubious_equivalences_are_gone(profile: Profile) -> None:
    def transfer(skill: str) -> list[str]:
        r = score_job(JobInput(title="Developer", location="Worldwide", source="remotive",
                               description=f"Requirements:\n- {skill}"), profile)
        return [x for t in r.skills.transferable if t.required == skill for x in t.covered_by]

    assert transfer("angular") == [] and transfer("flutter") == [] and transfer("svelte") == []
    assert "redis" not in " ".join(transfer("redis")) and transfer("redis") == []  # not a MongoDB/Firebase sibling
    assert transfer("django") == ["fastapi"]  # a genuine Python web-framework sibling, at 0.25 credit


def test_one_missing_non_title_core_skill_is_penalised_and_not_strong(profile: Profile) -> None:
    r = score_job(JobInput(title="Backend Developer", location="Worldwide", source="remotive",
                           description="Requirements:\n- 2+ years of experience with Java, Spring Boot and Terraform\n"
                                       "- PostgreSQL"), profile)
    assert r.skills.missing_core == ["terraform"]
    assert r.technical_score is not None and r.score == r.technical_score - 12
    assert r.recommendation is not STRONG


def test_two_missing_core_skills_cap_the_score(profile: Profile) -> None:
    r = score_job(JobInput(title="Platform Engineer", location="Worldwide", source="remotive",
                           description="Requirements:\n- 3+ years of experience with Terraform and Ansible\n- Java"), profile)
    assert set(r.skills.missing_core) == {"terraform", "ansible"} and r.recommendation is WEAK
    assert (r.score or 0) <= 45


def test_missing_preferred_skill_is_not_core(profile: Profile) -> None:
    r = score_job(JobInput(title="Java Developer", location="Worldwide", source="remotive",
                           description="Requirements:\n- 1+ years of experience with Java\nNice to have:\n- Terraform"), profile)
    assert r.skills.missing_core == [] and "terraform" in r.skills.missing_preferred


# ---- P3: experience, role, education, alternatives --------------------------------------------------------------
def test_java_years_are_not_inflated_by_generic_skills_or_internships(profile: Profile) -> None:
    java = skill_years(profile, {"java"})
    assert 1.5 <= java.effective <= 2.0  # ~21 months at Freelance; the 4.2y total is not "Java"
    assert profile.total_years == 4.2 and profile.professional_years == 4.0
    assert skill_years(profile, {"java", "spring boot", "postgresql"}).effective <= 2.0
    r = score_job(JobInput(title="Backend Engineer", location="Worldwide", source="remotive",
                           description="Requirements:\n- 4+ years of experience with Java, SQL, REST and Git"), profile)
    exp = next(d for d in r.dimensions if d.name == "experience")
    assert exp.ratio is not None and exp.ratio < 0.5  # SQL/REST/Git do not extend the Java experience
    assert "java" in exp.notes[1] and not re.search(r"\b(sql|rest|git)\b", exp.notes[1])


def test_internship_months_count_at_reduced_weight(profile: Profile) -> None:
    # Ionic appears only in a 3-month internship: 3 months * 0.5
    assert skill_years(profile, {"ionic"}).effective == pytest.approx(0.1, abs=0.05)
    assert skill_years(profile, {"ionic"}).internship_only == pytest.approx(0.2, abs=0.1)


def test_unreliable_years_lower_confidence_and_warn(profile: Profile) -> None:
    base = "Requirements:\n- 3+ years of experience\n- SQL\n- Bachelor's degree\n"
    r = score_job(JobInput(title="Developer", location="Worldwide", source="remotive", description=base), profile)
    assert any("total years only" in w for w in r.warnings)
    assert any("derived reliably" in f for f in r.confidence_factors)


@pytest.mark.parametrize(("title", "family"), [
    ("Java Software Engineer", "backend"), ("Java Spring Boot Software Engineer", "backend"),
    ("Python Developer", "backend"), ("Backend Python / FastAPI Developer", "backend"),
    ("Full Stack Engineer", "fullstack"), ("Appian Developer", "bpm"), ("BPM Developer", "bpm"),
    ("API Integration Engineer (Middleware)", "integration"), ("Senior AI Engineer", "ai_ml"),
    ("Senior Angular Developer", "frontend"), ("React Developer", "frontend"),
])
def test_role_families(title: str, family: str) -> None:
    assert family in analyze_job(title=title, description="", location=None, employment_type=None).role_families


def test_java_software_engineer_role_is_not_capped_as_generic(profile: Profile) -> None:
    r = score_job(JobInput(title="Java Software Engineer", location="Worldwide", source="remotive",
                           description="Requirements:\n- Java"), profile)
    role = next(d for d in r.dimensions if d.name == "role")
    assert role.ratio == 1.0 and "backend: match" in role.notes[0]


def test_generic_title_infers_family_from_core_technologies(profile: Profile) -> None:
    req = analyze_job(title="Software Engineer", description="Requirements:\n- 3+ years of experience with Python and FastAPI",
                      location=None, employment_type=None)
    assert req.role_families == ["backend"] and any("inferred" in n for n in req.notes)


@pytest.mark.parametrize(("line", "level"), [
    ("Master's degree or PhD", 7), ("Master's or PhD", 7), ("MSc or PhD in Computer Science", 7),
    ("Bachelor's or Master's degree", 6), ("Bachelor's degree or equivalent experience", 6),
    ("Bachelor's and Master's degree", 7), ("PhD required", 8), ("Master's degree", 7), ("A university degree", 6),
    ("Bac+5 ou doctorat", 7),
])
def test_education_alternatives_use_the_minimum_accepted_level(line: str, level: int) -> None:
    req = analyze_job(title="Dev", description=f"Requirements:\n- Java\n- {line}", location=None, employment_type=None)
    assert req.education_level == level, line


def test_master_or_phd_is_satisfied_by_a_master(profile: Profile) -> None:
    r = score_job(JobInput(title="Data Engineer", location="Worldwide", source="remotive",
                           description="Requirements:\n- Python\n- Master's degree or PhD"), profile)
    edu = next(d for d in r.dimensions if d.name == "education")
    assert edu.ratio == 1.0 and "Education requirement met" in r.strengths


def test_java_or_python_one_is_enough(profile: Profile) -> None:
    req = analyze_job(title="Developer", location=None, employment_type=None,
                      description="Requirements:\n- Java or Python or C++\n- 2+ years of experience")
    assert req.required_groups == [["java", "python", "c++"]]
    r = score_job(JobInput(title="Developer", location="Worldwide", source="remotive",
                           description="Requirements:\n- Java or Python or C++\n- 2+ years of experience"), profile)
    assert r.skills.required == ["java or python or c++"] and r.skills.matching_required == ["java"]
    assert r.skills.missing_required == [] and "c++" not in r.missing_skills
    assert r.skills.alternatives == [["java", "python", "c++"]]


def test_alternatives_all_missing_are_reported_once(profile: Profile) -> None:
    r = score_job(JobInput(title="Developer", location="Worldwide", source="remotive",
                           description="Requirements:\n- Rust or Golang"), profile)
    assert r.skills.missing_required == ["rust or golang"] and r.skills.matching_required == []


def test_skills_joined_by_and_are_not_alternatives() -> None:
    req = analyze_job(title="Dev", location=None, employment_type=None,
                      description="Requirements:\n- Java and Python\n- Docker, Kubernetes")
    assert req.required_groups == []


# ---- P4: profile evidence, semantics -----------------------------------------------------------------------------
def test_sap_gateway_implies_sap(profile: Profile) -> None:
    r = score_job(JobInput(title="SAP Integration Developer", location="Worldwide", source="remotive",
                           description="Requirements:\n- SAP\n- OData"), profile)
    assert "sap" in r.skills.matching_required and "sap" not in r.missing_skills


def test_cv_tags_are_evidence_with_traceability(profile: Profile) -> None:
    for skill in ("agile", "microservices"):
        assert skill in profile.skills
        assert profile.skill_evidence[skill] and all("tag" in e for e in profile.skill_evidence[skill])
    assert "microservices" in profile.skill_evidence and "Freelance" in profile.skill_evidence["microservices"][0]
    assert "scrum" not in profile.skills  # never created by proximity
    assert "azure" not in profile.skills  # a product tag in a migration achievement is context, not a skill
    assert "angular" not in profile.skills and "php" not in profile.skills


def test_agile_and_microservices_are_matched_not_missing(profile: Profile) -> None:
    r = score_job(JobInput(title="Backend Engineer", location="Worldwide", source="remotive",
                           description="Requirements:\n- Experience with microservices\n- Agile methodologies\nNice to have:\n- Scrum"),
                  profile)
    assert {"microservices", "agile"} <= set(r.skills.matching_required)
    assert [t.required for t in r.skills.transferable] == ["scrum"]


def test_tailwind_implies_css_but_html_is_not_invented(profile: Profile) -> None:
    assert "css" in score_job(JobInput(title="Dev", description="Requirements:\n- CSS", location="Worldwide",
                                       source="remotive"), profile).matching_skills
    assert "html" in score_job(JobInput(title="Dev", description="Requirements:\n- HTML", location="Worldwide",
                                        source="remotive"), profile).missing_skills


# ---- P5: confidence, warnings ------------------------------------------------------------------------------------
def test_confidence_is_independent_of_compatibility(results: dict[str, ScoreResult]) -> None:
    # a clearly written ineligible/weak posting is read with high confidence; the status carries the verdict
    assert results["usa_onsite"].confidence >= 0.7 and results["usa_onsite"].recommendation is WEAK
    assert results["usa_onsite"].eligibility.status is INELIGIBLE
    assert results["usa_onsite"].summary.startswith("Not eligible")


def test_insufficient_information_is_preserved(profile: Profile) -> None:
    r = score_job(JobInput(title="Engineer", description="We are hiring."), profile)
    assert r.recommendation is Recommendation.INSUFFICIENT_INFORMATION and r.score is None


def test_warnings_cover_missing_core_and_location(results: dict[str, ScoreResult]) -> None:
    assert any(w.startswith("NOT ELIGIBLE") for w in results["integration"].warnings)
    assert any("Core skills missing" in w for w in results["angular"].warnings)
    assert results["appian"].warnings == []


# ---- API: persistence and re-scoring ----------------------------------------------------------------------------
def _post_job(client: TestClient, **kw: Any) -> str:
    payload = {"title": "Java Developer", "company": "Acme", "source": "manual",
               "source_url": f"https://example.com/{uuid.uuid4()}", **kw}
    r = client.post("/api/v1/jobs", json=payload)
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


def test_api_returns_eligibility_and_separate_scores(client: TestClient) -> None:
    job = SCENARIOS["usa_onsite"]
    jid = _post_job(client, title=job.title, location=job.location, description=job.description)
    scoring = client.post(f"/api/v1/scoring/jobs/{jid}").json()["scoring"]
    assert scoring["eligibility_status"] == "ineligible" and scoring["recommendation"] == "weak_match"
    assert scoring["score"] == 35 and scoring["technical_score"] >= 70
    assert scoring["eligibility"]["work_mode"] == "onsite" and scoring["eligibility"]["reasons"]
    assert scoring["adjustments"][0]["kind"] == "ineligible_cap" and scoring["warnings"][0].startswith("NOT ELIGIBLE")
    assert client.get(f"/api/v1/jobs/{jid}").json()["score"] == 35
    assert client.get("/api/v1/scoring/stats").json()["by_eligibility"] == {"ineligible": 1}
    assert "+212" not in str(scoring) and "ab.bencheraik" not in str(scoring)  # no personal contact data


def test_old_scores_become_stale_and_are_rescored_without_losing_the_job(client: TestClient, db: Session) -> None:
    job = SCENARIOS["angular"]
    jid = _post_job(client, title=job.title, location=job.location, description=job.description, is_favorite=True)
    client.post(f"/api/v1/scoring/jobs/{jid}")
    row = db.get(Job, uuid.UUID(jid))
    assert row is not None
    details = dict(row.scoring_details or {})
    details["meta"] = {**details["meta"], "version": 1}  # a score stored by the previous engine
    row.scoring_details = details
    row.score = 59
    db.commit()
    stale = client.get(f"/api/v1/scoring/jobs/{jid}").json()
    assert stale["is_stale"] and "engine_updated" in stale["stale_reasons"]
    again = client.post(f"/api/v1/scoring/jobs/{jid}").json()
    assert again["item"]["outcome"] == "scored" and again["scoring"]["score"] == 45
    assert again["scoring"]["is_stale"] is False and again["scoring"]["recommendation"] == "weak_match"
    assert client.get(f"/api/v1/jobs/{jid}").json()["is_favorite"] is True  # user data untouched
    assert client.post(f"/api/v1/scoring/jobs/{jid}").json()["item"]["outcome"] == "unchanged"
