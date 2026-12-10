---
id: 002
title: File upload, auto-organising, and RAG search
date: 2026-12-07
tool: Cline
projects: [silva-assist-api, silva-assist-ui]
depends_on: 001-llm-chat-screen
status: draft   # draft → used → done
---

## Goal
Upload files and photos from the app (e.g. a photo of a restaurant bill). The backend reads each file with the LLM, files it into a folder structure (e.g. `bills/<city>/`), stores the extracted data, and makes everything searchable, both directly and from the chat (RAG).

## Prompt

# Role
You are a senior full-stack developer experienced with FastAPI, async SQLAlchemy, PostgreSQL/pgvector, RAG pipelines, React Native and TypeScript. You write clean, typed, maintainable code that fits the existing project conventions. Before writing anything, inspect both projects, including the LLM chat feature that already exists (the `/api/llm` router and the Chat screen). Reuse its settings, HTTP client and streaming code instead of duplicating them. Do not add libraries unless they're needed; if you add one, explain why.

# Project layout
silva/
├── silva-assist-api/   → FastAPI backend (currently stateless, no database yet)
│   └── prompts/        → prompt history (leave alone)
└── silva-assist-ui/    → React Native frontend

# Context
- LLM: OpenAI-compatible server at `LLM_BASE_URL` (`http://100.108.35.113:8080/v1`, llama.cpp via llama-swap), model `qwen4` (Qwen4-35B-A3B, vision enabled). It supports `response_format` with a JSON schema for structured output.
- Vision is enabled on the model. Keep an OCR fallback (see below), switched by a setting, in case a non-vision model is used later.
- The API currently runs in dev on my laptop (Linux Mint, Docker available). Later it will run in an LXC on my Proxmox server, with files on a ZFS dataset (e.g. `/datapool/silva`) and the app on phones and tablets over Tailscale. Everything must be configurable through env vars. No hardcoded paths or IPs.
- Bills and documents are mostly **Dutch**, sometimes English.

# Task
Build file ingestion, auto-organising, and search/RAG, in three phases. **Stop after each phase**, summarise what you did and how to test it, and wait for my OK before starting the next one.

## Phase 1: Backend foundation and ingestion

### Infrastructure
- Add a `docker-compose.yml` to silva-assist-api with **PostgreSQL 17 + pgvector** (`pgvector/pgvector:pg17` image), a named volume, and a healthcheck. The same compose file must work later in the LXC.
- SQLAlchemy 2.0 (async, `asyncpg`) + **Alembic** migrations. Enable the `vector` extension in the first migration.
- New settings (add them to `.env.example` with comments):
  - `DATABASE_URL`
  - `STORAGE_ROOT` (dev default `./data/files`, prod `/datapool/silva`)
  - `LLM_VISION_ENABLED` (bool, default `true`)
  - `EMBEDDING_MODEL` (default `intfloat/multilingual-e5-large`)
  - `CATEGORIES` (default: `bills,receipts,invoices,documents,manuals,photos,other`)
  - `CLASSIFY_MIN_CONFIDENCE` (default `0.6`)
  - `MAX_UPLOAD_MB`

### Data model
- `files`: id (uuid), original_filename, stored_path (relative to STORAGE_ROOT), mime_type, size, sha256 (unique, for dedupe), category, location_city, merchant, document_date, total_amount, currency, extracted_text, extracted_data (JSONB, the full structured extraction), summary, tags (array), status (`pending|processing|done|failed|needs_review`), error, confidence, created_at, updated_at.
- `file_chunks`: id, file_id (FK, cascade), chunk_index, content, embedding (`vector(<dim of EMBEDDING_MODEL>)`), plus a generated `tsvector` column for full-text search (`simple` config, so Dutch and English both work). Add an HNSW index on the embedding and a GIN index on the tsvector.

### Upload endpoint
- `POST /api/files` (multipart, one or more files). Validate size and type: images (jpg, png, heic → convert to jpg), PDF, txt/md.
- Compute the sha256. If it already exists, return the existing record instead of storing a duplicate.
- Save the original to `STORAGE_ROOT/_inbox/<uuid>.<ext>`, create the DB row as `pending`, start processing in the background (FastAPI `BackgroundTasks` is fine for now; keep the processing function isolated so it can move to a proper worker later), and return immediately with the id and status.

### Processing pipeline (`services/ingest.py`)
1. **Text extraction**
   - PDF: extract the text layer (`pypdf` or `pymupdf`). If there is almost no text, rasterise the first pages and treat them as images.
   - Images:
     - if `LLM_VISION_ENABLED`: send the image (base64 `image_url` content part, resized to max ~1600px on the long side) to the LLM, asking for a transcription plus the structured fields below
     - else: OCR with Tesseract (`pytesseract`, languages `nld+eng`), then send the text to the LLM. Note the system package needed for Tesseract in the README.
2. **Classification and extraction**: one LLM call with `response_format` JSON schema, returning:
   `category` (must be one of CATEGORIES), `confidence` (0–1), `merchant`, `city`, `address`, `document_date` (ISO), `total_amount`, `currency`, `line_items` [{name, qty, price}], `vat`, `payment_method`, `summary` (1–2 sentences), `tags` (≤ 8), `language`.
   The system prompt must say: only use what is visible in the document, use null when unsure, and never guess a city.
   Validate the response with Pydantic. Retry once on invalid JSON.
3. **Organise**
   - Folder: `STORAGE_ROOT/<category>/<city>/`. Use `unknown-location` if there's no city.
   - Filename: `<YYYY-MM-DD>_<merchant-slug>_<total>.<ext>`, e.g. `2026-12-05_de-gouden-leeuw_47.50.jpg`. Slugify names (lowercase, ascii, hyphens). Add `-2`, `-3` on collisions.
   - Move the file atomically from `_inbox` and update `stored_path`.
   - If confidence < `CLASSIFY_MIN_CONFIDENCE`: leave the file in `_inbox` with status `needs_review`.
4. **Index**: build one searchable text per file (summary + merchant + city + date + amount + tags + extracted text), split it into chunks (~800 tokens, 100 overlap), embed the chunks with **fastembed** (CPU, model loaded once at startup and reused, using e5's `passage:`/`query:` prefixes), and store them in `file_chunks`.
5. Set the status to `done`, or `failed` with the error message. A failure must never leave the file lost or orphaned.

### Other file endpoints
- `GET /api/files` (filters: category, city, date range, status; paginated), `GET /api/files/{id}`, `GET /api/files/{id}/content` (serves the original file).
- `PATCH /api/files/{id}`: correct category/city/merchant/date. This moves the file to the right folder and re-indexes it.
- `POST /api/files/{id}/reprocess`, `DELETE /api/files/{id}` (removes the file, its rows and its chunks).
- `GET /api/files/facets`: categories and cities with counts, for the UI filters.

## Phase 2: Search and RAG

- `GET /api/search?q=...&category=&city=&from=&to=&limit=`: **hybrid search**. Run a vector similarity search (cosine on the embedded query) and Postgres full-text search, merge them with Reciprocal Rank Fusion, apply the metadata filters, and group the results per file (best chunk as snippet).
- Extend `POST /api/llm/chat` with an optional `use_files: bool` (+ optional filters). When true:
  1. Ask the LLM to rewrite the latest user message into a standalone search query, using the history. Keep this call short and non-streaming.
  2. Run the hybrid search (top ~6 chunks).
  3. Add the chunks to the system message as numbered sources (file id, filename, date, merchant), with the instruction to answer only from them, cite them as [1], [2], and say so if the answer isn't in the files.
  4. Stream the answer as before, and send the sources to the client as a final SSE event (`event: sources`) so the app can show them.
- Questions that need numbers, like "how much did I spend at restaurants in Amsterdam in November?", should use the structured columns. Add a simple `GET /api/files/stats` (sum/count grouped by category/city/month with filters) and let the RAG step include those stats when the query is about totals. Keep it simple; no agent framework.

## Phase 3: Frontend

1. **Upload**
   - "Add" button (FAB or header) with three options: take a photo (camera), pick from the gallery, pick a document. Use `expo-image-picker`/`expo-document-picker` if the project uses Expo, otherwise the equivalent bare RN libraries. Add the required camera/photo permissions and their descriptions.
   - Upload with progress, then show the file's status and poll `GET /api/files/{id}` until it's `done`/`needs_review`/`failed`.
   - When it's done, show a result card: category, city, merchant, date, total, summary, with an **Edit** button to correct the fields (PATCH).
2. **Files screen** (new tab): browse by category → city → files (use `/facets`), with a search bar that calls `/api/search` (debounced) and highlights the snippets. Tapping a file opens a detail view with an image/PDF preview (via `/content`), all extracted fields, and edit/reprocess/delete actions. Add a "Needs review" section at the top when there are any.
3. **Chat integration**: a "Search my files" toggle in the chat input bar. When it's on, send `use_files: true`, and render the `sources` event as tappable source chips under the answer that open the file detail.
4. Types for every API response. Keep the API calls in an `filesApi` module and the logic in hooks (`useUpload`, `useFiles`, `useSearch`).

# Quality
- Async everywhere on the backend. No blocking calls in request handlers (run fastembed and Tesseract in a threadpool).
- Pydantic schemas for every request and response.
- Log each pipeline step with the file id.
- Add pytest tests for: slugify/path building, dedupe, the JSON-schema parsing and validation of the LLM output (mock the LLM), and hybrid search ranking (with a test DB through the compose file).
- Update the README: how to start Postgres, run migrations, the env vars, and the system dependencies (Tesseract).

# Process
1. Explore both projects first and give me a short plan for **Phase 1**: files to create or change, new dependencies, and any decisions you'd make differently and why.
2. Wait for my OK, implement Phase 1, and give me test steps, including:
   - `docker compose up -d` and `alembic upgrade head`
   - a `curl -F "files=@bill.jpg"` upload, then a `curl` on the file's status until it's done
   - `ls -R` on STORAGE_ROOT to show where the file ended up
3. Repeat for Phase 2 (`curl` examples for `/api/search` and a `curl -N` chat with `use_files: true`) and Phase 3.

## Result / notes
<!-- Fill in after each phase: what Cline changed, decisions it made, what you had to fix, commit hashes. -->
- Phase 1: done on branch `file-ingest-rag` (all working-tree changes committed).
  - Infrastructure: `docker-compose.yml` (pgvector/pgvector:pg17, named volume, healthcheck,
    port bound to 127.0.0.1), SQLAlchemy 2.0 async + Alembic (`0001` migration: `vector`
    extension, `files` + `file_chunks` with generated tsvector (simple, GIN) and HNSW cosine
    index). Settings and `.env.example` updated (DATABASE_URL, STORAGE_ROOT, LLM_VISION_ENABLED,
    EMBEDDING_MODEL, CATEGORIES, CLASSIFY_MIN_CONFIDENCE, MAX_UPLOAD_MB, LLM_EXTRACTION_MODEL).
  - Agreed deviations from the prompt text:
    - Embedding column fixed at `vector(1024)` (e5-large); startup probe fails loudly on
      dimension mismatch.
    - Chunks are ~350 words with 50 words of overlap (word-based, safe under e5's 512-token
      limit) instead of ~800 tokens / 100 overlap.
    - Processing runs through an in-memory asyncio queue with a single worker (LLM server runs
      `-np 1`), not per-upload BackgroundTasks; `process_file` stays isolated for a future
      worker. On startup, pending/processing files are reset to pending and re-enqueued
      oldest first.
    - `needs_review` files are fully indexed (searchable while awaiting correction); PATCH
      moves them out of `_inbox` and marks them `done`.
    - Re-uploading bytes whose record is `failed` resets the same row to pending and re-queues
      it (instead of returning the failed record).
    - `LLM_EXTRACTION_MODEL` setting added so extraction can use a different (e.g. vision)
      model than chat; falls back to `LLM_DEFAULT_MODEL`.
  - Endpoints: POST/GET/PATCH/DELETE `/api/files`, GET `/{id}`, `/{id}/content`,
    POST `/{id}/reprocess`, GET `/facets` (plus a `search=` text filter on the list endpoint).
  - Tests: 46 pass — unit (slugify/paths, chunking, schema validation with mocked LLM, queue,
    retry-once) and DB-backed against compose Postgres (startup recovery, dedupe, failed
    re-upload reset, 415/413). `alembic upgrade head` verified against the compose database.
  - Committed on branch `file-ingest-rag` (see `git log`; "Add file ingestion pipeline with
    RAG indexing (Phase 1)").
- Phase 2: done on branch `file-ingest-rag` (see `git log`).
  - `app/services/search.py`: `hybrid_search()` runs a cosine-distance
    pgvector leg and a `plainto_tsquery('simple', q)`/`ts_rank` FTS leg
    (each fetching `max(30, limit*3)` candidates), merges them with
    Reciprocal Rank Fusion (`RRF_K = 60`) and returns one hit per file
    (best chunk as ≤800-char snippet). `compute_stats()` returns
    count + `sum(total_amount)` overall and grouped by category/city/
    month, restricted to `done`/`needs_review` files. Both share the
    same `FileFilter` conditions.
  - `app/services/rag.py`: `rewrite_query()` (short non-streaming LLM
    call with up to 6 history messages / 300 chars each; falls back to
    the original user message when the LLM server is unreachable),
    `wants_stats()` (EN+NL keyword heuristic for total questions),
    `build_rag_context()` (numbered sources + cite-only instruction +
    optional stats block).
  - `GET /api/search` (new router, registered in `main.py`),
    `GET /api/files/stats` (registered above `/{file_id}` so it is not
    swallowed by the UUID route).
  - `POST /api/llm/chat` gained `use_files: bool` + optional `filters`.
    RAG mode injects the context as a system message right before the
    last user message, streams the answer unchanged, and emits a final
    `event: sources` frame before `data: [DONE]` (re-emitted if the
    upstream never sends `[DONE]`). Non-RAG streaming stays
    byte-identical to upstream (covered by an existing test).
  - New setting `RAG_MAX_SOURCES` (default 6) = retrieval limit.
  - Tests: 87 pass (+41). `tests/test_search.py` covers RRF ordering,
    snippet truncation, the stats keyword heuristic (EN+NL), context
    building, rewrite fallback, and DB-backed hybrid search/stats/routes
    with a deterministic fake embedder; `tests/test_llm.py` adds the
    RAG chat cases (sources frame placement, context injection, stats
    block, filter passthrough, 503 without embedder).
- Phase 3:
