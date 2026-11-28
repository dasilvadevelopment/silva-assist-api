"""Health check endpoints."""

from fastapi import APIRouter

from app.core.config import get_settings

router = APIRouter(prefix="/health", tags=["health"])


@router.get("")
def health_check() -> dict[str, str]:
    """Return service health status."""
    settings = get_settings()
    return {"status": "healthy", "service": settings.app_name}
