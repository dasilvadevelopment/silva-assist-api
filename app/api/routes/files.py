"""File upload, listing, correction and deletion endpoints."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import date
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile
from fastapi import File as FileField
from fastapi.responses import FileResponse
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import async_session_factory, get_db
from app.models.files import Category, File, FileChunk, FileStatus
from app.schemas.files import (
    FacetBucket,
    FileFacets,
    FileFilter,
    FileList,
    FileOut,
    FilePatch,
    FileStats,
    UploadResult,
)
from app.services import categories as category_service
from app.services import ingest, search, storage

router = APIRouter(prefix="/api/files", tags=["files"])

logger = logging.getLogger(__name__)

# Accepted upload types and the extension used when storing them. The
# original bytes are always stored untouched (HEIC included); conversion
# to JPEG only happens in memory when sending to a vision model.
ALLOWED_TYPES: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/heic": ".heic",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "text/markdown": ".md",
}


def _resolve_stored_path(file_record: File) -> Path:
    """Absolute path of a stored file, guarded against path traversal."""
    settings = get_settings()
    root = settings.storage_path.resolve()
    path = (root / file_record.stored_path).resolve()
    if not path.is_relative_to(root):
        raise HTTPException(status_code=400, detail="Invalid stored path")
    return path


@router.post("", response_model=list[UploadResult], status_code=201)
async def upload_files(
    files: list[UploadFile] = FileField(..., description="One or more files to ingest"),
    session: AsyncSession = Depends(get_db),
) -> list[UploadResult]:
    """Upload files for ingestion.

    Validates size and type, deduplicates on sha256 (returning the
    existing record — except for failed files, which are re-queued),
    stores the original in ``_inbox`` and returns immediately with the id
    and status. Processing happens in the background worker.
    """
    settings = get_settings()
    max_bytes = settings.max_upload_mb * 1024 * 1024
    results: list[UploadResult] = []

    for upload in files:
        mime_type = (upload.content_type or "").split(";")[0].strip().lower()
        if mime_type not in ALLOWED_TYPES:
            raise HTTPException(
                status_code=415,
                detail=(
                    f"Unsupported file type {mime_type or 'unknown'!r} for "
                    f"{upload.filename!r}; accepted: {', '.join(sorted(ALLOWED_TYPES))}"
                ),
            )

        data = await upload.read()
        if len(data) > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"{upload.filename!r} is {len(data)} bytes; max is {max_bytes}",
            )

        sha256 = ingest.compute_sha256(data)

        # Dedupe: return the existing record for identical bytes.
        existing = (
            await session.execute(select(File).where(File.sha256 == sha256))
        ).scalar_one_or_none()
        if existing is not None:
            if existing.status == FileStatus.FAILED.value:
                # A failed file can be retried by re-uploading it: reset
                # the same row and re-queue it.
                existing.status = FileStatus.PENDING.value
                existing.error = None
                await session.commit()
                # Refresh: the UPDATE expires server-side columns like
                # updated_at, and lazy-loading them would fail in async.
                await session.refresh(existing)
                ingest.queue.enqueue(str(existing.id))
                results.append(
                    UploadResult(
                        id=existing.id,
                        status=FileStatus.PENDING.value,
                        created=False,
                        file=FileOut.model_validate(existing),
                    )
                )
            else:
                results.append(
                    UploadResult(
                        id=existing.id,
                        status=existing.status,
                        created=False,
                        file=FileOut.model_validate(existing),
                    )
                )
            continue

        # Store the original untouched in _inbox under a uuid name.
        extension = ALLOWED_TYPES[mime_type]
        stored_name = f"{uuid.uuid4().hex}{extension}"
        inbox_dir = settings.storage_path / "_inbox"
        target = inbox_dir / stored_name
        await asyncio.to_thread(_write_file, target, data)

        file_record = File(
            original_filename=upload.filename or stored_name,
            stored_path=f"_inbox/{stored_name}",
            mime_type=mime_type,
            size=len(data),
            sha256=sha256,
            status=FileStatus.PENDING.value,
            tags=[],
        )
        session.add(file_record)
        await session.commit()
        await session.refresh(file_record)

        ingest.queue.enqueue(str(file_record.id))
        results.append(
            UploadResult(
                id=file_record.id,
                status=file_record.status,
                created=True,
                file=FileOut.model_validate(file_record),
            )
        )

    return results


def _write_file(target: Path, data: bytes) -> None:
    """Write uploaded bytes, creating parent directories (threadpool)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)


@router.get("", response_model=FileList)
async def list_files(
    category: str | None = None,
    city: str | None = None,
    status: str | None = None,
    date_from: date | None = Query(None, alias="from"),
    date_to: date | None = Query(None, alias="to"),
    search: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_db),
) -> FileList:
    """List files with optional filters and pagination, newest first."""
    query = select(File)
    count_query = select(func.count()).select_from(File)

    if category:
        query = query.where(File.category == category)
        count_query = count_query.where(File.category == category)
    if city:
        query = query.where(File.location_city == city)
        count_query = count_query.where(File.location_city == city)
    if status:
        query = query.where(File.status == status)
        count_query = count_query.where(File.status == status)
    if date_from:
        query = query.where(File.document_date >= date_from)
        count_query = count_query.where(File.document_date >= date_from)
    if date_to:
        query = query.where(File.document_date <= date_to)
        count_query = count_query.where(File.document_date <= date_to)
    if search:
        pattern = f"%{search}%"
        text_filter = File.extracted_text.ilike(pattern) | File.original_filename.ilike(pattern)
        query = query.where(text_filter)
        count_query = count_query.where(text_filter)

    total = (await session.execute(count_query)).scalar_one()
    rows = (
        await session.execute(query.order_by(File.created_at.desc()).limit(limit).offset(offset))
    ).scalars().all()

    return FileList(
        items=[FileOut.model_validate(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/facets", response_model=FileFacets)
async def file_facets(session: AsyncSession = Depends(get_db)) -> FileFacets:
    """Distinct category and city values with counts, for the UI filters."""
    category_rows = (
        await session.execute(
            select(File.category, func.count())
            .where(File.category.is_not(None))
            .group_by(File.category)
            .order_by(func.count().desc())
        )
    ).all()
    city_rows = (
        await session.execute(
            select(File.location_city, func.count())
            .where(File.location_city.is_not(None))
            .group_by(File.location_city)
            .order_by(func.count().desc())
        )
    ).all()

    return FileFacets(
        categories=[FacetBucket(value=value, count=count) for value, count in category_rows],
        cities=[FacetBucket(value=value, count=count) for value, count in city_rows],
    )


@router.get("/stats", response_model=FileStats)
async def file_stats(
    category: str | None = None,
    city: str | None = None,
    date_from: date | None = Query(None, alias="from"),
    date_to: date | None = Query(None, alias="to"),
    session: AsyncSession = Depends(get_db),
) -> FileStats:
    """Count and summed amount, overall and grouped by category/city/month.

    Only files that made it through the pipeline (``done`` or
    ``needs_review``) are counted. Must be registered before the
    ``/{file_id}`` route, or "stats" would be parsed as a UUID.
    """
    filters = FileFilter(
        category=category, city=city, date_from=date_from, date_to=date_to
    )
    return await search.compute_stats(session, filters)


@router.get("/{file_id}", response_model=FileOut)
async def get_file(file_id: uuid.UUID, session: AsyncSession = Depends(get_db)) -> File:
    """Return a single file record."""
    file_record = await session.get(File, file_id)
    if file_record is None:
        raise HTTPException(status_code=404, detail="File not found")
    return file_record


@router.get("/{file_id}/content")
async def get_file_content(
    file_id: uuid.UUID, session: AsyncSession = Depends(get_db)
) -> FileResponse:
    """Serve the original stored bytes (untouched, including HEIC)."""
    file_record = await session.get(File, file_id)
    if file_record is None:
        raise HTTPException(status_code=404, detail="File not found")

    path = _resolve_stored_path(file_record)
    if not path.exists():
        raise HTTPException(status_code=404, detail="Stored file is missing on disk")

    return FileResponse(
        path,
        media_type=file_record.mime_type,
        filename=file_record.original_filename,
    )


def _approve_proposal(session: AsyncSession, file_record: File, proposal: str) -> None:
    """Add a classifier-proposed category to the table (same session).

    The one-line description stored with the extraction is reused; a bare
    PATCH on the proposal file approves it as-is.
    """
    data = file_record.extracted_data or {}
    description = data.get("category_description") or ""
    session.add(
        Category(
            name=proposal,
            description=description or category_service.FALLBACK_DESCRIPTION,
        )
    )
    logger.info("Approved proposed category %r for file %s", proposal, file_record.id)


@router.patch("/{file_id}", response_model=FileOut)
async def patch_file(
    file_id: uuid.UUID,
    patch: FilePatch,
    session: AsyncSession = Depends(get_db),
) -> File:
    """Apply user corrections to a file.

    Moves the file to its new location when the organising fields change,
    re-indexes the searchable text, and marks the file ``done`` (it was
    awaiting review in ``_inbox``).
    """
    file_record = await session.get(File, file_id)
    if file_record is None:
        raise HTTPException(status_code=404, detail="File not found")

    settings = get_settings()
    updates = patch.model_dump(exclude_unset=True)

    # Resolve category proposals. A needs_review file may carry a category
    # the classifier proposed that is not in the categories table yet:
    # PATCHing it with that same name approves the proposal (the category
    # is added to the table and the file is filed under it), a PATCH
    # without a category field approves it too, and choosing an existing
    # category drops the proposal. Anything else is rejected.
    known = {name for name, _ in await category_service.list_categories(session)}
    proposal = file_record.category
    if proposal and proposal not in known:
        if "category" in updates:
            if updates["category"] == proposal:
                _approve_proposal(session, file_record, proposal)
                known.add(proposal)
            elif updates["category"] not in known:
                raise HTTPException(
                    status_code=422, detail=f"Unknown category {updates['category']!r}"
                )
            # else: an existing category was chosen — proposal dropped.
        elif file_record.status == FileStatus.NEEDS_REVIEW.value:
            _approve_proposal(session, file_record, proposal)
            known.add(proposal)

    for field, value in updates.items():
        setattr(file_record, field, value)

    # Any remaining category must exist in the categories table. (The
    # approval branches above add the proposal to ``known`` so this check
    # does not reject a category that was just approved.)
    if file_record.category and file_record.category not in known:
        raise HTTPException(status_code=422, detail=f"Unknown category {file_record.category!r}")

    # Move the file if it is not in its final location yet.
    current_path = _resolve_stored_path(file_record)
    target_dir = storage.build_target_dir(
        settings.storage_path, file_record.category or "other", file_record.location_city
    )
    stem = storage.build_file_stem(
        file_record.document_date, file_record.merchant, file_record.total_amount
    )
    expected = storage.unique_path(target_dir, stem, current_path.suffix)
    # Compare resolved paths: settings.storage_path may be relative
    # ("./data/files") while current_path is absolute.
    if expected.resolve() != current_path:
        if current_path.exists():
            await asyncio.to_thread(storage.atomic_move, current_path, expected)
        file_record.stored_path = expected.resolve().relative_to(
            settings.storage_path.resolve()
        ).as_posix()

    file_record.status = FileStatus.DONE.value
    file_record.error = None
    await session.commit()
    await session.refresh(file_record)

    # Re-index so the search index reflects the corrections.
    await ingest.reindex_file(async_session_factory, file_id)
    return file_record


@router.post("/{file_id}/reprocess", response_model=FileOut)
async def reprocess_file(
    file_id: uuid.UUID, session: AsyncSession = Depends(get_db)
) -> File:
    """Re-run the pipeline for a file (e.g. after a failed attempt)."""
    file_record = await session.get(File, file_id)
    if file_record is None:
        raise HTTPException(status_code=404, detail="File not found")

    file_record.status = FileStatus.PENDING.value
    file_record.error = None
    await session.commit()
    await session.refresh(file_record)
    ingest.queue.enqueue(str(file_id))
    return file_record


@router.delete("/{file_id}", status_code=204)
async def delete_file(file_id: uuid.UUID, session: AsyncSession = Depends(get_db)) -> None:
    """Delete a file record, its search chunks and the stored bytes."""
    file_record = await session.get(File, file_id)
    if file_record is None:
        raise HTTPException(status_code=404, detail="File not found")

    path = _resolve_stored_path(file_record)
    await session.execute(delete(FileChunk).where(FileChunk.file_id == file_id))
    await session.delete(file_record)
    await session.commit()

    if path.exists():
        await asyncio.to_thread(path.unlink)