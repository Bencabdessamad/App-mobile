import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.deps import get_ai_analyzer, get_current_profile, get_profile_loader
from app.main import app
from app.profile import ProfileInvalidError, ProfileNotFoundError, load_profile_file

from .conftest import MASTER_CV
from .fakes_ai import JAVA_JOB, FakeAnalyzer, failing_analyzer

JOBS = "/api/v1/jobs"
SC = "/api/v1/scoring"


def new_job(client: TestClient, **kw: Any) -> str:
    payload = {**JAVA_JOB, "source_url": f"https://example.com/{uuid.uuid4()}", **kw}
    r = client.post(JOBS, json=payload)
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


# ---- profile ----------------------------------------------------------------------------------------------------
def test_profile_endpoint(client: TestClient) -> None:
    r = client.get("/api/v1/profile")
    assert r.status_code == 200
    body = r.json()
    assert body["full_name"] == "Abdessamad Bencheraik" and "java" in body["skills"]
    assert body["education"][0]["level"] == 7 and len(body["experiences"]) == 5
    assert body["preferences"]["remote_scope"] == "international"
    text = r.text
    for private in ("ab.bencheraik", "+212", "linkedin.com", "github.com"):
        assert private not in text  # contact details are not exposed


@pytest.fixture()
def broken_profile() -> Iterator[None]:
    yield
    app.dependency_overrides.pop(get_current_profile, None)
    app.dependency_overrides.pop(get_profile_loader, None)


def test_profile_missing_and_invalid(client: TestClient, tmp_path: Path, broken_profile: None) -> None:
    def missing() -> Any:
        raise ProfileNotFoundError("Profile file not found: master_cv.json")

    def invalid() -> Any:
        raise ProfileInvalidError("master_cv.json is invalid: skills: too short")

    app.dependency_overrides[get_current_profile] = missing
    app.dependency_overrides[get_profile_loader] = lambda: missing
    r = client.get("/api/v1/profile")
    assert r.status_code == 404 and "not found" in r.json()["detail"]
    jid = new_job(client)
    assert client.post(f"{SC}/jobs/{jid}").status_code == 404  # scoring needs a profile

    app.dependency_overrides[get_current_profile] = invalid
    app.dependency_overrides[get_profile_loader] = lambda: invalid
    r = client.get("/api/v1/profile")
    assert r.status_code == 503 and "invalid" in r.json()["detail"]
    assert client.get(f"{SC}/stats").json()["profile"]["available"] is False  # stats still answer


# ---- single job ------------------------------------------------------------------------------------------------------
def test_score_single_job_and_read_back(client: TestClient) -> None:
    jid = new_job(client)
    r = client.post(f"{SC}/jobs/{jid}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["item"]["outcome"] == "scored" and body["item"]["provider"] == "deterministic"
    s = body["scoring"]
    assert 70 <= s["score"] <= 100 and s["recommendation"] == "strong_match" and 0 <= s["confidence"] <= 1
    assert {"java", "spring boot"} <= set(s["matching_skills"]) and "docker" in s["missing_skills"]
    assert s["strengths"] and s["summary"] and s["scored_at"].endswith("Z") and s["is_stale"] is False
    assert {d["name"] for d in s["details"]["result"]["dimensions"]} >= {"skills", "location"}

    got = client.get(f"{SC}/jobs/{jid}").json()
    assert got["score"] == s["score"] and got["scored"] is True and got["stale_reasons"] == []

    job = client.get(f"{JOBS}/{jid}").json()  # persisted on the job itself
    assert job["score"] == s["score"] and job["scoring_provider"] == "deterministic" and job["scored_at"]
    assert client.get(JOBS, params={"min_score": 70}).json()[0]["id"] == jid


def test_score_twice_is_cached_and_force_recomputes(client: TestClient) -> None:
    jid = new_job(client)
    client.post(f"{SC}/jobs/{jid}")
    assert client.post(f"{SC}/jobs/{jid}").json()["item"]["outcome"] == "unchanged"
    assert client.post(f"{SC}/jobs/{jid}", params={"force": True}).json()["item"]["outcome"] == "scored"


def test_unscored_job_reading_and_unknown_ids(client: TestClient) -> None:
    jid = new_job(client)
    got = client.get(f"{SC}/jobs/{jid}").json()
    assert got["scored"] is False and got["is_stale"] is True and got["stale_reasons"] == ["never_scored"]
    ghost = uuid.uuid4()
    assert client.get(f"{SC}/jobs/{ghost}").status_code == 404
    assert client.post(f"{SC}/jobs/{ghost}").status_code == 404
    assert client.post(f"{SC}/jobs/not-a-uuid").status_code == 422


def test_job_edit_makes_score_stale_and_rescoring_updates_it(client: TestClient) -> None:
    jid = new_job(client)
    first = client.post(f"{SC}/jobs/{jid}").json()["scoring"]["score"]
    client.patch(f"{JOBS}/{jid}", json={"description": "Requirements:\n- Rust\n- C++\n- 9+ years of experience"})
    assert client.get(f"{SC}/jobs/{jid}").json()["stale_reasons"] == ["job_changed"]
    second = client.post(f"{SC}/jobs/{jid}").json()["scoring"]["score"]
    assert second < first


def test_manual_score_via_patch_is_protected(client: TestClient) -> None:
    jid = new_job(client)
    client.post(f"{SC}/jobs/{jid}")
    r = client.patch(f"{JOBS}/{jid}", json={"score": 12, "score_reason": "not interested"})
    assert r.status_code == 200 and r.json()["scoring_provider"] is None and r.json()["scored_at"] is None
    out = client.post(f"{SC}/jobs/{jid}").json()
    assert out["item"]["outcome"] == "skipped_manual_score" and out["scoring"]["manual_score"] is True
    assert client.get(f"{JOBS}/{jid}").json()["score"] == 12
    assert client.post(f"{SC}/jobs/{jid}", params={"force": True}).json()["item"]["outcome"] == "scored"


def test_favorite_survives_scoring(client: TestClient) -> None:
    jid = new_job(client, is_favorite=True)
    client.post(f"{SC}/jobs/{jid}")
    job = client.get(f"{JOBS}/{jid}").json()
    assert job["is_favorite"] is True and job["status"] == "new" and job["score"] is not None


# ---- AI through the API ---------------------------------------------------------------------------------------------------
@pytest.fixture()
def with_ai() -> Iterator[FakeAnalyzer]:
    fake = FakeAnalyzer()
    app.dependency_overrides[get_ai_analyzer] = lambda: fake
    yield fake
    app.dependency_overrides[get_ai_analyzer] = lambda: None


def test_ai_scoring_and_cache(client: TestClient, with_ai: FakeAnalyzer) -> None:
    jid = new_job(client)
    r = client.post(f"{SC}/jobs/{jid}").json()
    assert r["item"]["provider"] == "fake-ai" and r["scoring"]["details"]["result"]["ai_used"] is True
    client.post(f"{SC}/jobs/{jid}")
    assert with_ai.calls == 1  # second call served from the stored score


def test_ai_failure_still_returns_a_score(client: TestClient) -> None:
    app.dependency_overrides[get_ai_analyzer] = lambda: failing_analyzer()
    try:
        jid = new_job(client)
        r = client.post(f"{SC}/jobs/{jid}").json()
    finally:
        app.dependency_overrides[get_ai_analyzer] = lambda: None
    assert r["item"]["provider"] == "deterministic" and r["item"]["score"] is not None
    assert r["item"]["ai_error"] == "fake provider unavailable"


# ---- batch -----------------------------------------------------------------------------------------------------------------
def test_batch_endpoint(client: TestClient) -> None:
    ids = [new_job(client) for _ in range(3)]
    manual = new_job(client, score=5)
    r = client.post(f"{SC}/batch", json={})
    assert r.status_code == 200
    body = r.json()
    assert body["requested"] == 3 and body["counts"]["scored"] == 3 and body["truncated"] is False
    assert {i["job_id"] for i in body["items"]} == set(ids)
    assert client.get(f"{JOBS}/{manual}").json()["score"] == 5
    assert client.post(f"{SC}/batch", json={}).json()["requested"] == 0  # nothing stale left

    again = client.post(f"{SC}/batch", json={"job_ids": ids[:2], "force": True}).json()
    assert again["counts"]["scored"] == 2


def test_batch_validation_and_limits(client: TestClient) -> None:
    assert client.post(f"{SC}/batch", json={"limit": 0}).status_code == 422
    assert client.post(f"{SC}/batch", json={"limit": 101}).status_code == 422
    assert client.post(f"{SC}/batch", json={"job_ids": ["nope"]}).status_code == 422
    assert client.post(f"{SC}/batch", json={"job_ids": [str(uuid.uuid4())] * 101}).status_code == 422
    for _ in range(3):
        new_job(client)
    body = client.post(f"{SC}/batch", json={"limit": 2}).json()
    assert body["requested"] == 2 and body["truncated"] is True


# ---- stats -------------------------------------------------------------------------------------------------------------------
def test_stats_endpoint_exposes_no_secrets(client: TestClient) -> None:
    jid = new_job(client)
    new_job(client)
    client.post(f"{SC}/jobs/{jid}")
    r = client.get(f"{SC}/stats")
    assert r.status_code == 200
    st = r.json()
    assert (st["total_jobs"], st["scored"], st["unscored"], st["stale"]) == (2, 1, 1, 1)
    assert st["by_provider"] == {"deterministic": 1} and st["by_recommendation"] == {"strong_match": 1}
    assert st["ai"] == {"provider": "none", "model": None, "configured": False, "reason": "AI_PROVIDER is not set"}
    assert st["profile"]["available"] is True and st["last_scored_at"].endswith("Z")
    assert "api_key" not in json.dumps(st).lower()


def test_stats_empty_database(client: TestClient) -> None:
    st = client.get(f"{SC}/stats").json()
    assert st["total_jobs"] == 0 and st["average_score"] is None and st["last_scored_at"] is None


# ---- regression: existing behaviour is intact ----------------------------------------------------------------------------------
def test_existing_job_endpoints_still_work_with_new_fields(client: TestClient) -> None:
    jid = new_job(client)
    job = client.get(f"{JOBS}/{jid}").json()
    assert job["scoring_provider"] is None and job["scored_at"] is None and job["score"] is None
    assert client.patch(f"{JOBS}/{jid}", json={"is_favorite": True}).json()["is_favorite"] is True
    assert client.delete(f"{JOBS}/{jid}").status_code == 204


def test_real_profile_file_is_what_the_api_serves(client: TestClient) -> None:
    served = client.get("/api/v1/profile").json()["profile_hash"]
    assert served == load_profile_file(MASTER_CV).profile_hash
