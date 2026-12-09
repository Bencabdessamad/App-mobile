"""Common contract for job providers.

A connector knows how to (1) fetch raw records from one provider and
(2) normalise one raw record into a `NormalizedJob`. Persistence and
deduplication live in the discovery service, never in connectors.
"""

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any, ClassVar

from pydantic import BaseModel, Field

from app.models.enums import EmploymentType


class ConnectorError(Exception):
    """Base class for provider failures."""


class ProviderNotAvailableError(ConnectorError):
    """The provider is not usable (disabled, not configured, or not authorised)."""


class ProviderRequestError(ConnectorError):
    """Network/HTTP failure talking to the provider (after bounded retries)."""


class ProviderRateLimitedError(ConnectorError):
    """The provider (or our own safeguard) says: too many requests."""


class InvalidResponseError(ConnectorError):
    """The provider answered, but not with the documented structure."""


class InvalidRecordError(ConnectorError):
    """A single record is malformed and must be skipped."""


class NormalizedJob(BaseModel):
    """Provider-independent job, ready to be mapped onto the `Job` model."""

    source: str
    external_id: str = Field(min_length=1, max_length=255)
    title: str = Field(min_length=1, max_length=255)
    company: str = Field(min_length=1, max_length=255)
    location: str | None = Field(default=None, max_length=255)
    description: str | None = None
    employment_type: EmploymentType | None = None
    salary: str | None = Field(default=None, max_length=100)
    source_url: str = Field(min_length=1, max_length=2048)
    published_at: datetime | None = None


class ConnectorStatus(BaseModel):
    available: bool  # can a collection be run right now?
    configured: bool  # is the provider set up / authorised?
    reason: str | None = None  # explanation when not available


class JobConnector(ABC):
    source_name: ClassVar[str]
    display_name: ClassVar[str]
    capabilities: ClassVar[frozenset[str]] = frozenset()

    @abstractmethod
    def status(self) -> ConnectorStatus: ...

    @abstractmethod
    async def fetch_jobs(
        self, *, query: str | None = None, limit: int | None = None
    ) -> list[Any]:
        """Return raw provider records. Raise a `ConnectorError` subclass on failure."""

    @abstractmethod
    def normalize_job(self, raw: Any) -> NormalizedJob:
        """Convert one raw record. Raise `InvalidRecordError` if it is unusable."""


class UnavailableConnector(JobConnector):
    """Placeholder for a provider with no authorised integration.

    It never contacts the provider and never produces job data.
    """

    reason: ClassVar[str]

    def status(self) -> ConnectorStatus:
        return ConnectorStatus(available=False, configured=False, reason=self.reason)

    async def fetch_jobs(
        self, *, query: str | None = None, limit: int | None = None
    ) -> list[Any]:
        raise ProviderNotAvailableError(f"{self.display_name}: {self.reason}")

    def normalize_job(self, raw: Any) -> NormalizedJob:
        raise ProviderNotAvailableError(f"{self.display_name}: {self.reason}")
