"""Hybrid search endpoint over the indexed file chunks."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas.files import FileFilter, SearchResults
from app.services import embeddings, search

router = APIRouter(prefix="/api/search", tags=["search"])


@router.get("", response_model=SearchResults)
async def search_files(
    q: str = Query(..., min_length=1, max_length=500),
    category: str | None = None,
    city: str | None = None,
    date_from: date | None = Query(None, alias="from"),
    date_to: date | None = Query(None, alias="to"),
    limit: int = Query(10, ge=1, le=50),
    session: AsyncSession = Depends(get_db),
) -> SearchResults:
    """Hybrid (vector + full-text) search, merged with RRF and grouped per file.

    Each hit is one file with its best-matching chunk as snippet.
    """
    filters = FileFilter(
        category=category, city=city, date_from=date_from, date_to=date_to
    )
    try:
        return await search.hybrid_search(session, q, filters, limit)
    except embeddings.EmbeddingError as exc:
        raise HTTPException(status_code=503, detail=f"File search unavailable: {exc}") from exc