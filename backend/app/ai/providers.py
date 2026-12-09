from typing import Any, ClassVar

from .base import AIProvider


class AnthropicProvider(AIProvider):
    name: ClassVar[str] = "anthropic"
    default_url: ClassVar[str] = "https://api.anthropic.com/v1/messages"

    def _request(self, system: str, user: str) -> tuple[dict[str, str], dict[str, Any]]:
        headers = {"x-api-key": self._key(), "anthropic-version": "2023-06-01",
                   "content-type": "application/json"}
        body = {"model": self.model, "max_tokens": 1500, "system": system,
                "messages": [{"role": "user", "content": user}]}
        return headers, body

    def _extract_text(self, payload: Any) -> str:
        return "".join(b["text"] for b in payload["content"] if b.get("type") == "text")


class _OpenAICompatible(AIProvider):
    def _request(self, system: str, user: str) -> tuple[dict[str, str], dict[str, Any]]:
        headers = {"Authorization": f"Bearer {self._key()}", "content-type": "application/json"}
        body = {"model": self.model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "response_format": {"type": "json_object"}}
        return headers, body

    def _extract_text(self, payload: Any) -> str:
        content = payload["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            raise TypeError("content is not text")
        return content


class OpenAIProvider(_OpenAICompatible):
    name: ClassVar[str] = "openai"
    default_url: ClassVar[str] = "https://api.openai.com/v1/chat/completions"


class GroqProvider(_OpenAICompatible):
    name: ClassVar[str] = "groq"
    default_url: ClassVar[str] = "https://api.groq.com/openai/v1/chat/completions"


PROVIDERS: dict[str, type[AIProvider]] = {
    AnthropicProvider.name: AnthropicProvider,
    OpenAIProvider.name: OpenAIProvider,
    GroqProvider.name: GroqProvider,
}
