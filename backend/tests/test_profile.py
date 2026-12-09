import json
from datetime import date
from pathlib import Path

import pytest

from app.matching.skills import canonical, normalize_skill_entry
from app.profile import (
    ProfileInvalidError,
    ProfileNotFoundError,
    build_profile,
    clear_profile_cache,
    get_profile,
    load_profile_file,
)
from app.profile.loader import union_months

from .conftest import MASTER_CV


def valid_cv(**overrides: object) -> dict[str, object]:
    cv: dict[str, object] = {
        "profile": {"full_name": "Jane Doe", "title": "Software Engineer", "location": "Rabat, Maroc",
                    "work_preferences": "Ouvert au hybride Maroc ou full remote international"},
        "skills": [{"category": "Backend", "items": [{"name": "Java 21"}, {"name": "Spring Data JPA/Hibernate"}]}],
        "experiences": [{"company": "X", "role": "Dev", "start_date": "2022-01", "end_date": "2023-12",
                         "technologies": ["Java 21", "PostgreSQL"], "achievements": []}],
        "education": [{"institution": "U", "degree": "Master en Informatique", "start_date": "2020", "end_date": "2022"}],
    }
    cv.update(overrides)
    return cv


def test_real_master_cv_loads(profile) -> None:  # type: ignore[no-untyped-def]
    assert profile.full_name == "Abdessamad Bencheraik"
    assert {"java", "spring boot", "appian", "fastapi", "microsoft entra id", "sap gateway"} <= set(profile.skills)
    assert len(profile.experiences) == 5
    assert profile.highest_education_level == 7  # Master
    assert profile.preferences.work_modes == ["hybrid", "remote"]
    assert profile.preferences.remote_scope == "international"
    assert "rabat" in profile.preferences.home_locations and "morocco" in profile.preferences.home_locations
    assert {l.name for l in profile.languages} == {"Français", "Anglais", "Arabe"}
    assert len(profile.profile_hash) == 16


def test_experience_years_count_overlaps_once(profile) -> None:  # type: ignore[no-untyped-def]
    # Freelance (2023-01..2024-09) overlaps NGSIS and the PFE internship: counted once.
    summed = sum(e.months for e in profile.experiences) / 12
    assert profile.total_years < summed
    assert union_months([(date(2023, 1, 1), date(2023, 12, 1)), (date(2023, 6, 1), date(2024, 2, 1))]) == 14
    assert union_months([(date(2023, 1, 1), date(2023, 1, 1)), (date(2023, 2, 1), date(2023, 2, 1))]) == 2
    assert union_months([]) == 0


def test_skills_are_not_mined_from_free_text(profile) -> None:  # type: ignore[no-untyped-def]
    # The CGI achievement mentions migrating an "Angular/PHP" app: that is not a practised skill.
    assert "angular" not in profile.skills and "php" not in profile.skills


def test_ongoing_experience_uses_today() -> None:
    cv = valid_cv()
    cv["experiences"][0]["end_date"] = None  # type: ignore[index]
    p = build_profile(cv, today=date(2024, 12, 15))
    assert p.experiences[0].months == 36 and p.experiences[0].end is None


def test_education_completion_and_levels() -> None:
    cv = valid_cv(education=[
        {"institution": "U", "degree": "Doctorat en IA", "end_date": "2030"},
        {"institution": "U", "degree": "Licence Professionnelle", "end_date": "2020"},
    ])
    p = build_profile(cv, today=date(2026, 1, 1))
    assert [e.completed for e in p.education] == [False, True]
    assert p.highest_education_level == 6  # the unfinished doctorate does not count


def test_explicit_preferences_block_is_honoured() -> None:
    cv = valid_cv()
    cv["profile"]["preferences"] = {"work_modes": ["remote"], "employment_types": ["contract"], "min_salary_usd_year": 60000}  # type: ignore[index]
    p = build_profile(cv)
    assert "contract" in p.preferences.employment_types and p.preferences.min_salary_usd_year == 60000
    assert "remote" in p.preferences.work_modes


def test_profile_hash_changes_with_content() -> None:
    a = build_profile(valid_cv())
    b = build_profile(valid_cv(skills=[{"category": "x", "items": [{"name": "Rust"}]}]))
    assert a.profile_hash != b.profile_hash and a.profile_hash == build_profile(valid_cv()).profile_hash


@pytest.mark.parametrize(
    "mutate",
    [
        lambda cv: cv.pop("skills"),
        lambda cv: cv.pop("experiences"),
        lambda cv: cv.update(skills=[]),
        lambda cv: cv["profile"].pop("full_name"),
        lambda cv: cv["experiences"][0].update(start_date="January 2022"),
        lambda cv: cv["experiences"][0].update(end_date="2021-01"),  # before start
        lambda cv: cv.update(profile="not an object"),
    ],
)
def test_invalid_structure_rejected(mutate) -> None:  # type: ignore[no-untyped-def]
    cv = valid_cv()
    mutate(cv)
    with pytest.raises(ProfileInvalidError, match="invalid"):
        build_profile(cv)


def test_non_object_json_rejected() -> None:
    with pytest.raises(ProfileInvalidError):
        build_profile(["not", "an", "object"])


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ProfileNotFoundError, match="not found"):
        load_profile_file(tmp_path / "nope.json")
    with pytest.raises(ProfileNotFoundError):
        get_profile(tmp_path / "nope.json")


def test_malformed_json_file(tmp_path: Path) -> None:
    f = tmp_path / "bad.json"
    f.write_text("{ not json", encoding="utf-8")
    with pytest.raises(ProfileInvalidError, match="not valid JSON"):
        load_profile_file(f)


def test_cache_reloads_when_file_changes(tmp_path: Path) -> None:
    clear_profile_cache()
    f = tmp_path / "cv.json"
    f.write_text(json.dumps(valid_cv()), encoding="utf-8")
    first = get_profile(f)
    assert get_profile(f) is first  # cached object
    f.write_text(json.dumps(valid_cv(skills=[{"category": "x", "items": [{"name": "Rust"}]}])), encoding="utf-8")
    reloaded = get_profile(f)
    assert reloaded is not first and "rust" in reloaded.skills
    clear_profile_cache()


def test_skill_normalization() -> None:
    assert normalize_skill_entry("Spring Boot 3.3") == {"spring boot"}
    assert normalize_skill_entry("Spring Data JPA/Hibernate") == {"spring data jpa", "hibernate"}
    assert normalize_skill_entry("Node.js/Express") == {"node.js", "express"}
    assert normalize_skill_entry("Android (Java)") == {"android", "java"}
    assert normalize_skill_entry("NLP (BERT, BM25, TF-IDF)") == {"nlp", "bert", "bm25", "tf-idf"}
    assert normalize_skill_entry("SQL (procédures stockées, vues)") == {"sql"}
    assert canonical("Azure AD") == "microsoft entra id" and canonical("  React 18 ") == "react"
    assert canonical("PostgreSQL") == canonical("postgres") == "postgresql"
    assert canonical("Appian Cloud") == "appian" and canonical("Process Models") == "process models"


def test_master_cv_file_is_the_restored_original() -> None:
    data = json.loads(MASTER_CV.read_text(encoding="utf-8"))
    assert data["profile"]["full_name"] == "Abdessamad Bencheraik"
    assert "TODO" not in MASTER_CV.read_text(encoding="utf-8")
