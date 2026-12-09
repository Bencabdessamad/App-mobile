import logging
from typing import Any

import httpx

from app.core.config import Settings

from .analyzer import AIAnalyzer
from .providers import PROVIDERS

log = logging.getLogger(__name__)


def build_analyzer(
    settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None
) -> AIAnalyzer | None:
    """Return an analyzer, or None when AI is off / not fully configured (deterministic mode)."""
    problem = settings.ai_config_problem
    if problem is not None:
        if settings.ai_provider != "none":
            log.warning("AI scoring disabled: %s", problem)
        return None
    base = settings.ai_base_url
    if base and not (base.startswith("https://") or base.startswith(("http://localhost", "http://127.0.0.1"))):
        log.warning("AI scoring disabled: AI_BASE_URL must use https")
        return None
    assert settings.ai_model is not None and settings.ai_api_key is not None
    provider = PROVIDERS[settings.ai_provider](
        model=settings.ai_model, api_key=settings.ai_api_key, timeout=settings.ai_timeout_seconds,
        base_url=base, max_retries=settings.ai_max_retries, transport=transport,
    )
    return AIAnalyzer(provider, settings.ai_timeout_seconds)


def ai_status(settings: Settings) -> dict[str, Any]:
    """Public, secret-free description of the AI configuration."""
    problem = settings.ai_config_problem
    return {
        "provider": settings.ai_provider,
        "model": settings.ai_model if problem is None else None,
        "configured": problem is None,
        "reason": problem,
    }
