from fastapi.testclient import TestClient


def test_health_is_public_and_reveals_nothing(anon_client: TestClient) -> None:
    r = anon_client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}
