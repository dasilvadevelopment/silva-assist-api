"""Application settings loaded from environment variables."""

from functools import lru_cache
from pathlib import Path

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
    # Model ids must match what the server offers (GET /v1/models);
    # llama-swap returns 404 for unknown names. The dev server currently
    # serves "qwen4" (vision, loaded) and "qwen27".
    llm_base_url: str = "http://100.108.35.113:8080/v1"
    llm_default_model: str = "qwen4"
    # Optional; only needed when the LLM server requires an API key.
    llm_api_key: str | None = None
    # Per-request timeout in seconds (also the max gap between stream chunks).
    llm_timeout: float = 300.0
    # Model used for structured document extraction. Falls back to
    # LLM_DEFAULT_MODEL when unset, so extraction can be pointed at a
    # different (e.g. vision) model without code changes.
    llm_extraction_model: str | None = None
    # When false, images are OCR'd with Tesseract instead of being sent
    # to a vision model.
    llm_vision_enabled: bool = True

    # Async PostgreSQL database (asyncpg driver).
    database_url: str = "postgresql+asyncpg://silva:silva@localhost:5432/silva"

    # Root directory for uploaded files. Dev default is relative to the
    # project; production uses the ZFS dataset (e.g. /datapool/silva).
    storage_root: str = "./data/files"

    # Embedding model for RAG (multilingual e5-large, 1024 dimensions).
    embedding_model: str = "intfloat/multilingual-e5-large"

    # Comma-separated list of allowed document categories.
    categories: str = "bills,receipts,invoices,documents,manuals,photos,other"
    # Files classified with lower confidence stay in _inbox for review.
    classify_min_confidence: float = 0.6
    # Maximum accepted upload size in megabytes.
    max_upload_mb: int = 25
    # Number of matching files the "use_files" chat retrieves as sources.
    rag_max_sources: int = 6

    @property
    def category_list(self) -> list[str]:
        """The configured categories as a list."""
        return [c.strip() for c in self.categories.split(",") if c.strip()]

    @property
    def extraction_model(self) -> str:
        """Model for structured extraction calls (falls back to the default)."""
        return self.llm_extraction_model or self.llm_default_model

    @property
    def storage_path(self) -> Path:
        """STORAGE_ROOT as a Path."""
        return Path(self.storage_root)


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
