"""Application entrypoint for the Silva API."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.deps import require_token
from app.api.routes import (
    assistant,
    categories,
    chats,
    files,
    health,
    llm,
    mail,
    notify,
    nutrition,
    planner,
    search,
    training,
    voice,
)
from app.api.routes import auth as auth_routes
from app.core import llm as llm_core
from app.core.config import get_settings
from app.core.database import async_session_factory, dispose_engine
from app.services import auth as auth_service
from app.services import categories as category_service
from app.services import chat_runs, embeddings, ingest, scheduler
from app.services import mail as mail_service
from app.services import training as training_service

logger = logging.getLogger(__name__)

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Startup/shutdown: embeddings, ingest worker and DB pool."""
    # Load the embedding model once, in a threadpool (the first run
    # downloads ~2 GB). A failure is logged loudly but does not crash the
    # API — indexing fails per-file with a clear error until it's fixed.
    await asyncio.to_thread(embeddings.init_embedder)

    if not auth_service.login_configured():
        logger.warning(
            "Login is not set up (AUTH_USERNAME / AUTH_PASSWORD_HASH are empty): "
            "every endpoint except /health answers 401 until it is. Generate a "
            "hash with: uv run python scripts/hash_password.py"
        )

    # Seed the categories table from the CATEGORIES setting (idempotent),
    # so a fresh database gets the defaults and new names are picked up.
    try:
        async with async_session_factory() as session:
            await category_service.ensure_seeded(session)
            await training_service.ensure_seeded(session)
    except Exception:
        logger.exception(
            "Could not seed categories (is the database reachable?) — "
            "classification will fall back to the configured CATEGORIES"
        )

    # Warn early — instead of 404-ing every chat/extraction request — when
    # a configured model is not offered by the LLM server (llama-swap
    # returns 404 for unknown model names).
    try:
        available = await llm_core.list_upstream_models()
        configured = sorted({settings.llm_default_model, settings.extraction_model})
        missing = [name for name in configured if name not in available]
        if missing:
            logger.warning(
                "Configured LLM model(s) %s are NOT offered by the LLM server "
                "(it offers: %s) — chat and extraction requests will fail "
                "with 404 until LLM_DEFAULT_MODEL / LLM_EXTRACTION_MODEL "
                "are fixed",
                missing,
                available,
            )
        else:
            logger.info(
                "LLM server offers %s — configured models %s OK", available, configured
            )
    except Exception:
        logger.warning("Could not fetch /v1/models from the LLM server", exc_info=True)

    # The ingest queue is in-memory: re-enqueue anything left pending or
    # processing by an earlier run (oldest first).
    try:
        await ingest.recover_pending(async_session_factory)
    except Exception:
        logger.exception(
            "Could not recover unfinished files (is the database reachable?) — "
            "pending files will stay pending until the next restart or reprocess"
        )

    # One worker, concurrency 1: the LLM server handles a single request
    # at a time (-np 1), so files are processed strictly sequentially.
    ingest.queue.start(partial(ingest.process_file, async_session_factory))

    # Chat messages still queued by an earlier run get their answers.
    try:
        await chat_runs.recover()
    except Exception:
        logger.exception("Could not resume queued chat messages")

    # Reminders and the daily briefing (one task; see app.services.scheduler).
    background = scheduler.get_scheduler(async_session_factory)
    if settings.scheduler_enabled:
        background.start()

    # Mail download/sync (only when MAIL_ACCOUNTS has mailboxes).
    mail_sync = mail_service.get_syncer(async_session_factory)
    if settings.scheduler_enabled:
        mail_sync.start()

    yield

    await mail_sync.stop()
    await background.stop()
    await ingest.queue.stop()
    await dispose_engine()


app = FastAPI(
    title=settings.app_name,
    description="Backend API for Silva.",
    version="0.1.0",
    debug=settings.debug,
    lifespan=lifespan,
)

# Allow the frontend to call the API cross-origin during development:
# the Expo web dev server (http://localhost:8081, or 8090) and Expo Go
# clients (exp:// — the OS layer does not enforce CORS, but keeping the
# middleware permissive avoids surprises on web). Tighten
# `allow_origins` to the real production origins before deploying.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Open: health and login. Everything else needs the bearer token from
# POST /api/auth/login (file bytes also accept a signed link).
protected = [Depends(require_token)]
app.include_router(health.router)
app.include_router(auth_routes.router)
app.include_router(files.content_router)
app.include_router(voice.audio_router)
app.include_router(llm.router, dependencies=protected)
app.include_router(files.router, dependencies=protected)
app.include_router(categories.router, dependencies=protected)
app.include_router(search.router, dependencies=protected)
app.include_router(chats.router, dependencies=protected)
app.include_router(assistant.router, dependencies=protected)
app.include_router(planner.router, dependencies=protected)
app.include_router(notify.router, dependencies=protected)
app.include_router(voice.router, dependencies=protected)
app.include_router(nutrition.router, dependencies=protected)
app.include_router(training.router, dependencies=protected)
app.include_router(mail.router, dependencies=protected)


@app.get("/")
def root() -> dict[str, str]:
    """Root endpoint with basic service info."""
    return {
        "name": settings.app_name,
        "status": "ok",
        "docs": "/docs",
    }
