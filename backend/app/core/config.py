from functools import lru_cache
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Centralised settings, loaded from environment variables / `.env`."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "App-mobile API"
    app_version: str = "0.1.0"
    debug: bool = False
    database_url: str = "sqlite:///./data/app.db"
    api_prefix: str = "/api/v1"
    cors_origins: Annotated[list[str], NoDecode] = []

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

    # --- Scheduler (in-process; see README for multi-worker caveat) ---
    scheduler_enabled: bool = False
    collection_interval_minutes: int = Field(default=360, ge=60)  # 4 runs/day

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
