# Silva API

FastAPI backend service for Silva.

This README covers development on the laptop. To run it permanently on
the homelab (CT 119 on hooyah, `https://silva.taile3e54e.ts.net`), see
[INSTALL.md](INSTALL.md).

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

## Login

Single user. Every endpoint except `/health` and `/api/auth/login`
needs `Authorization: Bearer <token>`. Set it up once:

```bash
uv run python scripts/hash_password.py      # asks username + password (twice, no echo)
# -> writes AUTH_USERNAME and AUTH_PASSWORD_HASH into .env; restart the API
#    (run it again to change the password; --print only prints the hash)
```

```bash
curl -X POST http://127.0.0.1:8000/api/auth/login -H 'Content-Type: application/json' \
  -d '{"username": "kevin", "password": "...", "device": "laptop"}'
# -> {"token": "silva_...", "token_type": "bearer", "username": "kevin"}
curl -H "Authorization: Bearer silva_..." http://127.0.0.1:8000/api/files
curl -X POST -H "Authorization: Bearer silva_..." http://127.0.0.1:8000/api/auth/logout   # revokes it
curl -H "Authorization: Bearer silva_..." http://127.0.0.1:8000/api/auth/me
```

- Tokens are random, long-lived and stored only as SHA-256 hashes
  (`api_tokens`); each login (device) gets its own, and logout revokes
  just that one.
- Failed logins: at most `AUTH_LOGIN_MAX_ATTEMPTS` per client per
  `AUTH_LOGIN_WINDOW_SECONDS`, then `429` with `Retry-After`.
- File bytes (`/api/files/{id}/content`) also open with the signed link in
  each file's `content_url` (valid ~1–2 × `AUTH_CONTENT_LINK_MINUTES`),
  so image previews and "Open original" need no header. Changing the
  password (or `AUTH_SIGNING_KEY`) invalidates those links.
- Without `AUTH_PASSWORD_HASH` nobody can log in (`503`) and everything
  else answers `401`.
- `/docs` stays reachable for development; use its **Authorize** button
  with a token to try protected endpoints.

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
netsh advfirewall firewall add rule name="Silva API (Tailscale)" dir=in action=allow protocol=TCP localport=8000 remoteip=100.64.0.0/10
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
`STORAGE_ROOT/<category>[/<subcategory>…][/<city>]/<date>_<merchant>_<total>.<ext>` and
indexes it for search.

### Category tree and folder layout

Categories form a tree of up to five levels — a top-level category
and nested subcategories, e.g. `bills/restaurant`, `dnd/characters` or
`bills/work/restaurant` —
each with a one-line description the classifier sees. A top-level
category's `use_location` flag decides whether files get a city folder:

| `use_location` | Layout | Example |
| --- | --- | --- |
| true | `<category>/<subcategory…>/<city>/<file>` | `bills/work/restaurant/delft/…` |
| false | `<category>/<subcategory…>/<file>` | `dnd/characters/…` |

Without subcategories those levels are left out; the city folder always
sits below the deepest category. Seeded: `bills`
(per city) with `restaurant`, `groceries`, `energy`, `telecom`,
`insurance`; `receipts` (per city); `invoices`, `documents`, `manuals`,
`photos`, `other`.

```bash
curl http://127.0.0.1:8000/api/categories                    # the tree, with file counts
curl -X POST http://127.0.0.1:8000/api/categories -H 'Content-Type: application/json' \
  -d '{"name": "characters", "parent": "dnd", "description": "D&D character sheets"}'
curl -X PATCH http://127.0.0.1:8000/api/categories/bills/energy -H 'Content-Type: application/json' \
  -d '{"name": "utilities"}'                                  # rename (files move on disk)
curl -X PATCH http://127.0.0.1:8000/api/categories/bills/energy -H 'Content-Type: application/json' \
  -d '{"parent": null}'                                       # move to the top level
curl -X PATCH http://127.0.0.1:8000/api/categories/dnd -H 'Content-Type: application/json' \
  -d '{"use_location": true}'                                 # add a city level
curl -X DELETE http://127.0.0.1:8000/api/categories/bills/telecom   # its files move up to bills
```

Every change that affects where files live moves them on disk in the
same request (empty folders are pruned), so the folders always match the
tree. `?category=bills` filters (list, search, stats) include its
subcategories.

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

### Notes (captions)

An upload can carry a note for all its files — `caption` in the
multipart form — such as "work dinner" or "holiday Portugal". It is
stored on the file (`caption`), added to its searchable text, and given
to the classifier as the strongest hint for the folder: "work dinner" on
a restaurant bill → `bills/work/restaurant`. Paths are made as precise
as the note allows (up to five levels). When the note makes the folder
clear, missing folders are created and the file is filed without a
question; when it could mean several things, the classifier asks with
options instead of guessing.

```bash
curl -F "files=@dinner.jpg" -F "caption=work dinner" http://127.0.0.1:8000/api/files
# Add or change the note later and re-file ("" clears it):
curl -X POST http://127.0.0.1:8000/api/files/<id>/reprocess \
  -H 'Content-Type: application/json' -d '{"caption": "holiday Portugal"}'
```

### Clarifying questions

The classifier sees the whole category tree with descriptions and
returns a `category_path`. It always prefers an existing path, prefers a
new subcategory over a new top-level category, and never falls back to
`other` when a sensible new category can be proposed (a D&D character
sheet → `dnd/characters`, new).

A file **needs your input** when confidence is below
`CLASSIFY_MIN_CONFIDENCE`, the chosen path is new, or the model asked a
question. It then stays in `_inbox` with status `needs_review` (still
indexed and searchable), carrying a `question` and 2–4 `options`:

```json
{"question": "This looks like a restaurant bill. Put it in bills/restaurant, or make a separate top-level folder restaurant?",
 "options": [{"path": "bills/restaurant", "is_new": false, ...},
             {"path": "restaurant", "is_new": true, "description": "Restaurant, café and bar bills", ...}]}
```

Answer with one of the options or any custom path. Missing categories
are created with the proposed description (editable later via
`/api/categories`), the file is moved into place and set to `done`:

```bash
curl -X POST http://127.0.0.1:8000/api/files/<id>/answer -H 'Content-Type: application/json' \
  -d '{"path": "bills/restaurant"}'
curl "http://127.0.0.1:8000/api/files?status=needs_review"      # all open questions
```

A `PATCH` with corrections also files a waiting document (and clears
its question).

**Take the suggestions.** Every waiting file also has the model's own
pick (its `category`/`subcategory`). `POST /api/files/accept-suggestions`
files them all there in one go (oldest first; `{"file_ids": [...]}` for
only some), creating missing folders. Files without a suggestion stay;
the result lists `accepted`, `skipped`, `failed` and `created_folders`.
In the app: "Take suggestion" on each question, and "Accept all
suggestions" on the Files tab.

### Browsing folders

`GET /api/files/browse?path=bills/restaurant` lists one folder's
subfolders and files, derived from the stored paths — so it is exactly
what is on disk (category → subcategory → city → files, plus `_inbox`).
Folders carry a `kind` (`category`, `subcategory`, `city`, `inbox`), a
display `label` (the original city spelling) and a recursive
`file_count`.

Failures keep the file in
`_inbox` with status `failed` and the error message; re-upload the same
bytes or `POST /{id}/reprocess` to retry. Unfinished files (pending or
processing) are automatically re-queued on startup.

## Saved chats

Chats are stored on the server (`chats`, `chat_messages`), so the app only
sends the new message and can reopen any earlier chat.

```bash
curl -X POST $API/api/chats -H "$AUTH" -H 'Content-Type: application/json' -d '{}'   # -> {"id": ...}
curl -X POST $API/api/chats/<id>/messages -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"model": "qwen4", "content": "Wanneer verloopt mijn autoverzekering?"}'          # -> queued
curl -N $API/api/chats/<id>/events -H "$AUTH"           # SSE: follow the answers until idle
curl -N -X POST $API/api/chats/<id>/reply -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"model": "qwen4", "content": "..."}'               # send + follow that one answer (SSE)
curl -X POST $API/api/chats/<id>/stop -H "$AUTH"         # stop the running answer
curl -X DELETE $API/api/chats/<id>/queue/<queued_id> -H "$AUTH"
curl "$API/api/chats?q=insurance" -H "$AUTH"           # list (newest first) / search
curl $API/api/chats/<id> -H "$AUTH"                    # with all messages
curl -X PATCH $API/api/chats/<id> -H "$AUTH" -H 'Content-Type: application/json' -d '{"title": "Insurance"}'
curl -X DELETE $API/api/chats/<id> -H "$AUTH"
```

For every reply the model gets: a system prompt with today's date
(`TIMEZONE`), the chat's running summary, related turns from *other*
chats, and the chat's recent messages.

- **Long chats**: once the unsummarised messages exceed
  `CHAT_CONTEXT_CHARS`, the oldest are folded into a running summary by
  the LLM; the newest `CHAT_KEEP_RECENT` always stay verbatim.
- **Recall across chats**: each finished turn (question + answer) is
  embedded with the e5 model. A new message is compared with turns from
  other chats; up to `CHAT_RECALL_LIMIT` with similarity ≥
  `CHAT_RECALL_MIN_SCORE` (default 0.82) are passed to the model, and the
  stream says which (`event: recall`), so the app can show "Remembered
  from …". Measured with the real model: a Dutch question about the car
  insurance matched the English chat about it at 0.85; unrelated
  questions scored 0.77–0.81.
- **Answers run on the server.** A message goes into the chat's queue
  (`chat_queue`) and is answered in order, whether or not anyone is
  connected — locking the phone doesn't stop it. Messages sent while
  Silva is answering wait their turn (`GET /api/chats/<id>` lists them
  under `queued`, with `answering`); `"interrupt": true` (voice) stops the
  running answer and goes first. While a proposed change waits for
  Confirm/Cancel (`paused`) the queue waits too; confirming continues
  that answer on the server, then the queue goes on. A queue that was
  waiting when the API restarted is picked up on startup.
- `/events` replays the running answer and follows the queue: each
  answer is wrapped in `event: run` … `event: run_end` (`message_id`,
  `stopped`); `event: idle` ends the stream. Inside, as before:
  `event: chat` (`chat_id`, title), deltas, `tool`, `status`, `sources`,
  `confirm`. The answer is saved when it ends — also when stopped.
- An answer that finishes while nobody follows the chat is pushed
  (channel "Chat"; the link `silva://chat?id=…` opens that chat).
- `POST /api/chats/<id>/uploads` records files sent from the chat with their
  note; they are shown when the chat is reopened, never sent to the model.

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

## Assistant: tools, memory, planning, notifications, voice

After `git pull`: `uv sync` and `uv run alembic upgrade head` (migrations
0008 assistant, 0009 notifications, 0013 workout templates, 0014 chat
queue) before starting the API.

### Tools and confirmations

Every chat reply runs through a small agent loop (`app/services/agent.py`):
the model (`qwen4`, llama-server needs `--jinja`) may call tools, at most
`AGENT_MAX_ROUNDS` rounds per answer. The stream shows what happens:
`event: tool` ("Searching your files…"), `event: sources` (files and web
pages used), `event: confirm` (a proposed change).

| Tool | What it does | Confirm? |
| --- | --- | --- |
| `search_files`, `get_file_stats` | hybrid search / totals over your files | no |
| `list_folders`, `list_folder_files` | your folders and what's in them | no |
| `move_files`, `delete_files` | move files to another folder (created if new) / delete them permanently | delete only |
| `delete_folder` | delete a folder and its subfolders; its files are moved elsewhere or deleted, as you choose | yes |
| `remember`, `forget`, `list_memories` | personal facts Silva keeps in mind | forget only |
| `web_search`, `fetch_page` | SearXNG search, readable page text | no |
| `list_todos`, `add_todo`, `update_todo`, `complete_todo`, `delete_todo` | CalDAV todos, in any of your lists (default `CALDAV_TODO_LIST`) | delete only |
| `list_todo_lists`, `create_todo_list` | your todo lists (own and shared); Silva asks before making a list you named that doesn't exist | no |
| `list_events`, `add_event`, `update_event`, `delete_event` | CalDAV calendar | delete only |
| `get_briefing`, `get_spending` | today's briefing, spending per month/category | no |
| `find_food`, `save_food`, `log_food`, `update_food_entry`, `delete_food_entry`, `food_day` | food lookup (own foods → Open Food Facts, store-specific → store site via `web_search`), food log with full label | delete only |
| `save_meal`, `list_saved_meals`, `log_saved_meal`, `delete_saved_meal` | saved meals ("my usual oats") | delete only |
| `log_water`, `log_weight`, `weight_history`, `set_nutrition_targets` | water, weigh-ins (7-day trend), daily targets | no |
| `log_sets`, `update_set`, `delete_set` | gym sets in gym notation (`rdl 40x6 rir 2`, `squat 60x5 wu, 100x5x3 @2`) | delete only |
| `start_workout`, `update_workout`, `delete_workout`, `workout_today`, `workout_history` | workouts with energy (1–5), plan and suggested weights | delete only |
| `exercise_stats`, `personal_records` | e1RM (Epley on reps + RIR) and rep PRs for every exercise | no |
| `list_exercises`, `create_exercise`, `update_exercise` | the global exercise list with aliases (`rdl` → Romanian deadlift) | no |
| `save_template`, `list_templates`, `template_history`, `update_template`, `reorder_templates`, `delete_template`, `save_workout_as_template` | versioned workout templates ("Squat day": sets, rep/RIR ranges, increments) in a rotation | delete only |
| `search_mail`, `recent_mail`, `read_mail`, `mail_overview`, `mail_senders`, `set_mail_sender` | downloaded mail (Gmail, Proton): search, read, categories per sender, which senders notify | no |
| `body_days` | watch data from Health Connect (Garmin): sleep, steps, heart rate, calories | no |

There is no catch-all `other` folder: when the classifier (or Silva in chat) isn't sure where a file belongs, it asks you, with concrete folders as options. Migration 0010 removes an existing `other` folder; its files wait under "Needs your input" until you pick a folder.

Only **deleting** waits for you: the answer ends with a card (Confirm /
Edit / Cancel) and nothing is deleted until you confirm. Adding and
changing things (todos, events, lists, memories, moving files, food
and training logs) happens right away (`CONFIRM_ONLY_DELETES=false` brings back a card for every
change). Questions about uploads are unaffected: when a file is unclear
you still get asked.

### Mail

Configured with `MAIL_ACCOUNTS` (INSTALL.md §13). Every mailbox is
downloaded once over IMAP — newest mail first, then the backlog in
batches, resumable — as `.eml` under `MAIL_DIR` plus parsed rows in
`mail_messages`. Senders get a category from the model (personal, work,
bills, banking, government, insurance, orders, deliveries, travel,
accounts, newsletters, promotions, social, notifications); new mail from
important senders is pushed (channel "Mail"), PDF/scan attachments from
document-ish senders go through the upload pipeline, and every message
is embedded for search. Read-only: mailboxes are opened read-only and
fetched with `BODY.PEEK`, so nothing changes on the server.

### Health: food and training

Food: values per 100 g/ml in Silva's own `foods` (store specific). A
barcode is looked up in Open Food Facts on the first scan and saved; an
unknown one asks for a photo of the label (read by the vision model,
`POST /api/nutrition/label`). Log entries keep a snapshot, so changing a
food never changes old days. Targets are the same every day.

Training: unknown exercise names are never guessed (Silva asks to add
them). A set is a warmup when marked `wu`, a working set when it has a
RIR; otherwise a set before the first working set that is < 90 % of
today's working weight (planned, or last time's) is a warmup. A working
set without RIR is logged and Silva asks for it. Suggestions are double
progression: all planned sets at the top of the rep range at (or easier
than) the planned RIR → + increment, else same weight, more reps.

Workout templates ("these 5 exercises are my squat day") are reused in a
rotation: the next workout is the template after the one done last, no
weekdays. Templates are versioned: changing the plan (an exercise added,
removed, swapped or moved, or other sets/reps/RIR/increment) makes v2,
v3 … and old versions never change, so each workout keeps pointing at
exactly what was planned and `GET /api/training/templates/{id}` lists
what changed per version. Renames, notes and archiving are edited in
place. A logged workout can be saved as a template (or a new version)
with `POST /api/training/sessions/{id}/template`. Migration 0013 turns
every program day into a v1 template (days of inactive programs
archived).

```bash
curl "$API/api/nutrition/day" -H "$AUTH"
curl "$API/api/nutrition/barcode/8718452318012" -H "$AUTH"
curl "$API/api/training/today" -H "$AUTH"
curl -X POST "$API/api/training/sessions/1/quick" -H "$AUTH" -H 'Content-Type: application/json' -d '{"text": "rdl 40x6 rir 2"}'
```

```bash
curl $API/api/memories -H "$AUTH"
curl -X POST $API/api/memories -H "$AUTH" -H 'Content-Type: application/json' -d '{"content": "My car is a blue Toyota Yaris"}'
curl "$API/api/actions?status=pending" -H "$AUTH"
```

### Todos, calendar and deadlines (CalDAV)

Set `CALDAV_URL`, `CALDAV_USERNAME` and a Nextcloud **app password** in
`.env`. Todos live in the `CALDAV_TODO_LIST` task list ("Silva", created when
missing). When a processed document has a deadline (an invoice's due date, an
appointment letter), a suggestion appears on Home ("Add todo: pay … by …").

```bash
curl $API/api/planner/status -H "$AUTH"
curl $API/api/todos -H "$AUTH"
curl "$API/api/events?from=2026-12-01&to=2026-12-31" -H "$AUTH"
```

### Notifications, reminders, briefing

- The app registers with **UnifiedPush** through the ntfy app on the phone
  (`POST /api/push/register`); the API sends encrypted Web Push (VAPID keys
  generated on first start, stored in `key_values`). Channels: Reminders,
  Briefing, Files — on/off per device in the app's Settings.
- Optional plain ntfy topic as well (`NTFY_URL`, `NTFY_TOPIC`).
- Scheduler (in the API, one task, `SCHEDULER_ENABLED`): todos at their due
  time (date-only ones at `REMINDER_DATE_ONLY_TIME`), events
  `EVENT_REMINDER_MINUTES` before; every reminder is sent once
  (`sent_notifications`). Morning briefing at `BRIEFING_TIME`.
- Todo reminders carry the todo id: the app shows **Done** and **Snooze 1h**
  buttons (`POST /api/todos/<uid>/complete`, `POST /api/todos/<uid>/snooze?minutes=60`).

```bash
curl -X POST "$API/api/push/test?channel=Reminders" -H "$AUTH"     # -> {"delivered": 1}
curl $API/api/briefing -H "$AUTH"
curl "$API/api/spending?months=6" -H "$AUTH"
```

### Voice

`POST /api/voice/transcribe` (multipart `file`: m4a/webm/wav/ogg…) →
`{"text", "language", "duration"}` with **faster-whisper** on the CPU (best
guess among `VOICE_LANGUAGES`, Dutch and English). `POST /api/voice/speak
{"text", "language"?}` → `{"url"}`: a signed, 15-minute link to the WAV
spoken by **Piper** (Dutch or English voice by language). Markdown is
turned into plain sentences first.

Models download on first use into `VOICE_MODEL_DIR` (default `./data/models`):

| Model | Size | Notes |
| --- | --- | --- |
| whisper `small` (default) | ≈ 480 MB | ~1–3 s per short question on 4 cores; `base` (≈ 145 MB) is faster, `medium` (≈ 1.5 GB) better |
| Piper `nl_NL-pim-medium` (fallback `nl_BE-rdh-medium`) | ≈ 60 MB | Dutch voice |
| Piper `en_US-lessac-medium` (fallback `en_GB-alba-medium`) | ≈ 60 MB | English voice |

RAM while loaded: ~1 GB for whisper small + ~150 MB per voice, on top of
the e5 embedder (~2.5 GB).

```bash
curl $API/api/voice/status -H "$AUTH"
curl -X POST $API/api/voice/transcribe -H "$AUTH" -F file=@question.m4a
curl -X POST $API/api/voice/speak -H "$AUTH" -H 'Content-Type: application/json' -d '{"text": "Goedemorgen!"}'
```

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
