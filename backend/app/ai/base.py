import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from typing import Any, ClassVar

import httpx
from pydantic import SecretStr

log = logging.getLogger(__name__)


class AIError(Exception):
    """Base class. Messages never contain credentials or prompt content."""


class AIProviderError(AIError):
    """Network / HTTP failure talking to the AI provider."""


class AIResponseError(AIError):
    """The provider answered, but not with usable, valid JSON."""


class AIProvider(ABC):
    """Interchangeable LLM backend: send a system + user prompt, get raw text back."""

    name: ClassVar[str]
    default_url: ClassVar[str]

    def __init__(
        self,
        *,
        model: str,
        api_key: SecretStr,
        timeout: float = 30.0,
        base_url: str | None = None,
        max_retries: int = 1,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.model = model
        self._api_key = api_key
        self._timeout = timeout
        self._url = base_url or self.default_url
        self._max_retries = max_retries
        self._transport = transport
        self._sleep = sleep

    def __repr__(self) -> str:  # never show the key
        return f"{type(self).__name__}(model={self.model!r})"

    @abstractmethod
    def _request(self, system: str, user: str) -> tuple[dict[str, str], dict[str, Any]]:
        """(headers, JSON body) of the provider-specific request."""

    @abstractmethod
    def _extract_text(self, payload: Any) -> str:
        """Pull the assistant text out of the provider's JSON response."""

    async def complete(self, system: str, user: str) -> str:
        headers, body = self._request(system, user)
        delay = 2.0
        failure = "unknown error"
        async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as client:
            for attempt in range(self._max_retries + 1):
                try:
                    resp = await client.post(self._url, headers=headers, json=body)
                except httpx.TimeoutException:
                    failure = "request timed out"
                except httpx.TransportError as exc:
                    failure = f"network error ({type(exc).__name__})"
                else:
                    code = resp.status_code
                    if code == 429 or code >= 500:
                        failure = f"HTTP {code}"
                    elif code >= 400:  # auth / bad request: retrying cannot help
                        raise AIProviderError(f"{self.name} answered HTTP {code}")
                    else:
                        try:
                            return self._extract_text(resp.json())
                        except (ValueError, KeyError, IndexError, TypeError) as exc:
                            raise AIResponseError(f"{self.name} returned an unexpected payload") from exc
                if attempt < self._max_retries:
                    log.warning("%s: %s, retrying in %.0fs", self.name, failure, delay)
                    await self._sleep(delay)
                    delay = min(delay * 2, 10.0)
        raise AIProviderError(f"{self.name} unavailable: {failure}")

    def _key(self) -> str:
        return self._api_key.get_secret_value()
