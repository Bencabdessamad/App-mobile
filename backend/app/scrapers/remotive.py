import re
from typing import Any

import httpx

from ..models import Job

API_URL = "https://remotive.com/api/remote-jobs"
_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(html: str) -> str:
    return re.sub(r"\s+", " ", _TAG_RE.sub(" ", html)).strip()


def parse_jobs(payload: dict[str, Any]) -> list[Job]:
    jobs: list[Job] = []
    for item in payload.get("jobs", []):
        jobs.append(
            Job(
                source="remotive",
                external_id=str(item["id"]),
                title=str(item.get("title", "")),
                company=str(item.get("company_name", "")),
                location=str(item.get("candidate_required_location", "")),
                url=str(item.get("url", "")),
                description=_strip_html(str(item.get("description", ""))),
                published_at=str(item.get("publication_date", "")),
            )
        )
    return jobs


class RemotiveScraper:
    """Scrapes remote job offers from the public Remotive API."""

    name = "remotive"

    def fetch(self, keyword: str) -> list[Job]:
        resp = httpx.get(API_URL, params={"search": keyword}, timeout=20.0)
        resp.raise_for_status()
        return parse_jobs(resp.json())
