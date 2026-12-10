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
import re
from datetime import date
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.llm import LLMUpstreamError, chat_completion
from app.models.files import File, FileChunk, FileStatus
from app.schemas.files import CategoryOption, ExtractionResult
from app.services import categories as categories_service
from app.services.categories import CategoryIndex
from app.services import embeddings, extract, images, storage
from app.services import suggestions
from app.services.chunking import build_searchable_text, chunk_text

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Classification prompt + JSON schema
# ---------------------------------------------------------------------------

CLASSIFY_SYSTEM_PROMPT = """\
You analyse documents and photos (bills, receipts, invoices, manuals, \
photos, notes, ...) and decide where to file them. Documents are mostly \
Dutch, sometimes English.

Return ONLY a JSON object with ALL of these fields, in this order:
- "transcription": the FULL verbatim text of the document exactly as \
printed — every line item, amount, date and address, one per line. \
Never summarise it and NEVER leave it empty when the document shows \
any text; use "" only for photos without any visible text.
- "language": the document's language code (e.g. "nl", "en")
- "merchant": the business or person that issued the document, or null
- "city": the city on the document, or null
- "address": the full address if visible, or null
- "document_date": the document date as YYYY-MM-DD, or null
- "total_amount": the total amount as a number, or null
- "currency": three-letter currency code (e.g. EUR), or null
- "line_items": array of {{"name": str, "qty": number, "price": number}}, or []
- "vat": the VAT amount as a number, or null
- "payment_method": e.g. "pin", "cash", "ideal", or null
- "due_kind": "payment" when the document asks to pay by a date (an \
invoice, a fine, a bill with a "betalen vóór" / "due" date), \
"appointment" for an appointment or event the user must attend, \
"deadline" for any other date by which the user must act; otherwise null
- "due_date": that date as YYYY-MM-DD, or null. Only a date printed on \
the document — never the document date itself, never a guess.
- "due_time": the appointment's start time as HH:MM, or null
- "due_title": a short todo/calendar title for it in the document's \
language (e.g. "Factuur Eneco betalen", "Tandarts"), or null
- "summary": 1-2 sentences describing the document
- "tags": array of at most 8 short lowercase tags
- "category_path": where to file the document — see the category rules
- "confidence": how sure you are of category_path, between 0 and 1
- "category_description": one-line description of category_path, ONLY \
when it is a NEW path; otherwise null
- "question": one short question to the user when you need their input \
(see below); otherwise null
- "options": 2-4 concrete choices when you ask a question; otherwise []. \
Each option is {{"path": category path, "is_new": true when the path is \
not in the tree below, "description": one-line description of the \
(new) category or null, "parent_description": one-line description of \
a NEW top-level category above a new subcategory, otherwise null}}

Fill in merchant, city, date and amounts from the document whenever \
they are visible — the category decision does not replace them.

Category tree (path: description):
{categories}

Category rules:
- A category path is "<category>" followed by as many "/<subcategory>" \
levels as make it precise (at most five levels in total), lowercase, \
hyphens instead of spaces.
- The user may add a note to the upload (shown as "Note from the \
user"). It is the STRONGEST hint and overrides your own guess. A note \
often names a context — work, a trip, a project, a person — which \
becomes a folder level under the matching top-level category, with the \
document type below it: note "work dinner" on a restaurant bill → \
"bills/work/restaurant"; note "work lunch" → also \
"bills/work/restaurant"; note "holiday Portugal" on a restaurant bill → \
"bills/holiday-portugal/restaurant". Reuse existing paths that match the \
note (e.g. an existing "bills/work/restaurant"). When the note makes \
the path unambiguous, do NOT ask a question, even if the path is new.
- Whenever there is possible confusion — several plausible folders, a \
note that could mean different things, or no clear fit — ASK with \
concrete options instead of deciding yourself.
- Always prefer an existing path, and the most specific existing \
subcategory that fits (a restaurant bill → "bills/restaurant").
- When no existing path fits well, propose a NEW one. A new subcategory \
under an existing top-level category is better than a new top-level \
category.
- There is NO catch-all folder: never use "other", "misc", "overig" or \
similar. When nothing fits, propose a sensible new folder (a D&D \
character sheet → "dnd/characters", new) and ASK, with 2-4 concrete \
options.
- Without a clear note, ask a question when you are unsure, or when \
your best fit is a new category or subcategory: "question" is ONE short sentence to the user, \
in the document's language or English, and "options" are 2-4 concrete \
paths including your category_path. Example: "This looks like a \
restaurant bill. Put it in bills/restaurant, or make a separate \
top-level folder restaurant?" → options "bills/restaurant" (is_new \
false) and "restaurant" (is_new true).
- When you are sure and category_path exists: "question": null and \
"options": [].

Other rules:
- Only use what is visible in the document.
- Use null for any field you are not sure about.
- Never guess a city. If no city is visible, return null.
"""

# JSON schema sent as response_format. Every property is *required*
# (nullable where it may be empty): the LLM server turns the schema into a
# grammar in which optional properties may simply be skipped, and with
# images the model then drops merchant, city, date and total. The order is
# deliberate too — transcribe and extract first, then decide where the
# document goes, so the category decision is grounded in what was read.
# Pydantic validates the response; paths are checked against the category
# tree in validate_extraction.
_OPTION_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "is_new": {"type": "boolean"},
        "description": {"type": ["string", "null"]},
        "parent_description": {"type": ["string", "null"]},
    },
    "required": ["path", "is_new", "description", "parent_description"],
}
_CLASSIFY_PROPERTIES = {
    "transcription": {"type": "string"},
    "language": {"type": ["string", "null"]},
    "merchant": {"type": ["string", "null"]},
    "city": {"type": ["string", "null"]},
    "address": {"type": ["string", "null"]},
    "document_date": {"type": ["string", "null"]},
    "total_amount": {"type": ["number", "null"]},
    "currency": {"type": ["string", "null"]},
    "line_items": {"type": "array", "items": {"type": "object"}},
    "vat": {"type": ["number", "null"]},
    "payment_method": {"type": ["string", "null"]},
    "due_kind": {"type": ["string", "null"]},
    "due_date": {"type": ["string", "null"]},
    "due_time": {"type": ["string", "null"]},
    "due_title": {"type": ["string", "null"]},
    "summary": {"type": ["string", "null"]},
    "tags": {"type": "array", "items": {"type": "string"}},
    "category_path": {"type": "string"},
    "confidence": {"type": "number"},
    "category_description": {"type": ["string", "null"]},
    "question": {"type": ["string", "null"]},
    "options": {"type": "array", "items": _OPTION_SCHEMA},
}
CLASSIFY_JSON_SCHEMA = {
    "type": "object",
    "properties": _CLASSIFY_PROPERTIES,
    "required": list(_CLASSIFY_PROPERTIES),
}

#: Options shown to the user per question.
MAX_OPTIONS = 4
#: Catch-all paths the model may still try; they become a question instead.
CATCH_ALL_PATHS = frozenset({"other", "misc", "miscellaneous", "overig", "overige", "diversen"})
#: The question asked when the model had no usable folder for a file.
NO_FOLDER_QUESTION = "Where should this file go?"


class IngestError(RuntimeError):
    """Raised when a file cannot be processed; stored in files.error."""


def _clean(text: str | None) -> str | None:
    text = (text or "").strip()
    return text or None


DUE_KINDS = ("payment", "appointment", "deadline")


def _clean_due(raw: dict) -> dict:
    """Drop unusable due fields instead of failing the whole extraction."""
    if not isinstance(raw, dict):
        return raw
    raw = dict(raw)
    kind = str(raw.get("due_kind") or "").strip().lower()
    raw["due_kind"] = kind if kind in DUE_KINDS else None
    try:
        raw["due_date"] = date.fromisoformat(str(raw.get("due_date") or "").strip()[:10])
    except ValueError:
        raw["due_date"] = None
    time_text = str(raw.get("due_time") or "").strip()
    raw["due_time"] = time_text if re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", time_text) else None
    if raw["due_date"] is None or raw["due_kind"] is None:
        raw["due_kind"] = raw["due_date"] = raw["due_time"] = None
    raw["due_title"] = _clean(raw.get("due_title")) if raw["due_date"] else None
    return raw


def validate_extraction(raw: dict, index: CategoryIndex) -> ExtractionResult:
    """Validate the LLM's JSON and normalise it against the category tree.

    - ``category_path`` and every option path are normalised to
      ``slug[/slug]``. There is no catch-all folder: an unusable path or
      ``other``/``misc``… becomes a question with concrete options (the
      model's own, else the top-level folders), so the user decides.
    - Options are de-duplicated, capped at ``MAX_OPTIONS`` and their
      ``is_new`` flag is recomputed from the tree (the model's own claim
      is not trusted).
    - A new ``category_path`` is always among the options, carrying the
      proposed description, so answering with it can create it.
    """
    raw = _clean_due(raw)
    try:
        result = ExtractionResult.model_validate(raw)
    except ValidationError as exc:
        raise IngestError(f"LLM extraction did not match the schema: {exc}") from exc

    try:
        result.category_path = categories_service.normalize_path(result.category_path)
    except categories_service.InvalidCategoryPath:
        logger.warning("LLM returned unusable category %r; asking", result.category_path)
        result.category_path = ""
    if _is_catch_all(result.category_path):
        # No catch-all folder: the user picks one. Take the model's best
        # concrete option as the proposal, or the top-level folders.
        result.question = result.question or NO_FOLDER_QUESTION
        concrete = []
        for option in result.options:
            try:
                path = categories_service.normalize_path(option.path)
            except categories_service.InvalidCategoryPath:
                continue
            if not _is_catch_all(path):
                concrete.append(path)
        fallback = [
            info.path for info in index.top_level() if not _is_catch_all(info.path)
        ]
        if not concrete and not fallback:
            fallback = ["documents"]
        result.category_path = (concrete or fallback)[0]
        if not concrete:
            result.options = [
                CategoryOption(path=path, is_new=path not in index)
                for path in fallback[:MAX_OPTIONS]
            ]

    is_new = result.category_path not in index
    result.category_description = _clean(result.category_description) if is_new else None
    result.question = _clean(result.question)

    options: list[CategoryOption] = []
    seen: set[str] = set()
    for option in result.options:
        try:
            path = categories_service.normalize_path(option.path)
        except categories_service.InvalidCategoryPath:
            continue
        if path in seen or _is_catch_all(path):
            continue
        seen.add(path)
        new = path not in index
        parent_new = new and "/" in path and _parent_of(path) not in index
        options.append(
            CategoryOption(
                path=path,
                is_new=new,
                description=_clean(option.description) if new else None,
                parent_description=_clean(option.parent_description) if parent_new else None,
            )
        )

    if result.category_path not in seen and (is_new or result.question):
        options.insert(
            0,
            CategoryOption(
                path=result.category_path,
                is_new=is_new,
                description=result.category_description,
            ),
        )
    elif is_new:
        # Keep the proposed description on the option that creates it.
        for option in options:
            if option.path == result.category_path and not option.description:
                option.description = result.category_description
    # A new folder directly above a new subfolder: borrow the description
    # of the parent's own option when the model did not repeat it.
    descriptions = {option.path: option.description for option in options}
    for option in options:
        parent = _parent_of(option.path)
        if option.is_new and parent and parent not in index:
            option.parent_description = option.parent_description or descriptions.get(parent)
    result.options = options[:MAX_OPTIONS]

    result.tags = result.tags[:8]
    return result


def _is_catch_all(path: str) -> bool:
    """``other``, ``misc`` … (or nothing at all): not a real folder."""
    return not path or categories_service.top_level_of(path) in CATCH_ALL_PATHS


def review_reason(
    extraction: ExtractionResult,
    index: CategoryIndex,
    min_confidence: float,
    caption: str | None = None,
) -> str | None:
    """Why a file needs the user's input, or ``None`` to file it directly.

    Needs input when the model asked a question or confidence is below
    ``min_confidence``. A new path needs input too, unless the user's note
    (``caption``) led to it: then the folders are created without asking.
    """
    if extraction.question:
        return "the classifier asked a question"
    if extraction.confidence < min_confidence:
        return f"confidence {extraction.confidence:.2f} < {min_confidence:.2f}"
    if extraction.category_path not in index and not (caption and caption.strip()):
        return f"proposed new category {extraction.category_path!r}"
    return None


def _parent_of(path: str) -> str | None:
    """The path directly above ``path`` (``None`` for a top level)."""
    return path.rsplit("/", 1)[0] if "/" in path else None


def new_path_descriptions(extraction: ExtractionResult) -> tuple[str | None, str | None]:
    """(leaf, parent) descriptions for creating ``extraction.category_path``."""
    option = next((o for o in extraction.options if o.path == extraction.category_path), None)
    leaf = extraction.category_description or (option.description if option else None)
    parent = option.parent_description if option else None
    if parent is None:
        above = _parent_of(extraction.category_path)
        parent = next((o.description for o in extraction.options if o.path == above), None)
    return leaf, parent


def ensure_question(extraction: ExtractionResult) -> tuple[str, list[CategoryOption]]:
    """The question + options stored on a file that needs the user's input.

    Uses the model's own question when it asked one; otherwise phrases a
    short English one around the chosen path. The chosen path is always
    an option.
    """
    options = list(extraction.options)
    if not any(option.path == extraction.category_path for option in options):
        # validate_extraction already added a *new* chosen path, so this
        # one exists (the low-confidence case).
        options.insert(0, CategoryOption(path=extraction.category_path, is_new=False))
    if extraction.question:
        return extraction.question, options[:MAX_OPTIONS]
    chosen = next(option for option in options if option.path == extraction.category_path)
    question = (
        f"Create a new folder {chosen.path} for this file?"
        if chosen.is_new
        else f"Not sure where this belongs. File it under {chosen.path}?"
    )
    return question, options[:MAX_OPTIONS]


def resolve_extracted_text(text: str | None, extraction: ExtractionResult) -> str:
    """The text stored in ``files.extracted_text``.

    PDF/txt files keep their extracted text layer; images have none, so
    the model's verbatim transcription is used instead (``transcription``
    is a required field, so a document with visible text always yields
    something searchable).
    """
    return (text or "").strip() or (extraction.transcription or "").strip()


async def classify_with_retry(
    text: str | None,
    image_bytes: bytes | None,
    mime_hint: str | None,
    index: CategoryIndex | None = None,
    caption: str | None = None,
) -> dict:
    """Run the classification LLM call, retrying once on invalid JSON.

    ``index`` is the live category tree (rendered into the prompt with
    descriptions); when omitted the configured CATEGORIES setting is
    used. ``caption`` is the user's note on the upload (e.g. "work
    dinner"), passed to the model as the strongest filing hint. Any upstream failure raises ``IngestError`` immediately; the
    file then fails with the error message and can be reprocessed later.
    """
    settings = get_settings()
    if index is None:
        index = CategoryIndex.from_names(settings.category_list)
    messages = _build_classify_messages(text, image_bytes, mime_hint, index, caption)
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
    text: str | None,
    image_bytes: bytes | None,
    mime_hint: str | None,
    index: CategoryIndex,
    caption: str | None = None,
) -> list[dict]:
    """Build the chat messages for classification (text and/or image)."""
    settings = get_settings()
    system = CLASSIFY_SYSTEM_PROMPT.format(categories=index.describe_for_prompt())
    body = text or "Analyse this document."
    note = (caption or "").strip()
    if note:
        body = f'Note from the user about this file: "{note}"\n\n{body}'

    user_content: str | list
    if image_bytes is not None and settings.llm_vision_enabled:
        # The image was already resized to ~1600px before this point.
        b64 = base64.b64encode(image_bytes).decode("ascii")
        mime = mime_hint or "image/jpeg"
        user_content = [
            {"type": "text", "text": body},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
        ]
    else:
        user_content = body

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

    # 1. Load the record and its bytes, plus the live category list.
    async with session_factory() as session:
        file_record = await session.get(File, file_id)
        if file_record is None:
            return
        source_path = _stored_path(file_record)
        data = await asyncio.to_thread(source_path.read_bytes)
        mime_type = file_record.mime_type
        caption = file_record.caption
        index = await categories_service.load_index(session)
        if not len(index):
            # Empty table: fall back to the configured list so
            # classification can still run.
            index = categories_service.CategoryIndex.from_names(settings.category_list)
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

    # 3. Classify and extract structured data (one LLM call). The model
    # sees the live category tree and may reuse a path, propose a new one
    # or ask the user a question.
    raw = await classify_with_retry(text, image_bytes, mime_type, index, caption)
    extraction = validate_extraction(raw, index)
    reason = review_reason(extraction, index, settings.classify_min_confidence, caption)
    needs_review = reason is not None
    logger.info(
        "Ingest %s: classified as %s (confidence %.2f, city=%r, merchant=%r)%s",
        file_id,
        extraction.category_path,
        extraction.confidence,
        extraction.city,
        extraction.merchant,
        f" — needs input: {reason}" if reason else "",
    )

    # 4. Organise: file it, or keep it in _inbox with a question for the
    # user (it is still indexed below, so it stays searchable).
    question, options = ensure_question(extraction) if needs_review else (None, [])
    # Images have no text layer: the model's verbatim transcription is the
    # extracted text, so full-text search also covers the line items.
    extracted_text = resolve_extracted_text(text, extraction)
    searchable = build_searchable_text(extraction, extracted_text, caption)

    async with session_factory() as session:
        file_record = await session.get(File, file_id)
        if file_record is None:
            return
        file_record.category = extraction.category_path
        file_record.location_city = extraction.city
        file_record.merchant = extraction.merchant
        file_record.document_date = extraction.document_date
        file_record.total_amount = extraction.total_amount
        file_record.currency = extraction.currency
        file_record.extracted_text = extracted_text
        file_record.extracted_data = extraction.model_dump(mode="json")
        file_record.summary = extraction.summary
        file_record.tags = extraction.tags
        file_record.confidence = extraction.confidence
        file_record.question = question
        file_record.options = [option.model_dump() for option in options] or None

        if needs_review:
            logger.info("Ingest %s: asking %r — keeping it where it is", file_id, question)
        else:
            if extraction.category_path not in index:
                # The user's note named a folder that does not exist yet
                # (e.g. "work dinner" -> bills/work/restaurant): create it.
                leaf, parent = new_path_descriptions(extraction)
                await categories_service.ensure_path(
                    session,
                    extraction.category_path,
                    description=leaf,
                    parent_description=parent,
                    fallback_description=f'Created from your note "{caption}"',
                )
                index = await categories_service.load_index(session)
            stem = storage.build_file_stem(
                extraction.document_date,
                extraction.merchant,
                extraction.total_amount,
                fallback=Path(file_record.original_filename).stem,
            )
            await categories_service.place_file(file_record, index, new_stem=stem)
            logger.info("Ingest %s: filed to %s", file_id, file_record.stored_path)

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

    # 7. A payment deadline or appointment on the document becomes a
    # suggestion (todo / calendar entry) the user can confirm in the app.
    try:
        await suggestions.suggest_from_extraction(session_factory, file_id, extraction)
    except Exception:
        logger.exception("Ingest %s: could not create a deadline suggestion", file_id)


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
        # extraction so the index reflects user edits. Rows ingested
        # before ``transcription`` became required may lack it.
        merged = dict(file_record.extracted_data or {})
        merged.setdefault("transcription", "")
        if file_record.category:
            merged.pop("category", None)
            merged["category_path"] = file_record.category
        if file_record.location_city:
            merged["city"] = file_record.location_city
        if file_record.merchant:
            merged["merchant"] = file_record.merchant
        if file_record.document_date:
            merged["document_date"] = file_record.document_date.isoformat()
        extraction = ExtractionResult.model_validate(merged)
        searchable = build_searchable_text(
            extraction, file_record.extracted_text or "", file_record.caption
        )
    await _index_file(session_factory, file_id, searchable)