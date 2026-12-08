"""Application settings loaded from environment variables."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Central application settings.

    Values are read from environment variables (or a local `.env` file)
    and can be overridden per-environment.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Silva Assist API"
    debug: bool = False
    api_v1_prefix: str = "/api/v1"

    # Local LLM server (OpenAI-compatible), proxied by the /api/llm routes.
    llm_base_url: str = "http://100.108.35.113:8080/v1"
    llm_default_model: str = "qwen3.8 27b"
    # Optional; only needed when the LLM server requires an API key.
    llm_api_key: str | None = None
    # Per-request timeout in seconds (also the max gap between stream chunks).
    llm_timeout: float = 300.0


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
