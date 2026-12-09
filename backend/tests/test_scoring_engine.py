import pytest

from app.matching.engine import JobInput, score_job
from app.matching.job_analysis import analyze_job
from app.matching.skills import find_skills
from app.matching.weights import DEFAULT_WEIGHTS, ScoringWeights
from app.schemas.scoring import Recommendation

JAVA_DESC = """Requirements:
- 2+ years of experience with Java and Spring Boot
- PostgreSQL and REST API skills
- Bachelor's degree
Nice to have:
- Kafka
- Docker is a plus
"""


def job(title: str = "Senior Backend Engineer", description: str | None = JAVA_DESC,
        location: str | None = "Worldwide", **kw: object) -> JobInput:
    return JobInput(title=title, company="Acme", location=location, description=description,
                    source=str(kw.pop("source", "remotive")), **kw)  # type: ignore[arg-type]


def dim(result, name: str):  # type: ignore[no-untyped-def]
    return next(d for d in result.dimensions if d.name == name)


# ---- skill extraction: required vs preferred -------------------------------------------------
def test_required_vs_preferred_extraction() -> None:
    req = analyze_job(title="Backend Engineer", description=JAVA_DESC, location=None, employment_type=None)
    assert set(req.required_skills) == {"java", "spring boot", "postgresql", "rest"}
    assert set(req.preferred_skills) == {"kafka", "docker"}


def test_skill_in_title_is_always_required() -> None:
    req = analyze_job(title="Java Developer", description="Nice to have:\n- Java", location=None, employment_type=None)
    assert req.required_skills == ["java"] and req.preferred_skills == []


def test_company_boilerplate_is_ignored() -> None:
    desc = "About us:\nWe are built on Kubernetes and Go.\nRequirements:\n- Python\nWhat we offer: AWS credits"
    req = analyze_job(title="Dev", description=desc, location=None, employment_type=None)
    assert req.required_skills == ["python"] and req.preferred_skills == []


def test_inline_markers_split_required_and_preferred() -> None:
    desc = "You must know Python.\nExperience with Docker is a plus.\nWe use FastAPI daily."
    req = analyze_job(title="Dev", description=desc, location=None, employment_type=None)
    assert set(req.required_skills) == {"python", "fastapi"} and req.preferred_skills == ["docker"]


def test_skill_detection_respects_word_boundaries() -> None:
    assert set(find_skills("JavaScript and Java")) == {"javascript", "java"}
    assert "java" not in find_skills("javascript only")
    assert "spring" not in find_skills("in the spring we hire") and "spring" in find_skills("Spring Framework")
    assert "react" not in find_skills("a reactive system") and "react" in find_skills("React.")
    assert "rest" not in find_skills("the rest of the team") and "rest" in find_skills("REST and SOAP")
    assert "rest" in find_skills("RESTful services") and "express" not in find_skills("express interest")
    assert "swift" not in find_skills("a swift response") and "swift" in find_skills("iOS (Swift)")


# ---- the score itself --------------------------------------------------------------------------
def test_good_match_scores_high_and_explains_itself(profile) -> None:  # type: ignore[no-untyped-def]
    r = score_job(job(), profile)
    assert r.score is not None and r.score >= 75 and r.recommendation is Recommendation.STRONG_MATCH
    assert {"java", "spring boot", "postgresql", "rest"} <= set(r.matching_skills)
    assert "docker" in r.missing_skills  # preferred, absent from the profile
    assert r.confidence >= 0.5 and r.summary and r.strengths
    assert any("docker" in c.lower() for c in r.concerns) or "docker" in r.missing_skills
    assert [d.name for d in r.dimensions] == ["skills", "experience", "role", "education", "location", "preferences"]


def test_missing_required_skills_lower_the_score(profile) -> None:  # type: ignore[no-untyped-def]
    good = score_job(job(), profile)
    desc = "Requirements:\n- 2+ years of experience with Rust, C++ and Linux\n- Docker and Kubernetes\n- Bachelor's degree"
    bad = score_job(job("Senior Systems Engineer", desc), profile)
    assert bad.score is not None and good.score is not None and bad.score < good.score - 25
    assert {"rust", "c++", "linux", "docker", "kubernetes"} <= set(bad.missing_skills)
    assert bad.recommendation in (Recommendation.WEAK_MATCH, Recommendation.POSSIBLE_MATCH)
    assert any("Missing required skills" in c for c in bad.concerns)


def test_preferred_skills_weigh_less_than_required(profile) -> None:  # type: ignore[no-untyped-def]
    as_required = score_job(job("Backend Engineer", "Requirements:\n- Java\n- Docker\n- Kubernetes"), profile)
    as_preferred = score_job(job("Backend Engineer", "Requirements:\n- Java\nNice to have:\n- Docker\n- Kubernetes"), profile)
    assert dim(as_preferred, "skills").ratio > dim(as_required, "skills").ratio  # type: ignore[operator]


def test_keyword_stuffing_earns_nothing_extra(profile) -> None:  # type: ignore[no-untyped-def]
    once = score_job(job("Engineer", "Requirements:\n- Rust\n- Java"), profile)
    stuffed = score_job(job("Engineer", "Requirements:\n- Rust Rust Rust Rust\n- Java Java Java Java Java"), profile)
    assert dim(once, "skills").ratio == dim(stuffed, "skills").ratio


def test_a_skill_the_profile_lacks_never_counts_as_matching(profile) -> None:  # type: ignore[no-untyped-def]
    r = score_job(job("Engineer", "Requirements:\n- Terraform\n- Ansible\n- Jenkins"), profile)
    assert r.matching_skills == [] and dim(r, "skills").ratio == 0.0


def test_transferable_skills_get_partial_credit_and_are_reported(profile) -> None:  # type: ignore[no-untyped-def]
    # profile has PostgreSQL/MySQL/Oracle (relational family) but not SQL Server
    r = score_job(job("Data Engineer", "Requirements:\n- SQL Server\n- Python"), profile)
    assert [t.required for t in r.skills.transferable] == ["sql server"]
    assert "sql server" not in r.missing_skills
    assert dim(r, "skills").ratio == pytest.approx((1 + 0.25) / 2, abs=0.01)


def test_implied_skills_match(profile) -> None:  # type: ignore[no-untyped-def]
    r = score_job(job("Engineer", "Requirements:\n- Spring Framework\n- JPA"), profile)
    assert set(r.matching_skills) == {"spring", "jpa"}


def test_experience_gap_uses_relevant_years(profile) -> None:  # type: ignore[no-untyped-def]
    short = score_job(job("Engineer", "Requirements:\n- 10+ years of experience with Java"), profile)
    assert dim(short, "experience").ratio < 0.4  # type: ignore[operator]
    assert any("Experience below" in c for c in short.concerns)
    ok = score_job(job("Engineer", "Requirements:\n- 1+ years of experience with Java"), profile)
    assert dim(ok, "experience").ratio == 1.0


def test_experience_not_evaluated_without_requirement(profile) -> None:  # type: ignore[no-untyped-def]
    r = score_job(job("Backend Engineer", "Requirements:\n- Java\n- Spring Boot"), profile)
    assert dim(r, "experience").evaluated is False and dim(r, "experience").points is None


def test_education_requirement(profile) -> None:  # type: ignore[no-untyped-def]
    assert dim(score_job(job(description="Requirements:\n- Java\n- Master's degree"), profile), "education").ratio == 1.0
    assert dim(score_job(job(description="Requirements:\n- Java\n- PhD in computer science"), profile), "education").ratio == 0.5
    assert dim(score_job(job(description="Requirements:\n- Java\n- PhD preferred"), profile), "education").evaluated is False


@pytest.mark.parametrize(
    ("location", "expected_ratio", "geography"),
    [("Worldwide", 1.0, "global"), ("USA Only", 0.0, "restricted"), ("Europe", 0.1, "restricted"),
     ("EMEA", 1.0, "compatible"), ("Rabat, Morocco", 0.8, "compatible"), ("Rabat", 0.8, "compatible"),
     ("Berlin", 0.1, "restricted")],
)
def test_location_compatibility(profile, location: str, expected_ratio: float, geography: str) -> None:  # type: ignore[no-untyped-def]
    j = job(description="Requirements:\n- Java", location=location, source="x")
    req = analyze_job(title=j.title, description=j.description, location=j.location, employment_type=None)
    assert req.geography == geography
    assert dim(score_job(j, profile), "location").ratio == expected_ratio


def test_geographic_blocker_prevents_strong_match(profile) -> None:  # type: ignore[no-untyped-def]
    r = score_job(job(location="USA Only"), profile)
    assert r.recommendation is not Recommendation.STRONG_MATCH
    assert any("Location constraint" in c for c in r.concerns)


def test_employment_preferences_not_evaluated_when_profile_states_none(profile) -> None:  # type: ignore[no-untyped-def]
    d = dim(score_job(job(), profile), "preferences")
    assert d.evaluated is False and "no employment-type" in d.notes[0]


def test_employment_preferences_evaluated_with_explicit_profile() -> None:
    from app.profile import build_profile

    cv = {"profile": {"full_name": "J", "title": "Software Engineer",
                      "preferences": {"employment_types": ["full_time"], "min_salary_usd_year": 60000}},
          "skills": [{"category": "x", "items": [{"name": "Java"}]}],
          "experiences": [{"company": "X", "role": "Dev", "start_date": "2020-01", "end_date": "2023-01"}]}
    p = build_profile(cv)
    ok = score_job(JobInput(title="Java Dev", description="Requirements:\n- Java", employment_type="full_time",
                            salary="$70,000 - $90,000"), p)
    bad = score_job(JobInput(title="Java Dev", description="Requirements:\n- Java", employment_type="contract",
                             salary="$20,000 - $30,000"), p)
    assert dim(ok, "preferences").ratio == 1.0 and dim(bad, "preferences").ratio == 0.0


# ---- confidence & insufficient information ------------------------------------------------------
def test_thin_posting_yields_no_score_and_low_confidence(profile) -> None:  # type: ignore[no-untyped-def]
    r = score_job(job("Developer", "Great team! Apply now.", location=None, source="x"), profile)
    assert r.score is None and r.recommendation is Recommendation.INSUFFICIENT_INFORMATION
    assert r.confidence < 0.35 and "No score was assigned" in r.summary


def test_missing_description_is_insufficient(profile) -> None:  # type: ignore[no-untyped-def]
    r = score_job(job("Software Engineer", None, location=None, source="x"), profile)
    assert r.score is None and r.recommendation is Recommendation.INSUFFICIENT_INFORMATION


def test_confidence_grows_with_information(profile) -> None:  # type: ignore[no-untyped-def]
    sparse = score_job(job("Backend Engineer", "Requirements:\n- Java"), profile)
    rich = score_job(job(description=JAVA_DESC + "\n" + "We build payment systems. " * 30), profile)
    assert rich.confidence > sparse.confidence
    assert 0 <= sparse.confidence <= 1 and 0 <= rich.confidence <= 1


def test_not_evaluated_dimensions_are_redistributed_not_counted_as_zero(profile) -> None:  # type: ignore[no-untyped-def]
    r = score_job(job("Backend Engineer", "Requirements:\n- Java\n- Spring Boot\n- PostgreSQL"), profile)
    ev = [d for d in r.dimensions if d.evaluated]
    expected = round(sum(d.weight * (d.ratio or 0) for d in ev) / sum(d.weight for d in ev) * 100)
    assert r.score == expected and len(ev) < 6


# ---- weights ------------------------------------------------------------------------------------
def test_default_weights_match_specification() -> None:
    assert DEFAULT_WEIGHTS.as_dict() == {"skills": 30, "experience": 20, "role": 20,
                                         "education": 10, "location": 10, "preferences": 10}


def test_weights_must_sum_to_100_and_are_configurable(profile) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError):
        ScoringWeights(skills=50)
    skills_heavy = ScoringWeights(skills=60, experience=10, role=10, education=5, location=10, preferences=5)
    a = score_job(job("Engineer", "Requirements:\n- Rust\n- C++"), profile)
    b = score_job(job("Engineer", "Requirements:\n- Rust\n- C++"), profile, weights=skills_heavy)
    assert a.score is not None and b.score is not None and b.score < a.score
    assert dim(b, "skills").weight == 60


def test_result_is_deterministic(profile) -> None:  # type: ignore[no-untyped-def]
    assert score_job(job(), profile) == score_job(job(), profile)
