from datetime import UTC, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models import Application, Email, Job

from .conftest import job_payload

JOBS = "/api/v1/jobs"
APPS = "/api/v1/applications"


def assert_utc_iso(value: str) -> datetime:
    assert value.endswith("Z") or value.endswith("+00:00"), value
    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0)
    return parsed


def test_job_timestamps_are_utc_aware(client: TestClient) -> None:
    job = client.post(JOBS, json=job_payload()).json()
    created = assert_utc_iso(job["created_at"])
    assert_utc_iso(job["updated_at"])
    assert abs(datetime.now(UTC) - created) < timedelta(minutes=1)
    fetched = client.get(f"{JOBS}/{job['id']}").json()  # read back from DB
    assert_utc_iso(fetched["created_at"])
    patched = client.patch(f"{JOBS}/{job['id']}", json={"score": 1}).json()
    assert assert_utc_iso(patched["updated_at"]) >= created


def test_non_utc_input_is_normalised_to_utc(client: TestClient) -> None:
    job_id = client.post(JOBS, json=job_payload()).json()["id"]
    r = client.post(APPS, json={"job_id": job_id, "applied_at": "2026-03-01T10:00:00+02:00"})
    assert r.status_code == 201, r.text
    applied = assert_utc_iso(r.json()["applied_at"])
    assert applied == datetime(2026, 3, 1, 8, 0, tzinfo=UTC)
    again = client.get(f"{APPS}/{r.json()['id']}").json()
    assert assert_utc_iso(again["applied_at"]) == applied
    assert again["applied_at"].startswith("2026-03-01T08:00:00")


def test_naive_datetime_input_rejected(client: TestClient) -> None:
    job_id = client.post(JOBS, json=job_payload()).json()["id"]
    r = client.post(APPS, json={"job_id": job_id, "applied_at": "2026-03-01T10:00:00"})
    assert r.status_code == 422


def test_utc_applied_at_auto_filled(client: TestClient) -> None:
    job_id = client.post(JOBS, json=job_payload()).json()["id"]
    app = client.post(APPS, json={"job_id": job_id, "status": "applied"}).json()
    assert_utc_iso(app["applied_at"])


def test_db_roundtrip_returns_aware_utc_and_stores_utc(db: Session) -> None:
    plus2 = timezone(timedelta(hours=2))
    db.add(Email(gmail_message_id="m", sender="a@b.c",
                 received_at=datetime(2026, 5, 1, 12, 0, tzinfo=plus2)))
    db.commit()
    db.expire_all()
    email = db.scalars(select(Email)).one()
    assert email.received_at == datetime(2026, 5, 1, 10, 0, tzinfo=UTC)
    assert email.received_at.tzinfo is not None and email.created_at.tzinfo is not None
    raw = db.execute(text("SELECT received_at FROM emails")).scalar_one()
    assert str(raw).startswith("2026-05-01 10:00:00")  # stored as UTC wall time


def test_naive_datetime_rejected_at_persistence_layer(db: Session) -> None:
    db.add(Email(gmail_message_id="n", sender="a@b.c", received_at=datetime(2026, 5, 1, 12, 0)))
    with pytest.raises(Exception, match="Naive datetime"):
        db.commit()
    db.rollback()


def test_all_models_return_aware_datetimes(db: Session) -> None:
    job = Job(title="t", company="c")
    job.applications.append(Application())
    db.add(job)
    db.commit()
    db.expire_all()
    j = db.scalars(select(Job)).one()
    a = db.scalars(select(Application)).one()
    assert j.created_at.tzinfo is UTC and j.updated_at.tzinfo is UTC
    assert a.created_at.tzinfo is UTC and a.applied_at is None
