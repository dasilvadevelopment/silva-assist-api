"""Application entrypoint for the Silva Assist API."""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import health, llm
from app.core.config import get_settings

settings = get_settings()

app = FastAPI(
    title=settings.app_name,
    description="Backend API for Silva Assist.",
    version="0.1.0",
    debug=settings.debug,
)

# Allow the frontend (e.g. the Expo web target running in a browser) to
# call the API cross-origin during development. Tighten `allow_origins`
# to the real production origins before deploying.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)
app.include_router(llm.router)


@app.get("/")
def root() -> dict[str, str]:
    """Root endpoint with basic service info."""
    return {
        "name": settings.app_name,
        "status": "ok",
        "docs": "/docs",
    }
