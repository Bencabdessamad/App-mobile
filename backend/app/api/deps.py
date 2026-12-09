from functools import lru_cache
from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from app.connectors import ConnectorRegistry, build_registry
from app.core.config import get_settings
from app.core.database import SessionLocal, get_db
from app.services.discovery_service import DiscoveryService, SessionFactory

DbSession = Annotated[Session, Depends(get_db)]


def get_session_factory() -> SessionFactory:
    return SessionLocal


@lru_cache
def get_connector_registry() -> ConnectorRegistry:
    return build_registry(get_settings())


def get_discovery_service(
    factory: Annotated[SessionFactory, Depends(get_session_factory)],
    registry: Annotated[ConnectorRegistry, Depends(get_connector_registry)],
) -> DiscoveryService:
    return DiscoveryService(factory, registry, get_settings())
