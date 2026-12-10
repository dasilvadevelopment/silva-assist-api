"""Request dependencies shared by the routers."""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models.auth import ApiToken
from app.services import auth

bearer = HTTPBearer(auto_error=False, description="Token from POST /api/auth/login")


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=401, detail=detail, headers={"WWW-Authenticate": "Bearer"}
    )


async def token_from_header(
    credentials: HTTPAuthorizationCredentials | None, session: AsyncSession
) -> ApiToken | None:
    """The live token row for an ``Authorization: Bearer`` header, if valid."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        return None
    row = (
        await session.execute(
            select(ApiToken).where(
                ApiToken.token_hash == auth.hash_token(credentials.credentials),
                ApiToken.revoked_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    now = auth.utcnow()
    if row.last_used_at is None or now - row.last_used_at > auth.LAST_USED_RESOLUTION:
        row.last_used_at = now
        await session.commit()
    return row


async def require_token(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    session: AsyncSession = Depends(get_db),
) -> ApiToken:
    """Reject the request with 401 unless it carries a valid, unrevoked token."""
    if credentials is None:
        raise _unauthorized("Not logged in")
    row = await token_from_header(credentials, session)
    if row is None:
        raise _unauthorized("Invalid or expired token — log in again")
    request.state.token = row
    return row
