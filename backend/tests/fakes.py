from typing import Any, ClassVar

from app.connectors import (
    ConnectorStatus,
    InvalidRecordError,
    JobConnector,
    NormalizedJob,
    ProviderRequestError,
)


class FakeConnector(JobConnector):
    """A second, fully scriptable provider (no HTTP at all)."""

    source_name: ClassVar[str] = "fake"
    display_name: ClassVar[str] = "Fake"
    capabilities: ClassVar[frozenset[str]] = frozenset({"keyword_search"})

    def __init__(self, records: list[Any] | None = None, fail: bool = False) -> None:
        self.records = records or []
        self.fail = fail
        self.calls: list[dict[str, Any]] = []

    def status(self) -> ConnectorStatus:
        return ConnectorStatus(available=True, configured=True)

    async def fetch_jobs(self, *, query: str | None = None, limit: int | None = None) -> list[Any]:
        self.calls.append({"query": query, "limit": limit})
        if self.fail:
            raise ProviderRequestError("fake provider down")
        return self.records

    def normalize_job(self, raw: Any) -> NormalizedJob:
        if not isinstance(raw, dict) or "id" not in raw:
            raise InvalidRecordError("bad")
        return NormalizedJob(
            source=self.source_name, external_id=str(raw["id"]), title=raw.get("title", "T"),
            company="FakeCo", source_url=raw.get("url", f"https://fake.test/{raw['id']}"),
        )
