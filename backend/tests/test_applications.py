import uuid

from fastapi.testclient import TestClient

from .conftest import job_payload

JOBS = "/api/v1/jobs"
APPS = "/api/v1/applications"


def new_job(client: TestClient, n: int = 1) -> str:
    r = client.post(JOBS, json=job_payload(source_url=f"https://example.com/jobs/{n}"))
    return str(r.json()["id"])


def test_create_get_list_update(client: TestClient) -> None:
    job_id = new_job(client)
    r = client.post(APPS, json={"job_id": job_id, "cv_pdf_path": "output/cv.pdf", "cover_letter": "Hi"})
    assert r.status_code == 201, r.text
    app = r.json()
    assert app["status"] == "draft" and app["applied_at"] is None and app["job_id"] == job_id

    assert client.get(f"{APPS}/{app['id']}").json()["cover_letter"] == "Hi"
    assert [a["id"] for a in client.get(APPS).json()] == [app["id"]]

    r = client.patch(f"{APPS}/{app['id']}", json={"status": "applied", "linkedin_message": "hello"})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "applied" and body["linkedin_message"] == "hello"
    assert body["applied_at"] is not None  # auto-filled
    assert body["cover_letter"] == "Hi"  # untouched


def test_filters(client: TestClient) -> None:
    j1, j2 = new_job(client, 1), new_job(client, 2)
    client.post(APPS, json={"job_id": j1})
    client.post(APPS, json={"job_id": j2, "status": "ready"})
    assert len(client.get(APPS, params={"job_id": j1}).json()) == 1
    assert len(client.get(APPS, params={"status": "ready"}).json()) == 1
    assert client.get(APPS, params={"status": "bogus"}).status_code == 422


def test_unknown_job_and_not_found(client: TestClient) -> None:
    assert client.post(APPS, json={"job_id": str(uuid.uuid4())}).status_code == 404
    assert client.get(f"{APPS}/{uuid.uuid4()}").status_code == 404
    assert client.patch(f"{APPS}/{uuid.uuid4()}", json={"status": "ready"}).status_code == 404


def test_validation(client: TestClient) -> None:
    job_id = new_job(client)
    assert client.post(APPS, json={}).status_code == 422
    assert client.post(APPS, json={"job_id": "nope"}).status_code == 422
    assert client.post(APPS, json={"job_id": job_id, "status": "bogus"}).status_code == 422
    assert client.post(APPS, json={"job_id": job_id, "cv_pdf_path": "cv.txt"}).status_code == 422
    assert client.post(APPS, json={"job_id": job_id, "cv_pdf_path": "../x/cv.pdf"}).status_code == 422
    app_id = client.post(APPS, json={"job_id": job_id}).json()["id"]
    assert client.patch(f"{APPS}/{app_id}", json={"status": None}).status_code == 422


def test_deleting_job_cascades_to_applications(client: TestClient) -> None:
    job_id = new_job(client)
    app_id = client.post(APPS, json={"job_id": job_id}).json()["id"]
    assert client.delete(f"{JOBS}/{job_id}").status_code == 204
    assert client.get(f"{APPS}/{app_id}").status_code == 404
