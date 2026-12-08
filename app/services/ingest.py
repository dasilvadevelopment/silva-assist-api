"""Ingestion pipeline: extract → classify → organise → index.

The pipeline is driven by a single background worker with concurrency 1:
the LLM server handles only one request at a time (``-np 1``), so parallel
processing would just queue up or time out. Uploads enqueue a file id; the
worker processes strictly sequentially. ``process_file`` is isolated from
the queue so it can move to a proper worker process later.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.llm import LLMUpstreamError, chat_completion
from app.models.files import File, FileChunk, FileStatus
from app.schemas.files import ExtractionResult
from app.services import embeddings, extract, images, storage
from app.services.chunking import build_searchable_text, chunk_text

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Classification prompt + JSON schema
# ---------------------------------------------------------------------------

CLASSIFY_SYSTEM_PROMPT = """\
You analyse documents and photos (bills, receipts, invoices, manuals, \
photos). Documents are mostly Dutch, sometimes English.

Return ONLY a JSON object with these fields:
- "category": one of {categories}
- "confidence": number between 0 and 1
- "merchant": the business or person that issued the document, or null
- "city": the city on the document, or null
- "address": the full address if visible, or null
- "document_date": the document date as YYYY-MM-DD, or null
- "total_amount": the total amount as a number, or null
- "currency": three-letter currency code (e.g. EUR), or null
- "line_items": array of {{"name": str, "qty": number, "price": number}}, or []
- "vat": the VAT amount as a number, or null
- "payment_method": e.g. "pin", "cash", "ideal", or null
- "summary": 1-2 sentences describing the document
- "tags": array of at most 8 short lowercase tags
- "language": the document's language code (e.g. "nl", "en")

Rules:
- Only use what is visible in the document.
- Use null for any field you are not sure about.
- Never guess a city. If no city is visible, return null.
"""

# JSON schema sent as response_format. Pydantic validates the response, so
# this only needs to constrain the shape loosely (category stays a string;
# the allowed-category check happens in validate_extraction against
# CATEGORIES).
CLASSIFY_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "category": {"type": "string"},
        "confidence": {"type": "number"},
        "merchant": {"type": ["string", "null"]},
        "city": {"type": ["string", "null"]},
        "address": {"type": ["string", "null"]},
        "document_date": {"type": ["string", "null"]},
        "total_amount": {"type": ["number", "null"]},
        "currency": {"type": ["string", "null"]},
        "line_items": {"type": "array", "items": {"type": "object"}},
        "vat": {"type": ["number", "null"]},
        "payment_method": {"type": ["string", "null"]},
        "summary": {"type": ["string", "null"]},
        "tags": {"type": "array", "items": {"type": "string"}},
        "language": {"type": ["string", "null"]},
    },
    "required": ["category", "confidence"],
}


class IngestError(RuntimeError):
    """Raised when a file cannot be processed; stored in files.error."""


def validate_extraction(raw: dict, categories: list[str]) -> ExtractionResult:
    """Validate the LLM's JSON against the extraction schema.

    The category must be one of the configured CATEGORIES; an unknown
    category is remapped to "other" (with a warning) rather than failing
    the whole file.
    """
    try:
        result = ExtractionResult.model_validate(raw)
    except ValidationError as exc:
        raise IngestError(f"LLM extraction did not match the schema: {exc}") from exc

    if result.category not in categories:
        logger.warning("LLM returned unknown category %r; remapping to 'other'", result.category)
        result.category = "other"
    result.tags = result.tags[:8]
    return result


async def classify_with_retry(
    text: str | None, image_bytes: bytes | None, mime_hint: str | None
) -> dict:
    """Run the classification LLM call, retrying once on invalid JSON.

    Any upstream failure raises ``IngestError`` immediately; the file then
    fails with the error message and can be reprocessed later.
    """
    settings = get_settings()
    messages = _build_classify_messages(text, image_bytes, mime_hint)
    last_error: Exception | None = None

    for attempt in (1, 2):
        try:
            content = await chat_completion(
                messages,
                model=settings.extraction_model,
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": "document_extraction",
                        "strict": True,
                        "schema": CLASSIFY_JSON_SCHEMA,
                    },
                },
            )
            return json.loads(content)
        except json.JSONDecodeError as exc:
            last_error = exc
            logger.warning("Classification attempt %d returned invalid JSON", attempt)
        except LLMUpstreamError as exc:
            raise IngestError(str(exc)) from exc

    raise IngestError(f"LLM returned invalid JSON twice: {last_error}")


def _build_classify_messages(
    text: str | None, image_bytes: bytes | None, mime_hint: str | None
) -> list[dict]:
    """Build the chat messages for classification (text and/or image)."""
    settings = get_settings()
    system = CLASSIFY_SYSTEM_PROMPT.format(categories=", ".join(settings.category_list))

    user_content: str | list
    if image_bytes is not None and settings.llm_vision_enabled:
        # The image was already resized to ~1600px before this point.
        b64 = base64.b64encode(image_bytes).decode("ascii")
        mime = mime_hint or "image/jpeg"
        user_content = [
            {"type": "text", "text": text or "Analyse this document."},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
        ]
    else:
        user_content = text or "Analyse this document."

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_content},
    ]


# ---------------------------------------------------------------------------
# Queue + single worker (concurrency 1: the LLM server runs with -np 1)
# ---------------------------------------------------------------------------


class IngestQueue:
    """In-memory FIFO queue of file ids, consumed by one worker task."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._worker: asyncio.Task | None = None

    @property
    def pending_count(self) -> int:
        return self._queue.qsize()

    def enqueue(self, file_id: str) -> None:
        self._queue.put_nowait(file_id)

    def start(self, handler) -> None:
        """Start the single worker task. ``handler(file_id)`` is awaited."""
        if self._worker is not None:
            return
        self._worker = asyncio.create_task(self._run(handler))

    async def stop(self) -> None:
        if self._worker is None:
            return
        self._worker.cancel()
        try:
            await self._worker
        except asyncio.CancelledError:
            pass
        self._worker = None

    async def _run(self, handler) -> None:
        logger.info("Ingest worker started (concurrency 1)")
        while True:
            file_id = await self._queue.get()
            try:
                await handler(file_id)
            except Exception:
                # Never let one bad file kill the worker.
                logger.exception("Ingest worker failed on file %s", file_id)
            finally:
                self._queue.task_done()

    async def drain(self) -> None:
        """Wait until all queued work is done (used by tests)."""
        await self._queue.join()

    def reset(self) -> None:
        """Drop all queued items without processing them (test helper)."""
        while not self._queue.empty():
            self._queue.get_nowait()


queue = IngestQueue()


# ---------------------------------------------------------------------------
# Startup recovery
# ---------------------------------------------------------------------------


async def recover_pending(session_factory: async_sessionmaker[AsyncSession]) -> int:
    """Re-enqueue every pending/processing file, oldest first.

    The queue is in-memory, so after a restart anything left pending or
    processing never made it through the pipeline. Files stuck in
    processing were interrupted mid-pipeline: reset them to pending first.
    Returns the number of recovered files.
    """
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(File.id)
                .where(
                    File.status.in_(
                        [FileStatus.PENDING.value, FileStatus.PROCESSING.value]
                    )
                )
                .order_by(File.created_at)
            )
        ).scalars().all()

        if not rows:
            return 0

        await session.execute(
            update(File)
            .where(File.id.in_(rows))
            .values(status=FileStatus.PENDING.value, error=None)
        )
        await session.commit()

        for file_id in rows:
            queue.enqueue(str(file_id))

        logger.info("Recovered %d unfinished files after restart", len(rows))
        return len(rows)


# ---------------------------------------------------------------------------
# The pipeline itself
# ---------------------------------------------------------------------------


def compute_sha256(data: bytes) -> str:
    """Hex sha256 of the file bytes (used for dedupe)."""
    return hashlib.sha256(data).hexdigest()


def _stored_path(file_record: File) -> Path:
    """Absolute path of the stored file."""
    return get_settings().storage_path / file_record.stored_path


async def process_file(session_factory: async_sessionmaker[AsyncSession], file_id: str) -> None:
    """Run the full pipeline for one file: extract → classify → move → index.

    Failures are recorded on the file (status ``failed`` + error message)
    and the file stays in ``_inbox`` — nothing is ever lost.
    """
    async with session_factory() as session:
        file_record = await session.get(File, file_id)
        if file_record is None:
            logger.warning("Ingest: file %s no longer exists, skipping", file_id)
            return
        # Mark processing so a crash mid-pipeline is visible after restart
        # (recover_pending resets these).
        await session.execute(
            update(File)
            .where(File.id == file_record.id)
            .values(status=FileStatus.PROCESSING.value)
        )
        await session.commit()

    try:
        await _run_pipeline(session_factory, file_id)
    except Exception as exc:
        logger.exception("Ingest failed for file %s", file_id)
        async with session_factory() as session:
            await session.execute(
                update(File)
                .where(File.id == file_id)
                .values(
                    status=FileStatus.FAILED.value,
                    error=f"{type(exc).__name__}: {exc}"[:2000],
                )
            )
            await session.commit()


async def _run_pipeline(session_factory: async_sessionmaker[AsyncSession], file_id: str) -> None:
    settings = get_settings()

    # 1. Load the record and its bytes.
    async with session_factory() as session:
        file_record = await session.get(File, file_id)
        if file_record is None:
            return
        source_path = _stored_path(file_record)
        storage_root = settings.storage_path
        data = await asyncio.to_thread(source_path.read_bytes)
        mime_type = file_record.mime_type
        logger.info(
            "Ingest %s: processing %s (%d bytes)", file_id, file_record.original_filename, len(data)
        )

    # 2. Extract text (PDF) or prepare the image for the LLM.
    text: str | None = None
    image_bytes: bytes | None = None

    if mime_type == "application/pdf":
        result = await asyncio.to_thread(extract.extract_pdf, data)
        if result.text:
            text = result.text
        elif result.images:
            image_bytes = await asyncio.to_thread(images.resize_for_vision, result.images[0])
            mime_type = "image/png"
        else:
            raise IngestError("PDF has no text layer and could not be rasterised")
    elif mime_type.startswith("image/"):
        if mime_type == "image/heic":
            # Convert to JPEG in memory; the original HEIC stays on disk.
            converted = await asyncio.to_thread(images.convert_heic_to_jpeg, data)
            if converted is None:
                raise IngestError("Could not convert HEIC image for vision")
            data = converted
        image_bytes = await asyncio.to_thread(images.resize_for_vision, data)
        mime_type = "image/jpeg"
    else:  # txt / md
        text = data.decode("utf-8", errors="replace")

    # OCR fallback when vision is disabled (or the model returned nothing).
    if image_bytes is not None and not settings.llm_vision_enabled:
        text = await asyncio.to_thread(images.ocr_image, data)
        if text is None:
            raise IngestError("OCR produced no text (is Tesseract installed?)")
        image_bytes = None

    # 3. Classify and extract structured data (one LLM call).
    raw = await classify_with_retry(text, image_bytes, mime_type)
    extraction = validate_extraction(raw, settings.category_list)
    logger.info(
        "Ingest %s: classified as %s (confidence %.2f, city=%r, merchant=%r)",
        file_id,
        extraction.category,
        extraction.confidence,
        extraction.city,
        extraction.merchant,
    )

    # 4. Organise: move out of _inbox unless confidence is too low.
    needs_review = extraction.confidence < settings.classify_min_confidence
    extracted_text = text or ""
    searchable = build_searchable_text(extraction, extracted_text)

    async with session_factory() as session:
        updates: dict = {
            "category": extraction.category,
            "location_city": extraction.city,
            "merchant": extraction.merchant,
            "document_date": extraction.document_date,
            "total_amount": extraction.total_amount,
            "currency": extraction.currency,
            "extracted_text": extracted_text,
            "extracted_data": extraction.model_dump(mode="json"),
            "summary": extraction.summary,
            "tags": extraction.tags,
            "confidence": extraction.confidence,
        }

        if needs_review:
            # Keep the file in _inbox, but it still gets indexed below so
            # it is searchable while waiting for a human to correct it.
            logger.info(
                "Ingest %s: confidence %.2f < %.2f, keeping in _inbox for review",
                file_id,
                extraction.confidence,
                settings.classify_min_confidence,
            )
        else:
            target_dir = storage.build_target_dir(
                storage_root, extraction.category, extraction.city
            )
            stem = storage.build_file_stem(
                extraction.document_date, extraction.merchant, extraction.total_amount
            )
            suffix = Path(file_record.stored_path).suffix
            target = storage.unique_path(target_dir, stem, suffix)
            await asyncio.to_thread(storage.atomic_move, source_path, target)
            updates["stored_path"] = target.relative_to(storage_root).as_posix()
            logger.info("Ingest %s: filed to %s", file_id, updates["stored_path"])

        await session.execute(update(File).where(File.id == file_id).values(**updates))
        await session.commit()

    # 5. Index: embed chunks for search (also for needs_review files, so
    # they are searchable while waiting for a human).
    await _index_file(session_factory, file_id, searchable)

    # 6. Done (or needs_review, but still fully indexed).
    async with session_factory() as session:
        await session.execute(
            update(File)
            .where(File.id == file_id)
            .values(
                status=FileStatus.NEEDS_REVIEW.value if needs_review else FileStatus.DONE.value
            )
        )
        await session.commit()
    logger.info(
        "Ingest %s: finished (status=%s)", file_id, "needs_review" if needs_review else "done"
    )


async def _index_file(
    session_factory: async_sessionmaker[AsyncSession], file_id: str, searchable: str
) -> None:
    """Replace all chunks of a file with freshly embedded ones."""
    if not searchable.strip():
        return

    embedder = embeddings.get_embedder()
    chunks = chunk_text(searchable)
    vectors = await asyncio.to_thread(embedder.embed_passages, chunks)

    async with session_factory() as session:
        await session.execute(delete(FileChunk).where(FileChunk.file_id == file_id))
        for index, (content, vector) in enumerate(zip(chunks, vectors)):
            session.add(
                FileChunk(file_id=file_id, chunk_index=index, content=content, embedding=vector)
            )
        await session.commit()
    logger.info("Ingest %s: indexed %d chunks", file_id, len(chunks))


async def reindex_file(session_factory: async_sessionmaker[AsyncSession], file_id: str) -> None:
    """Rebuild the search index for a file after its fields changed."""
    async with session_factory() as session:
        file_record = await session.get(File, file_id)
        if file_record is None:
            return
        # Merge the (possibly corrected) row fields into the stored
        # extraction so the index reflects user edits.
        merged = dict(file_record.extracted_data or {})
        if file_record.category:
            merged["category"] = file_record.category
        if file_record.location_city:
            merged["city"] = file_record.location_city
        if file_record.merchant:
            merged["merchant"] = file_record.merchant
        if file_record.document_date:
            merged["document_date"] = file_record.document_date.isoformat()
        extraction = ExtractionResult.model_validate(merged)
        searchable = build_searchable_text(extraction, file_record.extracted_text or "")
    await _index_file(session_factory, file_id, searchable)