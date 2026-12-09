"""Application entrypoint for the Silva Assist API."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import categories, files, health, llm, search
from app.core import llm as llm_core
from app.core.config import get_settings
from app.core.database import async_session_factory, dispose_engine
from app.services import categories as category_service
from app.services import embeddings, ingest

logger = logging.getLogger(__name__)

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Startup/shutdown: embeddings, ingest worker and DB pool."""
    # Load the embedding model once, in a threadpool (the first run
    # downloads ~2 GB). A failure is logged loudly but does not crash the
    # API — indexing fails per-file with a clear error until it's fixed.
    await asyncio.to_thread(embeddings.init_embedder)

    # Seed the categories table from the CATEGORIES setting (idempotent),
    # so a fresh database gets the defaults and new names are picked up.
    try:
        async with async_session_factory() as session:
            await category_service.ensure_seeded(session)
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

    yield

    await ingest.queue.stop()
    await dispose_engine()


app = FastAPI(
    title=settings.app_name,
    description="Backend API for Silva Assist.",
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

app.include_router(health.router)
app.include_router(llm.router)
app.include_router(files.router)
app.include_router(categories.router)
app.include_router(search.router)


@app.get("/")
def root() -> dict[str, str]:
    """Root endpoint with basic service info."""
    return {
        "name": settings.app_name,
        "status": "ok",
        "docs": "/docs",
    }
