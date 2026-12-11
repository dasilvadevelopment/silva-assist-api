"""Application settings loaded from environment variables."""

from functools import lru_cache
from pathlib import Path
from typing import Any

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

    app_name: str = "Silva API"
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
    categories: str = "bills,receipts,invoices,documents,manuals,photos"
    # Files classified with lower confidence stay in _inbox for review.
    classify_min_confidence: float = 0.6
    # Maximum accepted upload size in megabytes.
    max_upload_mb: int = 25
    # Number of matching files the "use_files" chat retrieves as sources.
    rag_max_sources: int = 6

    # Timezone for "today", dates in prompts and (later) reminders.
    timezone: str = "Europe/Amsterdam"

    # Saved chats. When the unsummarised part of a chat grows beyond
    # CHAT_CONTEXT_CHARS (~4 chars per token), the oldest messages are
    # folded into the chat's running summary; the newest CHAT_KEEP_RECENT
    # messages are always sent verbatim.
    chat_context_chars: int = 24000
    chat_keep_recent: int = 8
    # Recall across chats: up to CHAT_RECALL_LIMIT earlier turns (from other
    # chats) whose similarity to the new message is at least
    # CHAT_RECALL_MIN_SCORE (cosine, 0..1) are given to the model.
    chat_recall_limit: int = 4
    chat_recall_min_score: float = 0.82

    # Login (single user). Generate the hash with
    # `uv run python scripts/hash_password.py`. Without a hash nobody can
    # log in and every protected endpoint answers 401.
    auth_username: str = ""
    auth_password_hash: str = ""
    # Failed logins allowed per client within the window before 429.
    auth_login_max_attempts: int = 5
    auth_login_window_seconds: int = 300
    # Key for signed file-content links; derived from the password hash
    # when unset (changing the password then invalidates open links).
    auth_signing_key: str | None = None
    # How long a signed content link (thumbnails, "Open original") works.
    auth_content_link_minutes: int = 60

    # Tool-calling chat: at most this many model rounds per answer (each
    # round may call tools; the last one must answer).
    agent_max_rounds: int = 6
    # Only deleting asks for confirmation in the chat; adding and changing
    # (todos, events, memories, moving files) happen right away.
    confirm_only_deletes: bool = True
    # Characters of a tool result sent back to the model.
    agent_tool_result_chars: int = 8000

    # Personal memory: all memories go into the system prompt while there
    # are at most MEMORY_PROMPT_ALL; beyond that the MEMORY_PROMPT_TOP most
    # similar to the user's message.
    memory_prompt_all: int = 30
    memory_prompt_top: int = 15

    # Web search through the self-hosted SearXNG (JSON output must be
    # enabled in its settings.yml: search.formats includes "json").
    searxng_url: str = "https://searxng.taile3e54e.ts.net"
    web_search_results: int = 5
    # Readable text of a fetched page is cut to this many characters.
    web_fetch_max_chars: int = 6000
    web_timeout: float = 20.0

    # Todos and calendar via CalDAV (Nextcloud): use a Nextcloud app
    # password. Todos go into the CALDAV_TODO_LIST task list (created when
    # missing); new events into CALDAV_DEFAULT_CALENDAR (empty: the first
    # calendar that holds events). Empty URL: planning tools are disabled.
    caldav_url: str = ""
    caldav_username: str = ""
    caldav_app_password: str = ""
    caldav_todo_list: str = "Silva"
    caldav_default_calendar: str = ""
    caldav_timeout: float = 30.0

    # Notifications. Silva's own notifications use UnifiedPush (Web Push
    # with VAPID) through the distributor app on the phone (e.g. ntfy).
    # The VAPID key pair is generated and stored in the database on first
    # start unless set here. VAPID_SUBJECT is a mailto: or https: contact.
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    vapid_subject: str = "mailto:silva@localhost"
    # Optional plain ntfy topic as well (works without the app build):
    # e.g. NTFY_URL=https://ntfy.sh NTFY_TOPIC=some-secret-topic.
    ntfy_url: str = ""
    ntfy_topic: str = ""
    ntfy_token: str = ""

    # Scheduler (reminders and the daily briefing), in TIMEZONE.
    scheduler_enabled: bool = True
    # Date-only todos are reminded at this time on their due day.
    reminder_date_only_time: str = "09:00"
    # Timed events are reminded this many minutes before they start.
    event_reminder_minutes: int = 30
    # A reminder missed by more than this (API was down) is skipped.
    reminder_grace_minutes: int = 30
    # Daily briefing time; empty disables it.
    briefing_time: str = "07:30"
    briefing_language: str = "English"

    # Voice. Speech-to-text with faster-whisper and text-to-speech with
    # Piper, both on the CPU; models are downloaded on first use into
    # VOICE_MODEL_DIR (whisper "small" ≈ 480 MB, each Piper voice ≈ 60 MB).
    voice_enabled: bool = True
    voice_model_dir: str = "data/models"
    # tiny / base / small / medium / large-v3 (bigger = better but slower).
    whisper_model: str = "small"
    whisper_compute_type: str = "int8"
    # Languages to choose between (whisper's best guess among these).
    voice_languages: str = "nl,en"
    # Piper voices per language, first one that downloads wins.
    piper_voice_nl: str = "nl_NL-pim-medium,nl_BE-rdh-medium"
    piper_voice_en: str = "en_US-lessac-medium,en_GB-alba-medium"
    voice_max_upload_mb: int = 25
    voice_max_speak_chars: int = 3000

    # Mail (IMAP): a JSON list of mailboxes, e.g.
    # MAIL_ACCOUNTS='[{"name": "gmail", "address": "me@gmail.com",
    #   "host": "imap.gmail.com", "username": "me@gmail.com",
    #   "password": "<app password>"},
    #  {"name": "proton", "address": "me@proton.me", "host": "192.168.0.x",
    #   "port": 143, "security": "starttls", "verify_tls": false,
    #   "username": "me@proton.me", "password": "<bridge password>"}]'
    # Silva only reads (never deletes or moves mail on the server).
    mail_accounts: list[dict[str, Any]] = []
    # Where the downloaded .eml files go (default: <STORAGE_ROOT>/_mail).
    mail_dir: str = ""
    mail_sync_minutes: int = 5
    # Messages downloaded per mailbox per round (new mail first, then
    # older mail until everything is in).
    mail_batch_size: int = 200
    # File document attachments (PDFs, scans) like uploads.
    mail_file_attachments: bool = True
    # Push a notification for new mail Silva judges important.
    mail_notify: bool = True

    @property
    def mail_path(self) -> Path:
        return Path(self.mail_dir) if self.mail_dir else self.storage_path / "_mail"

    @property
    def caldav_configured(self) -> bool:
        return bool(self.caldav_url and self.caldav_username and self.caldav_app_password)

    @property
    def category_list(self) -> list[str]:
        """The configured categories as a list."""
        return [c.strip() for c in self.categories.split(",") if c.strip()]

    @property
    def extraction_model(self) -> str:
        """Model for structured extraction calls (falls back to the default)."""
        return self.llm_extraction_model or self.llm_default_model

    @property
    def voice_language_list(self) -> list[str]:
        return [lang.strip() for lang in self.voice_languages.split(",") if lang.strip()]

    @property
    def storage_path(self) -> Path:
        """STORAGE_ROOT as a Path."""
        return Path(self.storage_root)


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
