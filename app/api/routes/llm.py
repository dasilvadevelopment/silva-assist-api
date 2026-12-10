"""Router that proxies chat requests to the local LLM server."""

import json
import logging
from collections.abc import AsyncIterator
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.core.llm import client_headers, upstream_url
from app.schemas.files import FileFilter
from app.services import embeddings, rag, search

router = APIRouter(prefix="/api/llm", tags=["llm"])

logger = logging.getLogger(__name__)

Role = Literal["system", "user", "assistant", "tool"]


class LLMMessage(BaseModel):
    """A single chat message in OpenAI message format."""

    role: Role
    content: str


class LLMChatRequest(BaseModel):
    """Request body for `POST /api/llm/chat`."""

    model: str
    messages: list[LLMMessage] = Field(min_length=1)
    system_prompt: str | None = None
    # When true, retrieve relevant chunks from the uploaded files and
    # answer from them (RAG). The sources are sent to the client as a
    # final `event: sources` SSE frame before `[DONE]`.
    use_files: bool = False
    # Optional metadata filters applied to the retrieval and the stats.
    filters: FileFilter | None = None


class LLMModelsResponse(BaseModel):
    """Response for `GET /api/llm/models`."""

    models: list[str]
    default: str


@router.get("/models", response_model=LLMModelsResponse)
async def list_models() -> LLMModelsResponse:
    """List the models available on the LLM server.

    ``default`` is the configured default model when the server offers it,
    otherwise the first model in the server's list.
    """
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=settings.llm_timeout) as client:
            response = await client.get(upstream_url("/models"), headers=client_headers())
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"LLM server returned {exc.response.status_code}",
        ) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"LLM server unreachable: {exc}") from exc

    models = [
        entry["id"]
        for entry in response.json().get("data", [])
        if isinstance(entry, dict) and "id" in entry
    ]
    if not models:
        raise HTTPException(status_code=502, detail="LLM server returned no models")

    default = settings.llm_default_model if settings.llm_default_model in models else models[0]
    return LLMModelsResponse(models=models, default=default)


@router.post("/chat")
async def chat(
    request: LLMChatRequest,
    session: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    """Stream a chat completion from the LLM server as SSE.

    Chunks are passed through from the upstream server raw, without
    buffering or re-encoding.

    With ``use_files: true`` a RAG step runs first: the query is rewritten
    from the chat history, relevant file chunks are retrieved (hybrid
    vector + full-text search), injected as a system message before the
    latest user message, and the sources are emitted as a final
    ``event: sources`` frame before ``data: [DONE]``.
    """
    messages = [{"role": message.role, "content": message.content} for message in request.messages]
    if request.system_prompt:
        messages.insert(0, {"role": "system", "content": request.system_prompt})

    sources: list[dict] | None = None
    if request.use_files:
        sources = await prepare_rag(request.model, request.filters, messages, session)

    client, upstream = await open_upstream(request.model, messages)
    # Non-RAG requests keep the byte-identical passthrough.
    body = (
        passthrough(upstream, client)
        if sources is None
        else stream_with_sources(upstream, client, sources)
    )
    return sse_response(body)


SSE_HEADERS = {
    "Cache-Control": "no-cache",
    # Tell any reverse proxy in front of the API not to buffer the stream.
    "X-Accel-Buffering": "no",
}


def sse_response(body: AsyncIterator[bytes]) -> StreamingResponse:
    return StreamingResponse(body, media_type="text/event-stream", headers=SSE_HEADERS)


async def open_upstream(
    model: str, messages: list[dict], tools: list[dict] | None = None
) -> tuple[httpx.AsyncClient, httpx.Response]:
    """Start a streaming completion; HTTP 502 when the LLM server fails.

    ``tools`` (OpenAI function schemas) lets the model call tools; the
    llama.cpp server needs ``--jinja`` for that.
    """
    settings = get_settings()
    client = httpx.AsyncClient(timeout=settings.llm_timeout, headers=client_headers())
    payload: dict = {"model": model, "messages": messages, "stream": True}
    if tools:
        payload["tools"] = tools
    try:
        upstream_request = client.build_request(
            "POST", upstream_url("/chat/completions"), json=payload
        )
        upstream = await client.send(upstream_request, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"LLM server unreachable: {exc}") from exc

    if upstream.status_code >= 400:
        detail = (await upstream.aread()).decode(errors="replace")
        await upstream.aclose()
        await client.aclose()
        raise HTTPException(
            status_code=502,
            detail=detail or f"LLM server returned {upstream.status_code}",
        )
    return client, upstream


async def passthrough(upstream: httpx.Response, client: httpx.AsyncClient) -> AsyncIterator[bytes]:
    """Forward the upstream SSE bytes unchanged."""
    try:
        async for chunk in upstream.aiter_raw():
            yield chunk
    finally:
        await upstream.aclose()
        await client.aclose()


def _sources_event(sources: list[dict]) -> bytes:
    """The final `event: sources` SSE frame for a RAG chat response."""
    payload = json.dumps({"sources": sources}, default=str)
    return f"event: sources\ndata: {payload}\n\n".encode()


async def prepare_rag(
    model: str, filters: FileFilter | None, messages: list[dict], session: AsyncSession
) -> list[dict]:
    """RAG step for `use_files`: rewrite → search → stats → inject context.

    Mutates ``messages`` (the retrieved excerpts become a system message
    right before the latest user message) and returns the sources payload
    for the final SSE event.
    """
    settings = get_settings()
    query = await rag.rewrite_query(messages, model=model)

    try:
        results = await search.hybrid_search(
            session, query, filters, settings.rag_max_sources
        )
    except embeddings.EmbeddingError as exc:
        raise HTTPException(
            status_code=503, detail=f"File search unavailable: {exc}"
        ) from exc

    stats = None
    if rag.wants_stats(query):
        stats = await search.compute_stats(session, filters)

    context, sources = rag.build_rag_context(results.results, stats)
    logger.info("RAG: query %r → %d sources", query, len(sources))

    # Keep the context closest to the question it belongs to.
    insert_at = len(messages)
    for index in range(len(messages) - 1, -1, -1):
        if messages[index]["role"] == "user":
            insert_at = index
            break
    messages.insert(insert_at, {"role": "system", "content": context})
    return sources


async def stream_with_sources(
    upstream: httpx.Response, client: httpx.AsyncClient, sources: list[dict]
) -> AsyncIterator[bytes]:
    """Pass the upstream SSE through, emitting `sources` before `[DONE]`.

    Line-buffered: everything except the final frame is forwarded verbatim.
    If the upstream stream ends without `[DONE]` (or the last frame has no
    trailing newline), the sources event is still delivered.
    """
    buffer = b""
    done_seen = False
    try:
        async for chunk in upstream.aiter_raw():
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                if line.strip() == b"data: [DONE]":
                    yield _sources_event(sources)
                    done_seen = True
                yield line + b"\n"
        if not done_seen:
            yield _sources_event(sources)
        if buffer:
            yield buffer
    finally:
        await upstream.aclose()
        await client.aclose()