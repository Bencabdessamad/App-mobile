import asyncio
from typing import Any

import httpx
import pytest

from app.connectors import (
    InvalidRecordError,
    InvalidResponseError,
    ProviderNotAvailableError,
    ProviderRateLimitedError,
    ProviderRequestError,
)
from app.connectors.remotive import RemotiveConnector, html_to_text
from app.models.enums import EmploymentType

from .conftest import FakeRemotive, make_settings, remotive_record


def connector(**settings: Any) -> RemotiveConnector:
    return RemotiveConnector(make_settings(**settings))


# ---- normalisation ---------------------------------------------------------
def test_normalize_full_record() -> None:
    job = connector().normalize_job(remotive_record(7))
    assert job.source == "remotive"
    assert job.external_id == "7"
    assert job.title == "Python Developer 7"
    assert job.company == "Acme"
    assert job.location == "Worldwide"
    assert job.salary == "$40,000 - $50,000"
    assert job.employment_type is EmploymentType.FULL_TIME
    assert job.source_url == "https://remotive.com/remote-jobs/software-dev/job-7"
    assert job.description == "Build APIs & services"
    # Remotive documents no timezone: assumed UTC
    assert job.published_at is not None and job.published_at.utcoffset().total_seconds() == 0  # type: ignore[union-attr]
    assert job.published_at.isoformat() == "2026-03-01T10:23:26+00:00"


def test_normalize_missing_optional_fields() -> None:
    raw = {"id": 1, "url": "https://remotive.com/x", "title": "T", "company_name": "C"}
    job = connector().normalize_job(raw)
    assert (job.location, job.description, job.salary, job.employment_type, job.published_at) == (
        None, None, None, None, None,
    )


def test_normalize_blank_and_null_optionals() -> None:
    raw = remotive_record(salary="  ", job_type="", description=None,
                          candidate_required_location=None, publication_date="garbage")
    job = connector().normalize_job(raw)
    assert job.salary is None and job.employment_type is None
    assert job.description is None and job.location is None
    assert job.published_at is None  # malformed optional date is ignored, not fatal


@pytest.mark.parametrize(
    ("job_type", "expected"),
    [("full_time", "full_time"), ("contract", "contract"), ("part_time", "part_time"),
     ("freelance", "freelance"), ("internship", "internship"), ("Full-Time", "full_time"),
     ("something_new", "other")],
)
def test_employment_type_mapping(job_type: str, expected: str) -> None:
    job = connector().normalize_job(remotive_record(job_type=job_type))
    assert job.employment_type is not None and job.employment_type.value == expected


@pytest.mark.parametrize(
    "raw",
    ["text", None, 5, [], {}, remotive_record(id=None), remotive_record(id=""),
     remotive_record(title="  "), remotive_record(company_name=None), remotive_record(url=None),
     remotive_record(url="javascript:alert(1)"), remotive_record(url="ftp://x/y"),
     remotive_record(url="https://x.io/" + "a" * 2100)],
)
def test_normalize_rejects_malformed_records(raw: Any) -> None:
    with pytest.raises(InvalidRecordError):
        connector().normalize_job(raw)


def test_long_fields_are_truncated_not_rejected() -> None:
    job = connector().normalize_job(remotive_record(title="T" * 400, salary="S" * 300))
    assert len(job.title) == 255 and job.salary is not None and len(job.salary) == 100


def test_html_to_text_strips_markup_and_scripts() -> None:
    html = "<h2>Role</h2><ul><li>One</li><li>Two</li></ul><script>evil()</script>&nbsp;ok &lt;3"
    text = html_to_text(html)
    assert "evil" not in text and "<" not in text.replace("<3", "")
    assert text.splitlines()[:3] == ["Role", "One", "Two"]


# ---- status ------------------------------------------------------------------
def test_status_available_and_disabled() -> None:
    assert connector().status().available is True
    st = connector(remotive_enabled=False).status()
    assert (st.available, st.configured) == (False, False) and "REMOTIVE_ENABLED" in (st.reason or "")


def test_disabled_connector_does_not_fetch(remotive: FakeRemotive) -> None:
    c = RemotiveConnector(make_settings(remotive_enabled=False), transport=httpx.MockTransport(remotive))
    with pytest.raises(ProviderNotAvailableError):
        asyncio.run(c.fetch_jobs())
    assert remotive.requests == []


# ---- fetching ----------------------------------------------------------------
def make(remotive: FakeRemotive, sleeps: list[float], **settings: Any) -> RemotiveConnector:
    async def fake_sleep(s: float) -> None:
        sleeps.append(s)

    return RemotiveConnector(
        make_settings(**settings), transport=httpx.MockTransport(remotive), sleep=fake_sleep
    )


def test_fetch_sends_documented_params_only(remotive: FakeRemotive, sleeps: list[float]) -> None:
    remotive.payload = {"jobs": [remotive_record(1), remotive_record(2), remotive_record(3)]}
    rows = asyncio.run(make(remotive, sleeps).fetch_jobs(query=" python ", limit=2))
    assert len(rows) == 2  # also capped client-side
    req = remotive.requests[0]
    assert dict(req.url.params) == {"search": "python", "limit": "2"}
    assert req.url.host == "remotive.com" and req.url.path == "/api/remote-jobs"
    assert req.headers["user-agent"].startswith("app-mobile-job-aggregator")
    assert len(remotive.requests) == 1  # a single request per collection


def test_fetch_default_limit_is_the_configured_cap(remotive: FakeRemotive, sleeps: list[float]) -> None:
    asyncio.run(make(remotive, sleeps, collection_max_jobs_per_run=50).fetch_jobs(limit=9999))
    assert remotive.requests[0].url.params["limit"] == "50"
    assert "search" not in remotive.requests[0].url.params


@pytest.mark.parametrize("payload", [[], "x", None, {"jobs": "nope"}, {"other": []}])
def test_invalid_structure(remotive: FakeRemotive, sleeps: list[float], payload: Any) -> None:
    remotive.payload = payload
    with pytest.raises(InvalidResponseError):
        asyncio.run(make(remotive, sleeps).fetch_jobs())
    assert sleeps == []  # not retried


def test_invalid_json(remotive: FakeRemotive, sleeps: list[float]) -> None:
    remotive.raw_body = b"<html>oops</html>"
    with pytest.raises(InvalidResponseError):
        asyncio.run(make(remotive, sleeps).fetch_jobs())


def test_timeout_retries_with_bounded_exponential_backoff(
    remotive: FakeRemotive, sleeps: list[float]
) -> None:
    remotive.exception = httpx.ReadTimeout("slow")
    with pytest.raises(ProviderRequestError, match="timed out"):
        asyncio.run(make(remotive, sleeps, http_max_retries=4, http_backoff_base_seconds=2,
                         http_backoff_max_seconds=5).fetch_jobs())
    assert len(remotive.requests) == 5
    assert sleeps == [2, 4, 5, 5]  # doubles, capped at the max


def test_network_error_then_success(remotive: FakeRemotive, sleeps: list[float]) -> None:
    def boom(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    remotive.script = [boom, lambda r: httpx.Response(503), lambda r: httpx.Response(200, json={"jobs": [remotive_record()]})]
    rows = asyncio.run(make(remotive, sleeps).fetch_jobs())
    assert len(rows) == 1 and sleeps == [1, 2] and len(remotive.requests) == 3


def test_server_error_exhausts_retries(remotive: FakeRemotive, sleeps: list[float]) -> None:
    remotive.status_code = 500
    with pytest.raises(ProviderRequestError, match="HTTP 500"):
        asyncio.run(make(remotive, sleeps).fetch_jobs())
    assert len(remotive.requests) == 3


def test_http_429_is_not_retried(remotive: FakeRemotive, sleeps: list[float]) -> None:
    remotive.status_code = 429
    with pytest.raises(ProviderRateLimitedError):
        asyncio.run(make(remotive, sleeps).fetch_jobs())
    assert len(remotive.requests) == 1 and sleeps == []


def test_http_4xx_is_not_retried(remotive: FakeRemotive, sleeps: list[float]) -> None:
    remotive.status_code = 404
    with pytest.raises(ProviderRequestError, match="404"):
        asyncio.run(make(remotive, sleeps).fetch_jobs())
    assert len(remotive.requests) == 1


def test_local_rate_limit_blocks_rapid_second_request(remotive: FakeRemotive, sleeps: list[float]) -> None:
    now = [100.0]

    async def noop(_: float) -> None: ...

    c = RemotiveConnector(
        make_settings(remotive_min_request_interval_seconds=30),
        transport=httpx.MockTransport(remotive), sleep=noop, clock=lambda: now[0],
    )
    asyncio.run(c.fetch_jobs())
    now[0] += 10
    with pytest.raises(ProviderRateLimitedError):
        asyncio.run(c.fetch_jobs())
    assert len(remotive.requests) == 1
    now[0] += 30
    asyncio.run(c.fetch_jobs())
    assert len(remotive.requests) == 2
