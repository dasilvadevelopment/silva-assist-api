---
id: 004
title: Assistant tools — login, tool calling, todos, calendar, notifications, briefing, memory, search, voice (incl. side button), share sheet, LXC install
date: 2026-12-09
tool: Cline
projects: [silva-assist-api, silva-assist-ui]
depends_on: 003-subcategories-questions-batch-upload (and Phase 3 part 3, chat integration)
status: draft   # draft → used → done
---

## Goal
Turn the chat into an assistant that can act: add todos and calendar events from plain chat, remind me via ntfy, brief me every morning, remember things about me, search the web, take voice input, and receive files from any Android app. Everything stays self-hosted and reachable over Tailscale only.

## Context
- LLM: `qwen4` via llama-swap at `LLM_BASE_URL` (OpenAI-compatible, supports `tools` / tool calls with `--jinja`). One request at a time (`-np 1`).
- Nextcloud (CalDAV): `https://nextcloud.taile3e54e.ts.net/remote.php/dav`, login with a Nextcloud app password. My phone syncs calendars and tasks from it via DAVx5, so everything written there shows up on my phone automatically.
- ntfy for push notifications (the ntfy app is on my phone).
- SearXNG: `https://searxng.taile3e54e.ts.net` (JSON output must be enabled in its settings; tell me exactly what to change if it isn't).
- Timezone: Europe/Amsterdam. I write in Dutch and English; answer in the language I use.
- The app is tested in Expo Go on my Samsung Galaxy Z Fold 5 (folded and unfolded layouts), API on my laptop over Tailscale for now, later on my server.

## Process
Work in the six parts below, in order. For each part: plan first and wait for my OK, then implement with tests, start the API and Expo for phone testing as before, and give me a test checklist. Keep every new setting in `.env.example` with comments. All secrets only in `.env`. **Never run git commit or git push** (or any other git command that changes history or a remote); leave all changes uncommitted. At the end of each part, give me a suggested commit message and I commit myself.

---

### Part A — Login and API token
- Single user. Credentials in `.env` (`AUTH_USERNAME`, `AUTH_PASSWORD_HASH` (argon2/bcrypt), plus a script `scripts/hash_password.py` to generate the hash).
- `POST /api/auth/login` returns a long-lived token (JWT or random token stored hashed in the DB, revocable). `POST /api/auth/logout` revokes it.
- Every endpoint except `/health` and `/api/auth/login` requires `Authorization: Bearer <token>`. Rate-limit login attempts.
- App: login screen on first start, token stored with `expo-secure-store`, attached to every request (including XHR uploads and SSE), 401 → back to login. Logout button in a simple Settings screen.
- Tests: protected endpoints return 401 without token, login/logout flow, rate limit.

### Part B — Tool calling, personal memory and web search
**Tool-calling chat loop**
- Extend `POST /api/llm/chat`: send a `tools` list to the model, run the tool calls it makes, feed results back, loop until it answers (max ~6 rounds). Keep streaming the final answer over SSE; also stream short status events (`event: tool`, e.g. "Searching your files…") so the app can show what's happening.
- Every tool has a JSON schema, a description written for the model, and a flag `requires_confirmation`.
- **Read-only tools run directly. Tools that create, change or delete something never run directly**: the API sends an `event: confirm` with a human-readable summary ("Add todo: cancel insurance, due Fri 12 Dec") and a pending-action id, and stops. The app shows a confirmation card with Confirm / Edit / Cancel; `POST /api/actions/{id}/confirm` (optionally with edited fields) executes it and continues the conversation with the result.
- The existing `use_files` RAG mode becomes a tool `search_files` (plus `get_file_stats`) that the model calls when needed; keep the sources event and source chips.
- System prompt includes current date/time (Europe/Amsterdam) and the personal memory (below).

**Personal memory**
- Table of facts (text, created_at, source chat id). Tools: `remember` (requires confirmation), `forget` (requires confirmation), `list_memories`.
- Relevant memories are put in the system prompt (all of them while there are few; later the top ones by embedding similarity to the current message, using the existing e5 embedder).
- App: Settings → "What Silva remembers" list with delete.

**Web search**
- Tool `web_search` using SearXNG's JSON API (top ~5 results: title, url, snippet), and `fetch_page` (fetch a URL, extract readable text, truncate). The model cites the URLs; the app renders them as link chips.

### Part C — Todos, calendar and deadlines from documents (CalDAV)
- Use a CalDAV client library (e.g. `caldav`) against Nextcloud. Settings: `CALDAV_URL`, `CALDAV_USERNAME`, `CALDAV_APP_PASSWORD`, `CALDAV_TODO_LIST` (default "Silva"), `CALDAV_DEFAULT_CALENDAR`. Create the todo list in Nextcloud if it doesn't exist.
- **Todos** are VTODOs in that list (so they sync to my phone's tasks app via DAVx5). Tools: `list_todos` (open / due today / overdue / by text), `add_todo` (title, due date/time, priority, notes), `update_todo`, `complete_todo`, `delete_todo`. "I need to do X before Friday" must become `add_todo` with a correct due date relative to today.
- **Calendar** events are VEVENTs. Tools: `list_events` (date range, across all my calendars), `add_event` (title, start, end or duration, location, notes, calendar), `update_event`, `delete_event`. Handle all-day events and Europe/Amsterdam correctly.
- All write tools require confirmation (Part B).
- **Deadlines from documents**: during ingestion, when the extraction finds a due date / payment deadline / appointment date (invoices, letters, invitations), store it on the file record and create a **suggestion**: "Add todo 'Pay Eneco invoice €84.20' due 20 Dec?" Suggestions appear as cards (Confirm / Edit / Dismiss) on the Home screen and in the file's detail view, and confirmed ones link back to the file.
- App: a **Todos** tab (open todos grouped Overdue / Today / Upcoming / No date, tap to complete, swipe or long-press to edit/delete, add button) and a **Calendar/Agenda** view (list of upcoming days, tap for details). Both read via API endpoints that use the same service as the tools. Wide (unfolded) screen: list and detail side by side.
- Tests with a mocked CalDAV server/client: todo and event CRUD, due-date parsing relative to "today", all-day events, timezone, suggestion creation from an extracted invoice.

### Part D — Development build, notifications, reminders, daily briefing and spending overview
**Development build first** (this and Part E need native code that Expo Go doesn't have)
- Switch my testing from Expo Go to a development build: set up `npx expo run:android` (or a local EAS build) and give me exact steps to install it on my Fold over USB or as an APK. Keep everything else working in the dev build. From now on, start Expo for the dev build when making things testable.

**Notifications from the Silva app itself** (no Google/FCM; everything via my own ntfy)
- Use **UnifiedPush** with the ntfy app on my phone as the distributor: the Silva app registers with UnifiedPush, sends its endpoint to the API (`POST /api/push/register`, per device/login), and the API posts notifications to that endpoint. Notifications then appear as **Silva** notifications (Silva icon, Silva notification channels: Reminders, Briefing, Files), and tapping one opens the right screen via a deep link (todo, event, file, chat).
- Check first that a maintained React Native / Expo library or config plugin for UnifiedPush exists for the current Expo SDK. If not, write a small Expo config plugin + native module for it, or tell me before falling back to plain ntfy topic notifications (settings `NTFY_URL`, `NTFY_TOPIC`, optional `NTFY_TOKEN`, click action opening the deep link).
- Actionable notifications where possible: "Done" on a todo reminder completes it, "Snooze 1h" reschedules it.
- Settings screen: per-channel on/off and a "Send test notification" button.

**Scheduling**
- Scheduler inside the API (e.g. APScheduler, timezone Europe/Amsterdam), started in the lifespan, single instance.
- **Reminders**: todos with a due time → push at the due time (and for all-day/date-only todos at 09:00 that day); events → push 30 min before (configurable). Don't send duplicates (track what has been sent).
- **Daily briefing** at 07:30 (configurable): today's events, todos due today + overdue, open questions/suggestions waiting for me, and yesterday's spending if any. Written by the LLM in a short friendly paragraph, sent as a notification and also shown as a card at the top of the Home screen. Tool `get_briefing` so I can ask for it in chat.
- **Spending overview**: endpoint + screen with totals per month and per category/subcategory (from `/api/files/stats`), current month vs previous, and a simple bar chart. Tool `get_spending` so "how much did I spend on restaurants this month?" works in chat.
- Tests: reminder timing incl. date-only todos and DST, no duplicate sends, briefing content assembly (LLM mocked).

### Part E — Voice and Android share sheet
**Voice**
- API: `POST /api/voice/transcribe` (audio upload → text) using faster-whisper on CPU (model configurable, default `small`, Dutch + English auto-detect), and `POST /api/voice/speak` (text → audio) using Piper with a Dutch and an English voice, picked by detected language. Models are downloaded on first use; document sizes in the README.
- App: hold-to-talk microphone button in the chat input (`expo-audio`), transcribed text is sent as my message. A speaker toggle in the chat to have answers read aloud.

**Voice from the side (lock) button**
- Goal: hold the side button on my Galaxy Z Fold 5 (One UI) and talk to Silva directly, like a digital assistant.
- Make Silva selectable as Android's **default digital assistant app** (assist intent / `ROLE_ASSISTANT`, via an Expo config plugin and a small native module where needed). When invoked, open a compact voice overlay that starts recording immediately (no extra tap), shows the live state, sends the transcription to a new or the last chat, and shows/speaks the answer. It must also work from the lock screen for simple questions (show over the lock screen; anything that opens my files or changes data asks me to unlock first).
- Also add, as fallbacks that always work: an app shortcut "Talk to Silva" (long-press the app icon), a Quick Settings tile "Silva voice", and a deep link `silva://voice` that opens the same voice overlay.
- Tell me exactly which phone settings to change: Settings → Apps → Default apps → Digital assistant app → Silva, and Settings → Advanced features → Side button (press and hold → digital assistant, if my One UI version offers it; otherwise double press → open app with Silva starting straight in voice mode).

**Share sheet**
- Add receiving shared content on Android (e.g. `expo-share-intent` or the current recommended Expo approach): images, PDFs and other files go into the normal batch upload flow; shared text/links open the chat with the content prefilled.

---

### Part F — Running on its own LXC (INSTALL.md)
Write `INSTALL.md` in silva-assist-api with exact, copy-pasteable steps to run the API permanently on my Proxmox server instead of my laptop. Follow my homelab conventions:
- **Proxmox host commands run as root without `sudo`** (sudo isn't installed on the host). Use `pct` commands from the host where possible.
- Unprivileged **Debian 13 LXC** on node `chupapi` (create with `pct create`, suggest CT ID 119, 2 cores, 4 GB RAM — the e5 embedder and faster-whisper run on CPU — and a 32 GB rootfs on `local-zfs`), `features: nesting=1,keyctl=1`.
- **Docker Compose inside the LXC** (API + Postgres/pgvector). Postgres data on the LXC rootfs (NVMe); uploaded files on a new ZFS dataset `datapool/silva`, bind-mounted into the LXC as `/data/files` (`STORAGE_ROOT`), with the correct UID/GID mapping for an unprivileged container.
- **Tailscale inside the LXC** (with the TUN device entries in `/etc/pve/lxc/<CTID>.conf`), tagged e.g. `tag:silva`, and **Tailscale Serve** so the API is at `https://silva.taile3e54e.ts.net` (HTTPS, tailnet only, no port forwarding).
- `.env` for production (LLM at `http://100.108.35.113:8080/v1`, model `qwen4`, CalDAV, ntfy/UnifiedPush, auth), how to generate the password hash, `alembic upgrade head`, and where the embedding/Whisper/Piper models are cached (a Docker volume so they survive updates).
- Moving my existing dev data (Postgres dump + `data/files`) from my laptop to the LXC.
- **Updates**: ZFS snapshot of the CT rootfs and `datapool/silva` first, then pull/rebuild, migrate, health check; and how to roll back.
- **Backups**: include the CT in the Proxmox backup job to storage `backups`, plus a nightly `pg_dump` into `datapool/silva/backups`.
- **The app**: how to build a release APK that points at `https://silva.taile3e54e.ts.net` (`EXPO_PUBLIC_API_URL`) and install/update it on my Fold, and how to keep the dev build for development.
- A final checklist with verification commands (as code blocks) for every step: CT running, Tailscale up, `https://silva.taile3e54e.ts.net/health` from my phone, login, upload, chat, notification test.

---

## Result / notes
<!-- Fill in after each part: what Cline changed, decisions it made, what you had to fix, commit messages. -->
- Part A: done earlier by Cline (login + API token).
- Parts B–F: built directly by Claude (not Cline), overnight, nothing committed. Decisions taken without asking (the "recommended" option each time):
- Part B: own small agent loop over llama-swap's OpenAI tool calling (no framework); one proposed change per answer, shown as a card (Confirm / Edit / Cancel), then `POST /api/chats/{id}/continue` lets Silva finish the answer. Memories in Postgres (`memories`, e5 embeddings): all in the prompt up to 30, then the 15 most relevant. Web search through the existing SearXNG (needs `json` in `search.formats`). Migration 0008.
  - Commit: `feat(assistant): tool-calling agent with confirmation cards, personal memory and web search`
- Part C: CalDAV via `caldav` + `icalendar` (Nextcloud app password); todos in task list "Silva" (created when missing). Plan tab (todos + agenda). Deadlines found during ingestion become suggestions on Home (one per file). Tests run against a real Radicale server.
  - Commit: `feat(planner): CalDAV todos and calendar, deadline suggestions from documents`
- Part D: no maintained UnifiedPush library fit SDK 58 well (`expo-unified-push` targets SDK 52, generic icon, no action buttons, pulls in an FCM distributor), so the app has its own local Expo module `modules/silva-native` (UnifiedPush connector 3.0.9, no Google). Channels Reminders / Briefing / Files, Silva leaf icon, "Done" / "Snooze 1h" buttons that call the API natively. Scheduler is a single asyncio task in the lifespan (no APScheduler needed), dedupe in `sent_notifications`, DST-safe via zoneinfo. VAPID keys generated once and kept in the DB. Briefing written by the LLM with a plain-text fallback, cached per day. Spending card on Home. Two Android variants (`app.config.js`): "Silva Dev" (dev client, `.dev` package) and release "Silva", installable side by side. Migration 0009.
  - Commit (api): `feat(notify): Web Push via UnifiedPush, reminders, daily briefing and spending overview`
  - Commit (ui): `feat: development build, Silva native module (UnifiedPush notifications with Done/Snooze), briefing and spending cards`
- Part E: faster-whisper (`small`, int8, CPU; best of nl/en) and Piper (`nl_NL-pim-medium`, fallback `nl_BE-rdh-medium`; `en_US-lessac-medium`) in the API, models downloaded on first use; `/api/voice/speak` returns a signed 15-minute WAV link so the player needs no token. Hold-to-talk mic in the chat (slide left to cancel), speaker toggle in the chat header. Silva registers as digital assistant through an `ACTION_ASSIST` activity (the assistant role can't be requested in-app, so Settings has a button that opens the right screen); it opens `silva://voice`, the chat's full-screen voice mode starts listening at once and stops on a pause. On the lock screen the app shows over it only for that request and hides again when paused; Confirm on a change and opening a file ask to unlock first. Also a Quick Settings tile "Silva voice" and a "Talk to Silva" app shortcut. Share sheet with the official `expo-sharing` (files → chat upload tray, text/links → message field).
  - Commit (api): `feat(voice): speech-to-text (faster-whisper) and text-to-speech (Piper) endpoints`
  - Commit (ui): `feat(voice): hold-to-talk, read aloud, side-button assistant, Quick Settings tile, share sheet`
- Part F: `INSTALL.md`, `Dockerfile`, `docker-compose.prod.yml`, `scripts/backup_db.sh`. CT 119 with 4 cores / 6 GB (4 GB is too little with e5 + whisper + Piper loaded). Files on `datapool/silva/files` (owner host uid 101000 = uid 1000 in the API container), dumps in `datapool/silva/backups`.
  - Commit: `docs: INSTALL.md for the silva LXC, production Dockerfile and compose`
- Not verified here (no Android SDK / registry access in the build environment): the Kotlin module was not compiled and nothing ran on a phone; the Docker image was not built. API tests (261) pass; `tsc` and `eslint` are clean; `expo prebuild` generates both variants correctly.
