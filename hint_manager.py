from functools import lru_cache
from typing import Optional

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=False,
        extra="ignore",
    )

    openai_model: str
    openai_temperature: float = 0
    openai_api_key: str

    api_key: str
    chroma_api_key: Optional[str]
    chroma_tenant: Optional[str]
    chroma_database: Optional[str]
    redis_url: Optional[str]
    redis_max_connections: Optional[int]
    session_ttl: Optional[int]
    message_history_limit: Optional[int]


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()
