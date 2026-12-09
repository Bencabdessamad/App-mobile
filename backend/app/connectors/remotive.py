"""Remotive connector, built on Remotive's public API.

Docs: https://github.com/remotive-com/remote-jobs-api
- GET https://remotive.com/api/remote-jobs, optional `category`, `company_name`,
  `search` and `limit` query parameters (only `search` and `limit` are used here).
- Response: {"0-legal-notice", "job-count", "jobs": [{id, url, title, company_name,
  company_logo, category, job_type, publication_date, candidate_required_location,
  salary, description}]}.
- Terms: link back to the Remotive URL and name Remotive as the source (we keep
  `source="remotive"` and the original `source_url`); do not republish jobs to third-party
  job sites; poll rarely (max ~4/day advised); more than 2 requests/minute is blocked.
"""

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from html import unescape
from html.parser import HTMLParser
from typing import Any, ClassVar

import httpx
from pydantic import ValidationError

from app.core.config import Settings
from app.models.enums import EmploymentType

from .base import (
    ConnectorStatus,
    InvalidRecordError,
    InvalidResponseError,
    JobConnector,
    NormalizedJob,
    ProviderNotAvailableError,
    ProviderRateLimitedError,
    ProviderRequestError,
)

log = logging.getLogger(__name__)

USER_AGENT = "app-mobile-job-aggregator/0.2"
MAX_DESCRIPTION_CHARS = 50_000
_EMPLOYMENT_TYPES = {m.value for m in EmploymentType}


class _TextExtractor(HTMLParser):
    _BLOCK = {"p", "br", "li", "div", "h1", "h2", "h3", "h4", "ul", "ol", "tr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self._skip += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    text = unescape("".join(parser.parts))
    text = re.sub(r"[ \t\r\f\v\xa0]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text)
    return text.strip()


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_datetime(value: Any) -> datetime | None:
    """Remotive documents `publication_date` without a timezone; we assume UTC."""
    text = _clean(value)
    if text is None:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


class RemotiveConnector(JobConnector):
    source_name: ClassVar[str] = "remotive"
    display_name: ClassVar[str] = "Remotive"
    capabilities: ClassVar[frozenset[str]] = frozenset({"keyword_search", "result_limit"})

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._s = settings
        self._transport = transport
        self._sleep = sleep
        self._clock = clock
        self._last_request_at: float | None = None

    # ---- status -------------------------------------------------------
    def status(self) -> ConnectorStatus:
        if not self._s.remotive_enabled:
            return ConnectorStatus(
                available=False, configured=False, reason="Disabled (REMOTIVE_ENABLED=false)."
            )
        return ConnectorStatus(available=True, configured=True)

    # ---- fetching -----------------------------------------------------
    def _check_local_rate_limit(self) -> None:
        gap = self._s.remotive_min_request_interval_seconds
        if self._last_request_at is not None and self._clock() - self._last_request_at < gap:
            raise ProviderRateLimitedError(
                f"Remotive requests are limited to one every {gap:g}s; try again later"
            )

    async def fetch_jobs(
        self, *, query: str | None = None, limit: int | None = None
    ) -> list[Any]:
        if not self._s.remotive_enabled:
            raise ProviderNotAvailableError("Remotive is disabled (REMOTIVE_ENABLED=false)")
        self._check_local_rate_limit()

        params: dict[str, str | int] = {}
        if query and query.strip():
            params["search"] = query.strip()
        cap = self._s.collection_max_jobs_per_run
        params["limit"] = min(limit, cap) if limit else cap

        payload = await self._get_json(params)
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
            raise InvalidResponseError("Remotive response has no 'jobs' list")
        jobs: list[Any] = payload["jobs"]
        return jobs[: params["limit"]]  # type: ignore[index]

    async def _get_json(self, params: dict[str, str | int]) -> Any:
        attempts = self._s.http_max_retries + 1
        delay = self._s.http_backoff_base_seconds
        failure = "unknown error"
        async with httpx.AsyncClient(
            timeout=self._s.http_timeout_seconds,
            transport=self._transport,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        ) as client:
            for attempt in range(1, attempts + 1):
                self._last_request_at = self._clock()
                try:
                    resp = await client.get(self._s.remotive_base_url, params=params)
                except httpx.TimeoutException:
                    failure = "request timed out"
                except httpx.TransportError as exc:
                    failure = f"network error ({type(exc).__name__})"
                else:
                    code = resp.status_code
                    if code == 429:
                        raise ProviderRateLimitedError("Remotive answered HTTP 429")
                    if 400 <= code < 500:
                        raise ProviderRequestError(f"Remotive answered HTTP {code}")
                    if code >= 500:
                        failure = f"HTTP {code}"
                    else:
                        try:
                            return resp.json()
                        except ValueError as exc:
                            raise InvalidResponseError("Remotive response is not valid JSON") from exc
                if attempt < attempts:
                    wait = min(delay, self._s.http_backoff_max_seconds)
                    log.warning("remotive: %s (attempt %d/%d), retrying in %.0fs",
                                failure, attempt, attempts, wait)
                    await self._sleep(wait)
                    delay *= 2
        raise ProviderRequestError(f"Remotive unreachable after {attempts} attempts: {failure}")

    # ---- normalisation --------------------------------------------------
    def normalize_job(self, raw: Any) -> NormalizedJob:
        if not isinstance(raw, dict):
            raise InvalidRecordError("record is not an object")
        external_id = _clean(raw.get("id"))
        title = _clean(raw.get("title"))
        company = _clean(raw.get("company_name"))
        url = _clean(raw.get("url"))
        if not (external_id and title and company and url):
            raise InvalidRecordError("missing id, title, company_name or url")
        if not url.lower().startswith(("http://", "https://")):
            raise InvalidRecordError("url is not an http(s) URL")

        description = _clean(raw.get("description"))
        if description:
            description = html_to_text(description)[:MAX_DESCRIPTION_CHARS] or None
        job_type = (_clean(raw.get("job_type")) or "").lower().replace("-", "_").replace(" ", "_")
        employment_type = (
            None if not job_type
            else EmploymentType(job_type) if job_type in _EMPLOYMENT_TYPES
            else EmploymentType.OTHER
        )
        try:
            return NormalizedJob(
                source=self.source_name,
                external_id=external_id,
                title=title[:255],
                company=company[:255],
                location=(_clean(raw.get("candidate_required_location")) or "")[:255] or None,
                description=description,
                employment_type=employment_type,
                salary=(_clean(raw.get("salary")) or "")[:100] or None,
                source_url=url,
                published_at=_parse_datetime(raw.get("publication_date")),
            )
        except ValidationError as exc:
            raise InvalidRecordError(f"invalid record: {exc.error_count()} field error(s)") from exc
