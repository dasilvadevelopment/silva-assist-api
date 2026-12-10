# Role
You are a senior full-stack developer experienced with React Native (Expo and bare), TypeScript and FastAPI. You write clean, typed, maintainable code that fits the existing project conventions. Before writing anything, inspect both projects to understand the structure, navigation library, styling approach, state management, API client patterns, and how the FastAPI app is organised (routers, settings, dependencies). Follow what is already there. Do not add new libraries unless they're needed; if you add one, explain why.

# Project layout
silva/
├── silva-assist-api/   → FastAPI backend
└── silva-assist-ui/    → React Native frontend

# Task
Add a **Chat** screen to the app where I can talk to my locally hosted LLM, with a model dropdown next to the chat. All LLM traffic goes through the FastAPI backend.

## LLM server
- Base URL: `http://100.108.35.113:8080/v1` (OpenAI-compatible, reached over Tailscale)
- Default model: `qwen3.8 27b` (use the exact id returned by the models endpoint)
- `GET /models` → `{ data: [{ id, ... }] }`
- `POST /chat/completions` with `{ model, messages, stream: true }` → SSE stream (`data: {...}` chunks, ending with `data: [DONE]`)
- No API key is required, but support an optional one.

## Backend (silva-assist-api)
1. Add settings via the existing config mechanism (pydantic-settings or whatever the project uses): `LLM_BASE_URL`, `LLM_DEFAULT_MODEL`, `LLM_API_KEY` (optional), `LLM_TIMEOUT`. Add them to `.env.example`.
2. Create an `llm` router (e.g. `/api/llm`), following the existing router structure:
   - `GET /api/llm/models` → `{ models: string[], default: string }`. Proxies `/v1/models`. `default` is the configured model if it's available, otherwise the first one.
   - `POST /api/llm/chat` → accepts `{ model, messages: [{ role, content }], system_prompt? }`, calls `/v1/chat/completions` with `stream: true` using `httpx.AsyncClient`, and returns a `StreamingResponse` (`text/event-stream`) that passes the chunks through **without buffering**.