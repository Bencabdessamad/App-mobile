from collections.abc import Callable
from functools import lru_cache
from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from app.ai import AIAnalyzer, build_analyzer
from app.connectors import ConnectorRegistry, build_registry
from app.core.config import get_settings
from app.core.database import SessionLocal, get_db
from app.profile import Profile, get_profile
from app.services.discovery_service import DiscoveryService, SessionFactory
from app.services.scoring_service import ScoringService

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


@lru_cache
def get_ai_analyzer() -> AIAnalyzer | None:
    """None when AI is not configured: scoring then runs in deterministic mode."""
    return build_analyzer(get_settings())


def get_current_profile() -> Profile:
    return get_profile(get_settings().master_cv_path)


def get_profile_loader() -> Callable[[], Profile]:
    """The callable the scoring service uses to (lazily) obtain the profile."""
    return get_current_profile


def get_scoring_service(
    factory: Annotated[SessionFactory, Depends(get_session_factory)],
    analyzer: Annotated[AIAnalyzer | None, Depends(get_ai_analyzer)],
    load_profile: Annotated[Callable[[], Profile], Depends(get_profile_loader)],
) -> ScoringService:
    return ScoringService(factory, get_settings(), load_profile, analyzer)
