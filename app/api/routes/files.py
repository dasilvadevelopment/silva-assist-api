"""File upload, listing, correction and deletion endpoints."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import date
from pathlib import Path

from fastapi import APIRouter, Body, Depends, Form, HTTPException, Query, UploadFile
from fastapi import File as FileField
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import bearer, token_from_header
from app.core.config import get_settings
from app.core.database import async_session_factory, get_db
from app.models.files import File, FileStatus
from app.schemas.files import (
    AcceptFailure,
    AcceptSuggestionsIn,
    AcceptSuggestionsResult,
    Breadcrumb,
    BrowseResult,
    FacetBucket,
    FileAnswer,
    FileFacets,
    FileFilter,
    FileList,
    FileOut,
    FilePatch,
    FileStats,
    FolderOut,
    ReprocessRequest,
    UploadResult,
)
from app.services import categories as category_service
from app.services import auth, browse, file_tools, ingest, search, storage

router = APIRouter(prefix="/api/files", tags=["files"])
#: File bytes: reachable with the bearer token *or* a signed link (see
#: ``FileOut.content_url``), so it is mounted without the token check.
content_router = APIRouter(prefix="/api/files", tags=["files"])

#: Longest note kept on a file; longer captions are cut off.
MAX_CAPTION_CHARS = 500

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
    caption: str | None = Form(
        None,
        description=(
            "Optional note for all files in this upload, e.g. 'work dinner'. "
            "The classifier uses it as the strongest hint for the folder."
        ),
    ),
    session: AsyncSession = Depends(get_db),
) -> list[UploadResult]:
    """Upload files for ingestion.

    An optional ``caption`` is stored on every file and steers where it is
    filed; when the note makes the folder clear, missing subfolders are
    created without asking.

    Validates size and type, deduplicates on sha256 (returning the
    existing record — except for failed files, which are re-queued),
    stores the original in ``_inbox`` and returns immediately with the id
    and status. Processing happens in the background worker.
    """
    settings = get_settings()
    max_bytes = settings.max_upload_mb * 1024 * 1024
    note = _clean_caption(caption)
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
                if note:
                    existing.caption = note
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
            caption=note,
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


def _clean_caption(caption: str | None) -> str | None:
    """Trim a user note; empty becomes ``None``, long ones are cut off."""
    text = " ".join((caption or "").split())
    return text[:MAX_CAPTION_CHARS] or None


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
        # A top-level category also matches its subcategories.
        in_category = category_service.in_subtree(File.category, category)
        query = query.where(in_category)
        count_query = count_query.where(in_category)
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


@router.get("/browse", response_model=BrowseResult)
async def browse_files(
    path: str = Query("", description="Folder under STORAGE_ROOT; '' is the root"),
    session: AsyncSession = Depends(get_db),
) -> BrowseResult:
    """One folder's subfolders and files, exactly as they are on disk.

    Folders come from the files' stored paths (category → subcategory →
    city → files, plus ``_inbox``) and are labelled from the category
    tree. Must be registered before ``/{file_id}``.
    """
    folder = browse.normalize_folder(path)
    rows = (await session.execute(select(File.stored_path, File.location_city))).all()
    index = await category_service.load_index(session)
    listing = browse.list_folder(folder, rows, index)
    if folder and not listing.folders and not listing.files:
        raise HTTPException(status_code=404, detail=f"Folder {folder!r} is empty or missing")

    files: list[File] = []
    if listing.files:
        files = list(
            (
                await session.execute(
                    select(File)
                    .where(File.stored_path.in_(listing.files))
                    .order_by(File.document_date.desc().nulls_last(), File.created_at.desc())
                )
            ).scalars()
        )

    crumbs = []
    for name, crumb_path in browse.breadcrumbs(folder):
        kind = browse.folder_kind(crumb_path, index)
        crumbs.append(
            Breadcrumb(name=name, path=crumb_path, label="Inbox" if kind == "inbox" else name)
        )
    return BrowseResult(
        path=folder,
        breadcrumbs=crumbs,
        folders=[FolderOut(**vars(f)) for f in listing.folders],
        files=[FileOut.model_validate(f) for f in files],
    )


@router.get("/{file_id}", response_model=FileOut)
async def get_file(file_id: uuid.UUID, session: AsyncSession = Depends(get_db)) -> File:
    """Return a single file record."""
    file_record = await session.get(File, file_id)
    if file_record is None:
        raise HTTPException(status_code=404, detail="File not found")
    return file_record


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

    updates = patch.model_dump(exclude_unset=True)
    index = await category_service.load_index(session)

    # A needs_review file may carry a category the classifier proposed
    # that is not in the tree yet: PATCHing it with that same path (or
    # without a category at all) approves the proposal, creating the
    # missing nodes with the description the model gave.
    if "category" in updates and updates["category"] is not None:
        try:
            updates["category"] = category_service.normalize_path(updates["category"])
        except category_service.CategoryError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    proposal = file_record.category
    if proposal and proposal not in index and updates.get("category", proposal) == proposal:
        data = file_record.extracted_data or {}
        await category_service.ensure_path(session, proposal, data.get("category_description"))
        index = await category_service.load_index(session)

    for field, value in updates.items():
        if field == "category":
            category_service.set_category(file_record, value)
        else:
            setattr(file_record, field, value)

    if file_record.category and file_record.category not in index:
        raise HTTPException(status_code=422, detail=f"Unknown category {file_record.category!r}")

    # Re-file under a fresh <date>_<merchant>_<total> name.
    stem = storage.build_file_stem(
        file_record.document_date,
        file_record.merchant,
        file_record.total_amount,
        fallback=Path(file_record.original_filename).stem,
    )
    if file_record.category is None:
        raise HTTPException(status_code=422, detail="Choose a folder for this file")
    await category_service.place_file(file_record, index, new_stem=stem)

    file_record.status = FileStatus.DONE.value
    file_record.error = None
    file_record.question = None
    file_record.options = None
    await session.commit()
    await session.refresh(file_record)

    # Re-index so the search index reflects the corrections.
    await ingest.reindex_file(async_session_factory, file_id)
    return file_record


async def _place_answer(
    session: AsyncSession, file_record: File, path: str, description: str | None = None
) -> list[str]:
    """Put a waiting file in ``path`` and close its question; commits.

    Missing folders are created with the description the classifier
    proposed for that option (or ``description``). Undoes the disk move
    when the commit fails. Returns the folders that were created. The
    caller re-indexes the file.
    """
    option = next(
        (opt for opt in file_record.options or [] if opt.get("path") == path), {}
    )
    description = description or option.get("description")
    if not description and path == file_record.category:
        description = (file_record.extracted_data or {}).get("category_description")
    created = await category_service.ensure_path(
        session, path, description, option.get("parent_description")
    )

    index = await category_service.load_index(session)
    category_service.set_category(file_record, path)
    stem = storage.build_file_stem(
        file_record.document_date,
        file_record.merchant,
        file_record.total_amount,
        fallback=Path(file_record.original_filename).stem,
    )
    move = await category_service.place_file(file_record, index, new_stem=stem)

    file_record.status = FileStatus.DONE.value
    file_record.error = None
    file_record.question = None
    file_record.options = None
    try:
        await session.commit()
    except Exception:
        await session.rollback()
        if move is not None:
            await asyncio.to_thread(storage.atomic_move, move[1], move[0])
        raise
    return created


@router.post("/accept-suggestions", response_model=AcceptSuggestionsResult)
async def accept_suggestions(
    body: AcceptSuggestionsIn = Body(default_factory=AcceptSuggestionsIn),
    session: AsyncSession = Depends(get_db),
) -> AcceptSuggestionsResult:
    """Put waiting files in their suggested folder (``file.category``), as
    if each question was answered with it. Without ``file_ids``: every file
    waiting for input. New folders are created; files without a suggestion
    are skipped. Each file is committed on its own, so one failure doesn't
    undo the others; re-indexing runs in the background."""
    stmt = select(File).where(File.status == FileStatus.NEEDS_REVIEW.value)
    if body.file_ids is not None:
        stmt = stmt.where(File.id.in_(body.file_ids))
    files = list((await session.execute(stmt.order_by(File.created_at))).scalars())

    result = AcceptSuggestionsResult()
    accepted: list[str] = []
    for file_record in files:
        if not file_record.category:
            result.skipped.append(file_record.id)
            continue
        file_id = file_record.id
        try:
            path = category_service.normalize_path(file_record.category)
            created = await _place_answer(session, file_record, path)
        except Exception as exc:  # noqa: BLE001 — report, go on with the rest
            logger.exception("Accepting the suggestion for file %s failed", file_id)
            await session.rollback()
            result.failed.append(AcceptFailure(id=file_id, error=str(exc) or type(exc).__name__))
            continue
        accepted.append(str(file_id))
        result.created_folders.extend(c for c in created if c not in result.created_folders)
    result.accepted = len(accepted)
    logger.info(
        "Accepted %d suggestion(s), %d skipped, %d failed",
        result.accepted,
        len(result.skipped),
        len(result.failed),
    )
    file_tools.reindex_later(async_session_factory, accepted)
    return result


@router.post("/{file_id}/answer", response_model=FileOut)
async def answer_file(
    file_id: uuid.UUID,
    answer: FileAnswer,
    session: AsyncSession = Depends(get_db),
) -> File:
    """Answer a file's open question with one of its options or a custom path.

    Missing categories/subcategories in the chosen path are created (with
    the description the classifier proposed for that option, or the one
    given in the body; editable later via /api/categories). The file is
    then moved into place, its question cleared and its status set to
    ``done``.
    """
    file_record = await session.get(File, file_id)
    if file_record is None:
        raise HTTPException(status_code=404, detail="File not found")
    if file_record.status != FileStatus.NEEDS_REVIEW.value:
        raise HTTPException(status_code=409, detail="This file has no open question")

    try:
        path = category_service.normalize_path(answer.path)
    except category_service.CategoryError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    created = await _place_answer(session, file_record, path, answer.description)
    await session.refresh(file_record)
    logger.info(
        "Answered file %s → %s%s",
        file_id,
        path,
        f" (created {', '.join(created)})" if created else "",
    )

    await ingest.reindex_file(async_session_factory, file_id)
    return file_record


@router.post("/{file_id}/reprocess", response_model=FileOut)
async def reprocess_file(
    file_id: uuid.UUID,
    body: ReprocessRequest | None = Body(None),
    session: AsyncSession = Depends(get_db),
) -> File:
    """Re-run the pipeline for a file (e.g. after a failed attempt).

    With a body, ``caption`` first sets the file's note (``""`` clears
    it), so adding "work dinner" later re-files the file accordingly.
    """
    file_record = await session.get(File, file_id)
    if file_record is None:
        raise HTTPException(status_code=404, detail="File not found")

    if body is not None and body.caption is not None:
        file_record.caption = _clean_caption(body.caption)

    file_record.status = FileStatus.PENDING.value
    file_record.error = None
    file_record.question = None
    file_record.options = None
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

    _resolve_stored_path(file_record)  # 400 on a bad stored path
    await file_tools.delete_file_record(session, file_record)

@content_router.get("/{file_id}/content")
async def get_file_content(
    file_id: uuid.UUID,
    expires: int | None = None,
    sig: str | None = None,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    session: AsyncSession = Depends(get_db),
) -> FileResponse:
    """Serve the original stored bytes (untouched, including HEIC).

    Needs either the bearer token or a valid signed link
    (``?expires=…&sig=…``, as given in ``FileOut.content_url``).
    """
    signed = (
        expires is not None
        and sig is not None
        and auth.verify_content_signature(str(file_id), expires, sig)
    )
    if not signed and await token_from_header(credentials, session) is None:
        raise HTTPException(
            status_code=401,
            detail="Not logged in, or the link has expired",
            headers={"WWW-Authenticate": "Bearer"},
        )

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
