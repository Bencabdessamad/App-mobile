from collections.abc import Iterable

from app.core.config import Settings

from .base import JobConnector
from .remotive import RemotiveConnector
from .unavailable import IndeedConnector, LinkedInConnector


class ConnectorRegistry:
    """Holds the known connectors. New authorised providers are added with `register`."""

    def __init__(self, connectors: Iterable[JobConnector] = ()) -> None:
        self._connectors: dict[str, JobConnector] = {}
        for connector in connectors:
            self.register(connector)

    def register(self, connector: JobConnector) -> None:
        name = connector.source_name
        if name in self._connectors:
            raise ValueError(f"Connector {name!r} is already registered")
        self._connectors[name] = connector

    def get(self, name: str) -> JobConnector | None:
        return self._connectors.get(name.strip().lower())

    def all(self) -> list[JobConnector]:
        return list(self._connectors.values())

    def active(self) -> list[JobConnector]:
        return [c for c in self._connectors.values() if c.status().available]


def build_registry(settings: Settings) -> ConnectorRegistry:
    return ConnectorRegistry(
        [RemotiveConnector(settings), LinkedInConnector(), IndeedConnector()]
    )
