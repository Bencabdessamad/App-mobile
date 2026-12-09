import uuid

from fastapi.testclient import TestClient

from app.connectors import ConnectorRegistry

from .conftest import FakeRemotive, remotive_record
from .fakes import FakeConnector

SOURCES = "/api/v1/sources"
RUNS = "/api/v1/collection/runs"


def test_sources_listing(client: TestClient) -> None:
    body = {s["name"]: s for s in client.get(SOURCES).json()}
    assert set(body) == {"remotive", "linkedin", "indeed"}
    assert body["remotive"] == {
        "name": "remotive", "display_name": "Remotive", "available": True, "configured": True,
        "reason": None, "capabilities": ["keyword_search", "result_limit"],
    }
    for name in ("linkedin", "indeed"):
        assert body[name]["available"] is False and body[name]["configured"] is False
        assert "official API" in body[name]["reason"] and body[name]["capabilities"] == []


def test_manual_collection_returns_pending_then_completes(
    client: TestClient, remotive: FakeRemotive
) -> None:
    remotive.payload = {"jobs": [remotive_record(1), remotive_record(2)]}
    r = client.post(RUNS, json={})
    assert r.status_code == 202, r.text
    initial = r.json()
    assert initial["status"] == "pending" and initial["source"] == "remotive"
    assert initial["started_at"] is None and initial["jobs_found"] == 0
    uuid.UUID(initial["id"])

    done = client.get(f"{RUNS}/{initial['id']}").json()  # background task ran after the response
    assert done["status"] == "completed"
    assert (done["jobs_found"], done["jobs_created"], done["jobs_updated"], done["jobs_skipped"]) == (2, 2, 0, 0)
    assert done["started_at"].endswith("Z") and done["finished_at"].endswith("Z")
    assert done["details"]["remotive"]["created"] == 2

    jobs = client.get("/api/v1/jobs", params={"source": "remotive"}).json()
    assert {j["external_id"] for j in jobs} == {"1", "2"}
    assert all(j["status"] == "new" and j["score"] is None for j in jobs)


def test_collection_with_query_limit_and_sources(client: TestClient, remotive: FakeRemotive) -> None:
    r = client.post(RUNS, json={"sources": ["remotive"], "query": "python", "limit": 5})
    assert r.status_code == 202
    params = dict(remotive.requests[0].url.params)
    assert params == {"search": "python", "limit": "5"}


def test_collecting_twice_via_api_creates_no_duplicates(client: TestClient, remotive: FakeRemotive) -> None:
    remotive.payload = {"jobs": [remotive_record(1)]}
    client.post(RUNS, json={})
    second = client.get(f"{RUNS}/{client.post(RUNS, json={}).json()['id']}").json()
    assert second["jobs_created"] == 0 and second["jobs_skipped"] == 1
    assert len(client.get("/api/v1/jobs").json()) == 1


def test_request_validation(client: TestClient) -> None:
    assert client.post(RUNS, json={"sources": ["linkedin"]}).status_code == 422
    assert "not available" in client.post(RUNS, json={"sources": ["linkedin"]}).json()["detail"]
    assert client.post(RUNS, json={"sources": ["nope"]}).status_code == 422
    assert client.post(RUNS, json={"limit": 0}).status_code == 422
    assert client.post(RUNS, json={"limit": 10**6}).status_code == 422
    assert client.post(RUNS, json={"query": "x" * 101}).status_code == 422
    assert client.get(RUNS).json() == []  # nothing was created by rejected requests


def test_overlap_returns_409(client: TestClient, session_factory) -> None:  # type: ignore[no-untyped-def]
    from app.models import CollectionRun

    with session_factory() as db:
        db.add(CollectionRun(source="remotive", status="running"))
        db.commit()
    assert client.post(RUNS, json={}).status_code == 409


def test_failed_collection_is_reported_not_raised(client: TestClient, remotive: FakeRemotive) -> None:
    remotive.status_code = 500
    run_id = client.post(RUNS, json={}).json()["id"]
    run = client.get(f"{RUNS}/{run_id}").json()
    assert run["status"] == "failed" and "remotive" in run["error_message"]


def test_partial_failure_through_api(
    client: TestClient, remotive: FakeRemotive, registry: ConnectorRegistry
) -> None:
    remotive.status_code = 500
    registry.register(FakeConnector(records=[{"id": 9}]))
    run_id = client.post(RUNS, json={}).json()["id"]
    run = client.get(f"{RUNS}/{run_id}").json()
    assert run["status"] == "partial" and run["jobs_created"] == 1
    assert [j["source"] for j in client.get("/api/v1/jobs").json()] == ["fake"]


def test_history_pagination_filter_and_detail(client: TestClient, remotive: FakeRemotive) -> None:
    remotive.payload = {"jobs": [remotive_record(1)]}
    ids = [client.post(RUNS, json={}).json()["id"] for _ in range(3)]
    history = client.get(RUNS).json()
    assert [r["id"] for r in history] == ids[::-1]  # newest first
    assert len(client.get(RUNS, params={"limit": 2}).json()) == 2
    assert [r["id"] for r in client.get(RUNS, params={"skip": 2}).json()] == [ids[0]]
    assert len(client.get(RUNS, params={"status": "completed"}).json()) == 3
    assert client.get(RUNS, params={"status": "failed"}).json() == []
    assert client.get(RUNS, params={"status": "bogus"}).status_code == 422
    assert client.get(RUNS, params={"limit": 0}).status_code == 422
    assert client.get(RUNS, params={"skip": -1}).status_code == 422
    assert client.get(f"{RUNS}/{ids[0]}").json()["id"] == ids[0]
    assert client.get(f"{RUNS}/{uuid.uuid4()}").status_code == 404
    assert client.get(f"{RUNS}/not-a-uuid").status_code == 422
