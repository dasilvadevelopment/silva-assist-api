"""Category management endpoints (GET/PATCH/DELETE /api/categories).

Categories live in the database and drive the ingest classifier: the
classifier receives the live list with descriptions and may reuse an
existing category or propose a new one (which lands as ``needs_review``
until a user approves it via ``PATCH /api/files/{id}``).
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.models.files import Category
from app.schemas.files import CategoryOut, CategoryPatch
from app.services import categories as category_service

router = APIRouter(prefix="/api/categories", tags=["categories"])

logger = logging.getLogger(__name__)


def _http_error(exc: category_service.CategoryError) -> HTTPException:
    """Map a service error to a status code: unknown category → 404."""
    message = str(exc)
    status = 404 if "does not exist" in message else 409
    return HTTPException(status_code=status, detail=message)


@router.get("", response_model=list[CategoryOut])
async def list_categories(session: AsyncSession = Depends(get_db)) -> list[CategoryOut]:
    """All categories with their descriptions (seeded + user-created)."""
    rows = await category_service.list_categories(session)
    return [CategoryOut(name=name, description=description) for name, description in rows]


@router.patch("/{name}", response_model=CategoryOut)
async def patch_category(
    name: str,
    patch: CategoryPatch,
    session: AsyncSession = Depends(get_db),
) -> CategoryOut:
    """Rename and/or re-describe a category.

    Renaming moves every file of the category to the new directory on
    disk, updates their records and indexes the files again. Returns the
    category under its (possibly new) name.
    """
    if patch.name is None and patch.description is None:
        raise HTTPException(
            status_code=422, detail="Nothing to update: provide name and/or description"
        )
    try:
        old, new, moved = await category_service.rename_category(
            session, name, patch.name, patch.description
        )
    except category_service.CategoryError as exc:
        raise _http_error(exc) from exc

    row = (
        await session.execute(select(Category).where(Category.name == new))
    ).scalar_one()
    logger.info("Patched category %r → %r (%d file(s) moved)", old, new, moved)
    return CategoryOut(name=row.name, description=row.description or "")


@router.delete("/{name}", status_code=204)
async def delete_category(name: str, session: AsyncSession = Depends(get_db)) -> None:
    """Delete a category. Refused while files still reference it (409)."""
    try:
        await category_service.delete_category(session, name)
    except category_service.CategoryError as exc:
        raise _http_error(exc) from exc