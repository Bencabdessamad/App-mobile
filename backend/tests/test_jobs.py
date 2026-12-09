import uuid

from fastapi.testclient import TestClient

from .conftest import job_payload

URL = "/api/v1/jobs"


def make(client: TestClient, n: int, **extra: object) -> dict[str, object]:
    r = client.post(URL, json=job_payload(source_url=f"https://example.com/jobs/{n}", **extra))
    assert r.status_code == 201, r.text
    return r.json()  # type: ignore[no-any-return]


def test_create_and_defaults(client: TestClient) -> None:
    job = make(client, 1)
    assert uuid.UUID(str(job["id"]))
    assert job["status"] == "new"
    assert job["source"] == "manual"
    assert job["is_favorite"] is False
    assert job["score"] is None
    assert job["created_at"] and job["updated_at"]


def test_get_update_delete(client: TestClient) -> None:
    job = make(client, 1)
    jid = job["id"]
    assert client.get(f"{URL}/{jid}").json()["title"] == "Backend Engineer"

    r = client.patch(f"{URL}/{jid}", json={"score": 85, "score_reason": "good", "is_favorite": True})
    assert r.status_code == 200
    body = r.json()
    assert (body["score"], body["is_favorite"], body["title"]) == (85, True, "Backend Engineer")

    assert client.delete(f"{URL}/{jid}").status_code == 204
    assert client.get(f"{URL}/{jid}").status_code == 404
    assert client.delete(f"{URL}/{jid}").status_code == 404


def test_not_found_and_bad_uuid(client: TestClient) -> None:
    assert client.get(f"{URL}/{uuid.uuid4()}").status_code == 404
    assert client.patch(f"{URL}/{uuid.uuid4()}", json={"score": 1}).status_code == 404
    assert client.get(f"{URL}/not-a-uuid").status_code == 422


def test_duplicate_url_conflict(client: TestClient) -> None:
    make(client, 1)
    r = client.post(URL, json=job_payload(source_url="https://example.com/jobs/1"))
    assert r.status_code == 409


def test_create_multiple_jobs_without_url(client: TestClient) -> None:
    for title in ("Manual A", "Manual B", "Manual C"):
        r = client.post(URL, json={"title": title, "company": "Acme"})
        assert r.status_code == 201, r.text
        assert r.json()["source_url"] is None
    # explicit null and blank string behave the same as omission
    assert client.post(URL, json={"title": "D", "company": "A", "source_url": None}).status_code == 201
    assert client.post(URL, json={"title": "E", "company": "A", "source_url": "  "}).status_code == 201
    assert len(client.get(URL).json()) == 5


def test_url_less_jobs_do_not_block_real_urls(client: TestClient) -> None:
    client.post(URL, json={"title": "A", "company": "A"})
    make(client, 1)
    assert client.post(URL, json=job_payload()).status_code == 409  # duplicate real URL still rejected


def test_patch_can_set_and_clear_url(client: TestClient) -> None:
    jid = client.post(URL, json={"title": "A", "company": "A"}).json()["id"]
    r = client.patch(f"{URL}/{jid}", json={"source_url": "https://example.com/new"})
    assert r.status_code == 200 and r.json()["source_url"] == "https://example.com/new"
    r = client.patch(f"{URL}/{jid}", json={"source_url": None})
    assert r.status_code == 200 and r.json()["source_url"] is None
    # clearing the URL frees it for another job
    assert client.post(URL, json=job_payload(source_url="https://example.com/new")).status_code == 201


def test_patch_duplicate_url_conflict(client: TestClient) -> None:
    make(client, 1)
    other = make(client, 2)
    r = client.patch(f"{URL}/{other['id']}", json={"source_url": "https://example.com/jobs/1"})
    assert r.status_code == 409
    # same URL on the same job is not a conflict
    r = client.patch(f"{URL}/{other['id']}", json={"source_url": "https://example.com/jobs/2"})
    assert r.status_code == 200


def test_validation(client: TestClient) -> None:
    bad = [
        job_payload(score=101),
        job_payload(score=-1),
        job_payload(source_url="not-a-url"),
        job_payload(source_url="ftp://example.com/x"),
        job_payload(status="bogus"),
        job_payload(employment_type="bogus"),
        job_payload(title="   "),
        job_payload(company=""),
    ]
    for payload in bad:
        assert client.post(URL, json=payload).status_code == 422, payload
    assert client.post(URL, json={"company": "x"}).status_code == 422  # missing required
    job = make(client, 1)
    for patch in ({"score": 500}, {"status": "nope"}, {"title": None}, {"source_url": "x"}):
        assert client.patch(f"{URL}/{job['id']}", json=patch).status_code == 422, patch


def test_filters(client: TestClient) -> None:
    make(client, 1, title="Python Dev", company="Alpha", score=90, source="linkedin", is_favorite=True)
    make(client, 2, title="Java Dev", company="Beta", score=60, source="indeed", status="applied")
    make(client, 3, title="Appian Dev", company="Gamma", description="BPM 100% remote", score=30)

    def titles(**params: object) -> set[str]:
        r = client.get(URL, params=params)  # type: ignore[arg-type]
        assert r.status_code == 200
        return {j["title"] for j in r.json()}

    assert titles() == {"Python Dev", "Java Dev", "Appian Dev"}
    assert titles(status="applied") == {"Java Dev"}
    assert titles(source="linkedin") == {"Python Dev"}
    assert titles(min_score=60) == {"Python Dev", "Java Dev"}
    assert titles(is_favorite=True) == {"Python Dev"}
    assert titles(is_favorite=False) == {"Java Dev", "Appian Dev"}
    assert titles(search="alpha") == {"Python Dev"}
    assert titles(search="bpm") == {"Appian Dev"}
    assert titles(search="100%") == {"Appian Dev"}
    assert titles(search="%") == {"Appian Dev"}  # wildcard is escaped, not a match-all
    assert titles(search="zzz") == set()
    assert titles(min_score=60, source="indeed") == {"Java Dev"}


def test_pagination(client: TestClient) -> None:
    for i in range(5):
        make(client, i)
    assert len(client.get(URL, params={"limit": 2}).json()) == 2
    assert len(client.get(URL, params={"skip": 3}).json()) == 2
    first = [j["id"] for j in client.get(URL).json()]
    paged = [j["id"] for p in (0, 2, 4) for j in client.get(URL, params={"skip": p, "limit": 2}).json()]
    assert first == paged
    assert client.get(URL, params={"limit": 0}).status_code == 422
    assert client.get(URL, params={"limit": 1000}).status_code == 422
    assert client.get(URL, params={"skip": -1}).status_code == 422
    assert client.get(URL, params={"min_score": 101}).status_code == 422
