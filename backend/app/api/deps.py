from collections.abc import Callable
from functools import lru_cache
from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from app.ai import AIAnalyzer, build_analyzer
from app.connectors import ConnectorRegistry, build_registry
from app.core.config import get_settings
from app.core.database import SessionLocal, get_db
from app.gmail.oauth import GoogleOAuthClient, OAuthFlowStore
from app.profile import Profile, get_profile
from app.services.discovery_service import DiscoveryService, SessionFactory
from app.services.gmail_connection_service import GmailConnectionService
from app.services.gmail_sync_service import GmailSyncService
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


@lru_cache
def get_oauth_flow_store() -> OAuthFlowStore:
    """The single in-memory pending OAuth flow (one worker only, enforced at startup)."""
    return OAuthFlowStore()


def get_google_oauth_client() -> GoogleOAuthClient:
    return GoogleOAuthClient(get_settings())


_gmail_sync_service: GmailSyncService | None = None


def get_gmail_sync_service(factory: Annotated[SessionFactory, Depends(get_session_factory)]) -> GmailSyncService:
    """The single synchronisation service of this process (one worker only, enforced at startup).

    It owns the active-run registry, so it must be shared by every request; ``reset_gmail_sync_service`` is for tests.
    """
    global _gmail_sync_service
    if _gmail_sync_service is None:
        _gmail_sync_service = GmailSyncService(get_settings(), factory)  # type: ignore[arg-type]
    return _gmail_sync_service


def set_gmail_sync_service(service: GmailSyncService | None) -> None:
    """Install the process-wide service (tests only: a fake Gmail transport, a throw-away database)."""
    global _gmail_sync_service
    _gmail_sync_service = service


def reset_gmail_sync_service() -> None:
    global _gmail_sync_service
    _gmail_sync_service = None


def get_gmail_service(
    store: Annotated[OAuthFlowStore, Depends(get_oauth_flow_store)],
    google: Annotated[GoogleOAuthClient, Depends(get_google_oauth_client)],
    sync: Annotated[GmailSyncService, Depends(get_gmail_sync_service)],
) -> GmailConnectionService:
    return GmailConnectionService(get_settings(), store, google, sync_guard=sync)
