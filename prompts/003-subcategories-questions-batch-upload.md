---
id: 003
title: Subcategories, clarifying questions and batch upload
date: 2026-12-09
tool: Cline
projects: [silva-assist-api, silva-assist-ui]
depends_on: 002-file-ingest-rag
status: draft   # draft → used → done
---

## Goal
Files are filed into nested categories (e.g. `bills/restaurant/`, `dnd/characters/`). When the model isn't sure where something belongs, it asks me in the app with concrete choices instead of falling back to `other`. Several files can be uploaded at once.

## Prompt

Before continuing with Phase 3 part 3 (chat integration), change the categorisation and upload flow as follows. Plan first, then implement API and app, with tests. Do not run any git commands (no commits, branches or pushes) — I handle git myself.

### 1. Nested categories (API)
- Categories become paths with up to 2 levels: a top-level category and an optional subcategory, e.g. `bills/restaurant`, `bills/energy`, `dnd/characters`. Each level has a name and a one-line description in the categories table (parent_id or a path column, whichever fits the existing schema best; add an Alembic migration that converts the existing flat categories to top-level ones).
- Per top-level category a flag `use_location` (bool). Folder layout:
  - `use_location = true`: `<category>/<subcategory>/<city>/<file>` (e.g. `bills/restaurant/bangalore/…`)
  - `use_location = false`: `<category>/<subcategory>/<file>` (e.g. `dnd/characters/…`)
  - Without a subcategory the subcategory level is left out.
- Seed: `bills` (use_location true) with subcategories `restaurant` (restaurant/café/bar/takeaway bills), `groceries`, `energy`, `telecom`, `insurance`; the other existing categories stay top-level.
- Move existing files to the new layout in the migration (the Bangalore bill → `bills/restaurant/bangalore/`).

### 2. Classification with clarifying questions (API)
- The classification call gets the full category tree with descriptions. It returns:
  - `category_path` (e.g. `bills/restaurant`), `confidence`
  - when it is unsure, or the best fit would be a new category or subcategory: `question` (one short sentence to me, in the language of the document or English) and `options`: 2–4 concrete choices, each a category path plus whether it is new, e.g.
    "This looks like a restaurant bill. Put it in bills/restaurant, or make a separate top-level folder restaurant?" → options `bills/restaurant` (existing), `restaurant` (new).
- Rules for the model: always prefer an existing path; new subcategories under an existing top-level are preferred over new top-level categories; **never use `other` when a sensible new category can be proposed** (e.g. a D&D character sheet → propose `dnd/characters`, new). `other` is only for files that truly fit nothing.
- If confidence < CLASSIFY_MIN_CONFIDENCE, or the chosen option is new, or there is a question: status `needs_review`, file stays in `_inbox` (still indexed), and the question + options are stored on the file record.
- New endpoint `POST /api/files/{id}/answer` with either one of the options or a custom path I type. New categories/subcategories from the answer are created (with the description the model proposed, editable later), the file is moved and set to `done`.
- Category endpoints support the tree: list as tree, rename/move/delete per node (moving files on disk accordingly), set `use_location`.

### 3. Batch upload (API + app)
- `POST /api/files` already accepts multiple files; make sure the app can select several photos from the gallery and several documents at once (multi-select in the pickers), and that the camera flow can take several photos in a row before uploading.
- The app shows one row per file with its own progress and status, uploads them in parallel (max 3 at a time over the network), and the API processes them one by one as before (concurrency 1 for the LLM).

### 4. Questions in the app
- A file that needs my input shows the question with the options as buttons, plus a "Something else…" input for a custom path. Answering calls `/answer` and updates the row.
- On the Home/upload screen: after a batch, show all questions together at the bottom so I can answer them in one go.
- On the Files tab: a "Needs your input" section at the top with the same question cards (replaces the current needs_review approve/reject UI).
- Badge with the number of open questions on the Files tab icon.
- The Files tab browses the tree: category → subcategory → (city) → files, and the folders shown match the folders on disk.

### Testing
- API tests: tree migration, folder layout with and without use_location, classification parsing with question/options (mocked LLM), `/answer` with an existing option, a new option and a custom path, rename/move of a node moving files.
- Live check: re-upload the Bangalore bill (should land in `bills/restaurant/bangalore/` or ask), upload a D&D character sheet (should ask with `dnd/characters` as option), and a batch of 3 files. Then start the API and Expo for phone testing as before and give me a checklist.

## Result / notes
<!-- Fill in after running: what Cline changed, decisions it made, what you had to fix, commit hashes. -->
-
