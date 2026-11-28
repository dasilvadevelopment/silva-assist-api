"""Tests for the root and health check endpoints."""

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_root() -> None:
    """The root endpoint should report the service as ok."""
    response = client.get("/")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["name"] == "Silva Assist API"


def test_health_check() -> None:
    """The health endpoint should report a healthy service."""
    response = client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert data["service"] == "Silva Assist API"


def test_health_check_allows_cross_origin_requests() -> None:
    """Browser-based clients (Expo web target) must be able to read /health."""
    response = client.get("/health", headers={"Origin": "http://localhost:19000"})
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin")


def test_health_check_preflight() -> None:
    """CORS preflight requests from browsers should be accepted."""
    response = client.options(
        "/health",
        headers={
            "Origin": "http://localhost:19000",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert response.status_code == 200
