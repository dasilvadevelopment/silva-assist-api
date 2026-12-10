"""Hybrid search (vector + full text) and aggregate stats over files.

Retrieval combines pgvector cosine similarity on the chunk embeddings
with Postgres full-text search on the chunks' tsvector, merges the two
ranked lists with Reciprocal Rank Fusion and groups the result per file
(the best-scoring chunk becomes the snippet).

The aggregation side (``compute_stats``) answers "how much / how many"
questions straight from the structured columns — no LLM involved.
"""

from __future__ import annotations

import asyncio
import logging
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.files import File, FileChunk, FileStatus
from app.schemas.files import FileFilter, FileStats, SearchHit, SearchResults, StatsGroup

logger = logging.getLogger(__name__)

# Reciprocal Rank Fusion constant (the standard value from the paper).
RRF_K = 60
# Snippet length for search hits; the RAG context reuses the same text.
SNIPPET_CHARS = 800


def _filter_conditions(filters: FileFilter | None) -> list:
    """WHERE conditions for the shared FileFilter, on the files table."""
    conditions = []
    if filters is None:
        return conditions
    if filters.category:
        # A top-level category also matches its subcategories.
        conditions.append(
            or_(
                File.category == filters.category,
                File.category.startswith(f"{filters.category}/", autoescape=True),
            )
        )
    if filters.city:
        conditions.append(File.location_city == filters.city)
    if filters.date_from:
        conditions.append(File.document_date >= filters.date_from)
    if filters.date_to:
        conditions.append(File.document_date <= filters.date_to)
    return conditions


def _rrf_scores(
    vector_ids: list[uuid.UUID], fts_ids: list[uuid.UUID]
) -> dict[uuid.UUID, float]:
    """Reciprocal Rank Fusion over two ranked chunk-id lists.

    A chunk that appears in both lists scores higher than one that appears
    in only one — the fusion's whole point.
    """
    scores: dict[uuid.UUID, float] = {}
    for ranked in (vector_ids, fts_ids):
        for rank, chunk_id in enumerate(ranked, start=1):
            scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank)
    return scores


def _make_snippet(content: str) -> str:
    """Collapse whitespace and truncate the chunk to the snippet size."""
    text = " ".join(content.split())
    if len(text) <= SNIPPET_CHARS:
        return text
    return text[:SNIPPET_CHARS].rstrip() + "…"


async def hybrid_search(
    session: AsyncSession,
    query: str,
    filters: FileFilter | None = None,
    limit: int = 10,
) -> SearchResults:
    """Hybrid vector + full-text search, merged with RRF and grouped per file.

    Both retrieval legs run against the same metadata filters and each
    fetches a few times ``limit`` candidates so the fusion has room to
    reorder. The result keeps at most one hit per file (the
    best-scoring chunk) and at most ``limit`` files.

    Raises ``app.services.embeddings.EmbeddingError`` when the embedding
    model is not loaded; callers turn that into a 503.
    """
    from app.services import embeddings

    query = query.strip()
    if not query:
        return SearchResults(query=query, results=[])

    embedder = embeddings.get_embedder()
    query_vector = await asyncio.to_thread(embedder.embed_query, query)

    conditions = _filter_conditions(filters)
    candidates = max(30, limit * 3)

    # Vector leg: cosine distance on the pgvector column (HNSW index).
    distance = FileChunk.embedding.cosine_distance(query_vector)
    vector_rows = (
        await session.execute(
            select(FileChunk, File, distance.label("distance"))
            .join(File, File.id == FileChunk.file_id)
            .where(*conditions)
            .order_by(distance)
            .limit(candidates)
        )
    ).all()

    # Full-text leg: 'simple' config (Dutch + English), GIN-indexed column.
    tsquery = func.plainto_tsquery("simple", query)
    rank = func.ts_rank(FileChunk.search_vector, tsquery).label("rank")
    fts_rows = (
        await session.execute(
            select(FileChunk, File, rank)
            .join(File, File.id == FileChunk.file_id)
            .where(FileChunk.search_vector.op("@@")(tsquery), *conditions)
            .order_by(rank.desc())
            .limit(candidates)
        )
    ).all()

    chunks = {row[0].id: row for row in (*vector_rows, *fts_rows)}
    scores = _rrf_scores(
        [row[0].id for row in vector_rows], [row[0].id for row in fts_rows]
    )

    hits: list[SearchHit] = []
    seen_files: set[uuid.UUID] = set()
    for chunk_id, score in sorted(scores.items(), key=lambda item: item[1], reverse=True):
        chunk, file_record, _ = chunks[chunk_id]
        if file_record.id in seen_files:
            continue  # one hit per file: the best chunk wins
        seen_files.add(file_record.id)
        hits.append(
            SearchHit(
                file_id=file_record.id,
                filename=file_record.original_filename,
                category=file_record.category,
                city=file_record.location_city,
                document_date=file_record.document_date,
                merchant=file_record.merchant,
                total_amount=file_record.total_amount,
                currency=file_record.currency,
                chunk_index=chunk.chunk_index,
                snippet=_make_snippet(chunk.content),
                score=round(score, 6),
            )
        )
        if len(hits) >= limit:
            break

    logger.info(
        "Search %r: %d vector + %d full-text candidates → %d file hits",
        query,
        len(vector_rows),
        len(fts_rows),
        len(hits),
    )
    return SearchResults(query=query, results=hits)


async def compute_stats(
    session: AsyncSession, filters: FileFilter | None = None
) -> FileStats:
    """Count + summed amount, overall and grouped by category/city/month.

    Only files that made it through the pipeline (``done`` or
    ``needs_review``) are counted: pending/failed rows carry no reliable
    data yet. Amounts of different currencies are summed as-is — keeping
    it simple, per the spec.
    """
    conditions = [
        File.status.in_([FileStatus.DONE.value, FileStatus.NEEDS_REVIEW.value]),
        *_filter_conditions(filters),
    ]

    overall_count, overall_total = (
        await session.execute(
            select(func.count(File.id), func.sum(File.total_amount)).where(*conditions)
        )
    ).one()

    async def _grouped(column) -> list[StatsGroup]:
        rows = (
            await session.execute(
                select(column, func.count(File.id), func.sum(File.total_amount))
                .where(*conditions, column.is_not(None))
                .group_by(column)
                .order_by(func.count(File.id).desc())
            )
        ).all()
        return [
            StatsGroup(value=str(value), count=count, total_amount=total)
            for value, count, total in rows
        ]

    month = func.to_char(File.document_date, "YYYY-MM")
    month_rows = (
        await session.execute(
            select(month.label("month"), func.count(File.id), func.sum(File.total_amount))
            .where(*conditions, File.document_date.is_not(None))
            .group_by(month)
            .order_by(month)
        )
    ).all()

    return FileStats(
        overall_count=overall_count,
        overall_total=overall_total,
        by_category=await _grouped(File.category),
        by_city=await _grouped(File.location_city),
        by_month=[
            StatsGroup(value=value, count=count, total_amount=total)
            for value, count, total in month_rows
        ],
    )