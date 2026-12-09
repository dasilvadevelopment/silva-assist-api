# Silva Assist API

FastAPI backend service for Silva Assist.

## Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/)
- Docker (for the local PostgreSQL + pgvector database)
- Tesseract OCR (only when `LLM_VISION_ENABLED=false`):
  `sudo apt install tesseract-ocr tesseract-ocr-nld`

## Getting started

```bash
# Create the virtual environment and install dependencies
uv sync

# Copy the example environment file and adjust as needed
cp .env.example .env

# Start PostgreSQL 17 + pgvector
docker compose up -d db

# Apply database migrations
uv run alembic upgrade head

# Run the API in development mode
uv run uvicorn app.main:app --reload
```

On first startup the API also downloads the embedding model
(`intfloat/multilingual-e5-large`, ~2 GB) used for RAG search.

## Development with the app (phone over Tailscale)

The Expo app (`../silva-assist-ui`) reaches the API over Tailscale, so
run the API bound to all interfaces:

```bash
uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

Windows Firewall: allow TCP 8000 **only from the Tailscale range**
(`100.64.0.0/10` is the carrier-grade NAT range Tailscale uses), so the
port stays closed on the LAN:

```powershell
netsh advfirewall firewall add rule name="Silva Assist API (Tailscale)" dir=in action=allow protocol=TCP localport=8000 remoteip=100.64.0.0/10
```

The app reads its API base URL from `EXPO_PUBLIC_API_URL` in its local
`.env` (see the UI repo's `.env.example`). In development it points at
this laptop's Tailscale MagicDNS name:

```
EXPO_PUBLIC_API_URL=http://acer-predator.taile3e54e.ts.net:8000
```

When the API moves to the server (an LXC behind Tailscale Serve), only
that variable changes — e.g. `https://silva.<tailnet>.ts.net`. Nothing
in the app hardcodes a scheme or host.

Storage maintenance: `uv run python -m scripts.check_storage` compares
`STORAGE_ROOT` on disk with the `files` table and reports orphan files
(on disk, no DB row) and DB rows whose file is missing; add
`--delete-orphans` to remove the orphans.

## File upload & ingestion

Upload documents or photos to `POST /api/files` (multipart). The API
stores the original in `STORAGE_ROOT/_inbox`, then a single background
worker (concurrency 1, matching the LLM server's `-np 1`) extracts text
via the LLM, classifies the document, files it under
`STORAGE_ROOT/<category>/<city>/<date>_<merchant>_<total>.<ext>` and
indexes it for search.

```bash
curl -F "files=@bill.jpg" http://127.0.0.1:8000/api/files
# -> [{"id": "...", "status": "pending", "created": true, "file": {...}}]

# Poll the status
curl http://127.0.0.1:8000/api/files/<id>

# List, filter, correct, reprocess, delete
curl "http://127.0.0.1:8000/api/files?category=bills&limit=20"
curl http://127.0.0.1:8000/api/files/facets
curl -X PATCH http://127.0.0.1:8000/api/files/<id> -H 'Content-Type: application/json' -d '{"city": "Amsterdam"}'
curl -X POST http://127.0.0.1:8000/api/files/<id>/reprocess
curl -X DELETE http://127.0.0.1:8000/api/files/<id>
```

Files classified with confidence below `CLASSIFY_MIN_CONFIDENCE` stay in
`_inbox` with status `needs_review` (still searchable); a `PATCH` with
corrections moves them and marks them `done`. Failures keep the file in
`_inbox` with status `failed` and the error message; re-upload the same
bytes or `POST /{id}/reprocess` to retry. Unfinished files (pending or
processing) are automatically re-queued on startup.

## Search & RAG chat

Hybrid search combines pgvector similarity with Postgres full-text
search (`simple` config, so Dutch and English both work), merges the two
rankings with Reciprocal Rank Fusion and returns one hit per file
(best chunk as snippet). Metadata filters and a limit are supported:

```bash
curl "http://127.0.0.1:8000/api/search?q=restaurant+rekening&category=bills&limit=6"
# -> {"query": "...", "results": [{"file_id", "filename", "category", "city",
#     "document_date", "merchant", "total_amount", "currency", "snippet", "score"}]}

# Aggregates over processed files (sum/count by category, city, month)
curl "http://127.0.0.1:8000/api/files/stats?category=bills&from=2026-01-01"
```

The chat endpoint can ground answers in the ingested files with
`use_files: true` (plus optional `filters`). The latest user message is
rewritten into a standalone search query using the history, the hybrid
search runs (top `RAG_MAX_SOURCES`, default 6), the chunks are injected
as numbered sources, and the answer streams as usual. A final
`event: sources` SSE frame carries the source list (file ids, filenames,
snippets) for the UI. Questions about totals ("hoeveel heb ik
besteed?") additionally include the structured aggregates:

```bash
curl -N http://127.0.0.1:8000/api/llm/chat \
  -H 'Content-Type: application/json' \
  -d '{"model": "qwen4", "messages": [{"role": "user", "content": "wat stond er op de bon?"}], "use_files": true}'
```

If the embedding model is unavailable the search endpoints return 503;
a failing query rewrite falls back to the original user message.

## Useful URLs

- API root: http://127.0.0.1:8000/
- Health check: http://127.0.0.1:8000/health
- Interactive docs (Swagger): http://127.0.0.1:8000/docs

## Tests

```bash
uv run pytest
```

Unit tests run everywhere. DB-backed tests (startup recovery, upload
dedupe) run against the compose Postgres and are skipped with a clear
message when it is unreachable.

## Project layout

```
silva-assist-api/
├── app/
│   ├── main.py              # FastAPI app + lifespan (worker, recovery)
│   ├── core/
│   │   ├── config.py        # settings (env / .env via pydantic-settings)
│   │   ├── database.py      # async engine + session (asyncpg)
│   │   └── llm.py           # shared LLM-server helpers
│   ├── models/
│   │   └── files.py         # File + FileChunk (pgvector, tsvector)
│   ├── schemas/
│   │   └── files.py         # Pydantic request/response schemas
│   ├── services/
│   │   ├── ingest.py        # pipeline + single-worker queue + recovery
│   │   ├── chunking.py      # ~350-word chunks with 50-word overlap
│   │   ├── embeddings.py    # fastembed wrapper (dim checked at startup)
│   │   ├── search.py        # hybrid (vector + FTS) search, RRF, stats
│   │   ├── rag.py           # query rewrite + RAG context builder
│   │   ├── extract.py       # PDF text / rasterised scanned pages
│   │   ├── images.py        # resize for vision, HEIC, OCR fallback
│   │   └── storage.py       # slugify, path building, atomic moves
│   └── api/
│       └── routes/
│           ├── health.py    # /health endpoint
│           ├── llm.py       # /api/llm proxy (chat, models) + RAG mode
│           ├── search.py    # /api/search hybrid search
│           └── files.py     # /api/files upload, management, stats
├── alembic/                 # migrations (0001: schema + indexes)
├── docker-compose.yml       # pgvector/pgvector:pg17
├── tests/
└── pyproject.toml
```
