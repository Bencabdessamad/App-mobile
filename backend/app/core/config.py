from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.gmail.crypto import InvalidKeyError, parse_key

BASE_DIR = Path(__file__).resolve().parents[2]
MIN_API_TOKEN_LENGTH = 32
# Path (relative to API_PREFIX) of the OAuth callback route. The redirect URI registered in Google Cloud Console
# must be exactly <scheme>://<host>:<port><API_PREFIX><this>: it is checked against the mounted route at startup.
GMAIL_OAUTH_CALLBACK_SUFFIX = "/gmail/oauth/callback"
DEFAULT_GMAIL_REDIRECT_URI = "http://localhost:8000/api/v1" + GMAIL_OAUTH_CALLBACK_SUFFIX
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]"}


class Settings(BaseSettings):
    """Centralised settings, loaded from environment variables / `.env`."""

    # hide_input_in_errors: a rejected secret must never be echoed back in a validation error / traceback.
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

    app_name: str = "App-mobile API"
    app_version: str = "0.1.0"
    debug: bool = False
    database_url: str = "sqlite:///./data/app.db"
    api_prefix: str = "/api/v1"
    cors_origins: Annotated[list[str], NoDecode] = []

    # --- Security: JobHunter has a single user, protected by a single personal API token ---
    # Without it every private route answers 503 (fail closed). Generate one with:
    #   python -c "import secrets; print(secrets.token_urlsafe(32))"
    api_access_token: SecretStr | None = None

    # --- Gmail (J0: configuration and encryption only; no Google access yet) ---
    gmail_enabled: bool = False
    # AES-256 key (base64 of 32 random bytes) protecting the stored Gmail refresh token. Generate with:
    #   python -m app.gmail.crypto
    gmail_token_encryption_key: SecretStr | None = None
    # --- Gmail OAuth (J2): Google Cloud "Web application" client; secrets only in the private .env ---
    gmail_oauth_client_id: str | None = None
    gmail_oauth_client_secret: SecretStr | None = None
    # Must match, character for character, an "Authorized redirect URI" of the OAuth client in Google Cloud
    # Console, and the callback route actually mounted by this app (checked when GMAIL_ENABLED=true).
    gmail_oauth_redirect_uri: str = DEFAULT_GMAIL_REDIRECT_URI
    # Optional: refuse (and revoke) any Google account other than this one.
    gmail_expected_email: str | None = None
    gmail_oauth_flow_ttl_seconds: int = Field(default=600, ge=60, le=900)

    # --- Gmail synchronisation (J3a): read-only, INBOX only, bounded window ---
    gmail_sync_initial_days: int = Field(default=30, ge=1, le=365)
    gmail_sync_initial_max_messages: int = Field(default=200, ge=1, le=2000)
    gmail_sync_preview_chars: int = Field(default=4000, ge=200, le=10000)
    gmail_sync_max_message_bytes: int = Field(default=2_000_000, ge=100_000, le=10_000_000)
    gmail_sync_page_size: int = Field(default=100, ge=10, le=500)
    gmail_sync_concurrency: int = Field(default=4, ge=1, le=8)
    gmail_sync_max_retries: int = Field(default=3, ge=0, le=6)  # retries after the first attempt
    gmail_sync_retry_base_seconds: float = Field(default=1.0, ge=0, le=60)
    gmail_sync_retry_max_seconds: float = Field(default=30.0, ge=0, le=300)
    gmail_sync_run_timeout_seconds: float = Field(default=600.0, ge=30, le=3600)
    gmail_sync_batch_size: int = Field(default=25, ge=1, le=100)
    gmail_sync_cancel_wait_seconds: float = Field(default=30.0, ge=1, le=300)
    gmail_sync_periodic_enabled: bool = False  # J3c-3: a dedicated asyncio loop, off unless asked for
    gmail_sync_interval_minutes: int = Field(default=30, ge=10, le=1440)

    # --- Outbound HTTP (all connectors) ---
    http_timeout_seconds: float = Field(default=15.0, gt=0, le=120)
    http_max_retries: int = Field(default=2, ge=0, le=5)  # retries after the first attempt
    http_backoff_base_seconds: float = Field(default=20.0, ge=0, le=300)
    http_backoff_max_seconds: float = Field(default=60.0, ge=0, le=600)

    # --- Remotive (https://github.com/remotive-com/remote-jobs-api) ---
    remotive_enabled: bool = True
    remotive_base_url: str = "https://remotive.com/api/remote-jobs"
    # Remotive blocks > 2 requests/minute and advises max 4 collections/day.
    remotive_min_request_interval_seconds: float = Field(default=30.0, ge=0)

    # --- Collection ---
    collection_max_jobs_per_run: int = Field(default=500, ge=1, le=5000)
    collection_stale_after_minutes: int = Field(default=30, ge=1)

    # --- Profile ---
    master_cv_path: Path = BASE_DIR / "data" / "master_cv.json"

    # --- AI (optional: without it, deterministic scoring is used) ---
    ai_provider: Literal["none", "anthropic", "openai", "groq"] = "none"
    ai_model: str | None = None  # no default: models are chosen by the operator
    ai_api_key: SecretStr | None = None  # never logged / returned by the API
    ai_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    ai_base_url: str | None = None  # optional full endpoint override (proxy / gateway)
    ai_max_retries: int = Field(default=1, ge=0, le=3)

    # --- Scoring ---
    scoring_batch_max_jobs: int = Field(default=50, ge=1, le=200)
    scoring_batch_time_budget_seconds: float = Field(default=90.0, gt=0, le=900)
    scoring_ai_concurrency: int = Field(default=3, ge=1, le=10)
    scoring_ai_retry_minutes: int = Field(default=60, ge=1)  # wait before retrying after an AI failure

    # --- Scheduler (in-process; see README for multi-worker caveat) ---
    scheduler_enabled: bool = False
    collection_interval_minutes: int = Field(default=360, ge=60)  # 4 runs/day

    @field_validator(
        "api_access_token", "gmail_token_encryption_key", "gmail_oauth_client_secret",
        "gmail_oauth_client_id", "gmail_expected_email", mode="before",
    )
    @classmethod
    def _blank_secret_is_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("api_access_token")
    @classmethod
    def _strong_api_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            token = value.get_secret_value()
            if len(token) < MIN_API_TOKEN_LENGTH or any(c.isspace() for c in token):
                raise ValueError(
                    f"API_ACCESS_TOKEN must be at least {MIN_API_TOKEN_LENGTH} characters with no whitespace"
                )
        return value

    @field_validator("gmail_token_encryption_key")
    @classmethod
    def _valid_encryption_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            try:
                parse_key(value.get_secret_value())
            except InvalidKeyError as exc:
                raise ValueError(f"GMAIL_TOKEN_ENCRYPTION_KEY is invalid: {exc}") from None
        return value

    @model_validator(mode="after")
    def _gmail_requires_secrets(self) -> "Settings":
        if self.gmail_enabled and self.gmail_token_encryption_key is None:
            raise ValueError("GMAIL_ENABLED=true requires GMAIL_TOKEN_ENCRYPTION_KEY")
        if self.gmail_enabled and self.api_access_token is None:
            raise ValueError("GMAIL_ENABLED=true requires API_ACCESS_TOKEN (the API must be protected)")
        if self.gmail_enabled and (self.gmail_oauth_client_id is None or self.gmail_oauth_client_secret is None):
            raise ValueError("GMAIL_ENABLED=true requires GMAIL_OAUTH_CLIENT_ID and GMAIL_OAUTH_CLIENT_SECRET")
        if self.gmail_sync_periodic_enabled and not self.gmail_enabled:
            raise ValueError("GMAIL_SYNC_PERIODIC_ENABLED=true requires GMAIL_ENABLED=true")
        if self.gmail_enabled:
            self._check_redirect_uri()
        return self

    @property
    def gmail_callback_path(self) -> str:
        """Path of the OAuth callback route as mounted by the application."""
        return self.api_prefix.rstrip("/") + GMAIL_OAUTH_CALLBACK_SUFFIX

    def _check_redirect_uri(self) -> None:
        uri = self.gmail_oauth_redirect_uri
        parts = urlsplit(uri)
        try:
            _ = parts.port  # raises on an invalid port
        except ValueError:
            raise ValueError("GMAIL_OAUTH_REDIRECT_URI has an invalid port") from None
        host = (parts.hostname or "").lower()
        host_key = f"[{host}]" if ":" in host else host
        if parts.scheme not in ("http", "https") or not host:
            raise ValueError("GMAIL_OAUTH_REDIRECT_URI must be an absolute http(s) URL")
        if parts.scheme == "http" and host_key not in _LOCAL_HOSTS:
            raise ValueError("GMAIL_OAUTH_REDIRECT_URI may use http only for localhost, 127.0.0.1 or [::1]")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("GMAIL_OAUTH_REDIRECT_URI must not contain credentials, a query or a fragment")
        if parts.path != self.gmail_callback_path:
            raise ValueError(
                "GMAIL_OAUTH_REDIRECT_URI path must be exactly the mounted callback route "
                f"{self.gmail_callback_path} (API_PREFIX is {self.api_prefix})"
            )

    @field_validator("ai_api_key", "ai_model", "ai_base_url", mode="before")
    @classmethod
    def _blank_is_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @property
    def ai_config_problem(self) -> str | None:
        """Why AI is not usable (None if configured, or deliberately off)."""
        if self.ai_provider == "none":
            return "AI_PROVIDER is not set"
        if not self.ai_model:
            return "AI_MODEL is not set"
        if self.ai_api_key is None:
            return "AI_API_KEY is not set"
        return None

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped.startswith("["):
                import json

                return json.loads(stripped)
            return [o.strip() for o in stripped.split(",") if o.strip()]
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
