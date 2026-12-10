"""Login and logout for the single configured user."""

from __future__ import annotations

import logging
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_token
from app.core.config import get_settings
from app.core.database import get_db
from app.models.auth import ApiToken
from app.services import auth

router = APIRouter(prefix="/api/auth", tags=["auth"])

logger = logging.getLogger(__name__)


class LoginRequest(BaseModel):
    username: str = Field(max_length=200)
    password: str = Field(max_length=1000)
    #: Label for this login, shown nowhere yet but kept with the token.
    device: str | None = Field(None, max_length=100)


class LoginResponse(BaseModel):
    token: str
    token_type: str = "bearer"
    username: str


class Me(BaseModel):
    username: str
    device: str | None
    logged_in_at: datetime


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.post("/login", response_model=LoginResponse)
async def login(
    body: LoginRequest, request: Request, session: AsyncSession = Depends(get_db)
) -> LoginResponse:
    """Exchange username + password for a long-lived bearer token.

    Failed attempts are limited per client (``AUTH_LOGIN_MAX_ATTEMPTS``
    per ``AUTH_LOGIN_WINDOW_SECONDS``); beyond that the answer is 429 with
    ``Retry-After``.
    """
    key = _client_key(request)
    wait = auth.login_limiter.retry_after(key)
    if wait is not None:
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed logins — try again in {wait} s",
            headers={"Retry-After": str(wait)},
        )
    if not auth.login_configured():
        raise HTTPException(
            status_code=503,
            detail="Login is not set up: set AUTH_USERNAME and AUTH_PASSWORD_HASH in .env",
        )
    if not auth.check_credentials(body.username, body.password):
        auth.login_limiter.failed(key)
        logger.warning("Failed login for %r from %s", body.username, key)
        raise HTTPException(status_code=401, detail="Wrong username or password")

    auth.login_limiter.succeeded(key)
    token = auth.new_token()
    session.add(ApiToken(token_hash=auth.hash_token(token), device=body.device))
    await session.commit()
    logger.info("Login from %s (%s)", key, body.device or "unknown device")
    return LoginResponse(token=token, username=get_settings().auth_username)


@router.post("/logout", status_code=204)
async def logout(
    token: ApiToken = Depends(require_token), session: AsyncSession = Depends(get_db)
) -> None:
    """Revoke the token this request was made with."""
    row = await session.get(ApiToken, token.id)
    if row is not None and row.revoked_at is None:
        row.revoked_at = auth.utcnow()
        await session.commit()


@router.get("/me", response_model=Me)
async def me(token: ApiToken = Depends(require_token)) -> Me:
    """Who is logged in with this token (the app checks its token with it)."""
    return Me(
        username=get_settings().auth_username, device=token.device, logged_in_at=token.created_at
    )
