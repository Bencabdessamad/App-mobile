from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=BASE_DIR / ".env", extra="ignore")

    db_path: Path = BASE_DIR / "data" / "app.db"
    output_dir: Path = BASE_DIR / "output"
    master_cv_path: Path = BASE_DIR / "data" / "master_cv.json"

    scrape_keywords: str = "java,spring boot,appian,fastapi,integration"
    scrape_interval_minutes: int = 60

    gmail_credentials_path: Path = BASE_DIR / "credentials.json"
    gmail_token_path: Path = BASE_DIR / "token.json"
    gmail_query: str = "newer_than:14d (candidature OR application OR entretien OR interview)"
    gmail_interval_minutes: int = 30

    @property
    def keywords(self) -> list[str]:
        return [k.strip() for k in self.scrape_keywords.split(",") if k.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
