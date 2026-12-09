import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Application, Email, Job


def make_job(**kw: object) -> Job:
    base: dict[str, object] = {"title": "t", "company": "c", "source_url": f"https://x.io/{uuid.uuid4()}"}
    base.update(kw)
    return Job(**base)


def test_relationship_and_cascade(db: Session) -> None:
    job = make_job()
    job.applications.append(Application())
    db.add(job)
    db.commit()
    assert db.scalars(select(Application)).one().job is job
    db.delete(job)
    db.commit()
    assert db.scalars(select(Application)).all() == []


@pytest.mark.parametrize("kw", [{"score": 101}, {"score": -1}, {"status": "bogus"}, {"employment_type": "x"}])
def test_job_check_constraints(db: Session, kw: dict[str, object]) -> None:
    db.add(make_job(**kw))
    with pytest.raises(IntegrityError):
        db.commit()


def test_foreign_key_enforced(db: Session) -> None:
    db.add(Application(job_id=uuid.uuid4()))
    with pytest.raises(IntegrityError):
        db.commit()


def test_email_unique_gmail_id(db: Session) -> None:
    now = datetime.now(UTC)
    db.add(Email(gmail_message_id="m1", sender="a@b.c", received_at=now))
    db.commit()
    db.add(Email(gmail_message_id="m1", sender="a@b.c", received_at=now))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    e = db.scalars(select(Email)).one()
    assert e.status == "unread" and e.created_at is not None
