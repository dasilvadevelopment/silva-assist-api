"""Router that proxies chat requests to the local LLM server."""

from collections.abc import AsyncIterator
from typing import Literal

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.core.config import get_settings

router = APIRouter(prefix="/api/llm", tags=["llm"])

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


class LLMModelsResponse(BaseModel):
    """Response for `GET /api/llm/models`."""

    models: list[str]
    default: str


def _upstream_url(path: str) -> str:
    """Build a full URL for a path on the LLM server (e.g. ``/models``)."""
    return f"{get_settings().llm_base_url}{path}"


def _client_headers() -> dict[str, str]:
    """Headers for requests to the upstream LLM server."""
    headers: dict[str, str] = {}
    if get_settings().llm_api_key:
        headers["Authorization"] = f"Bearer {get_settings().llm_api_key}"
    return headers


@router.get("/models", response_model=LLMModelsResponse)
async def list_models() -> LLMModelsResponse:
    """List the models available on the LLM server.

    ``default`` is the configured default model when the server offers it,
    otherwise the first model in the server's list.
    """
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=settings.llm_timeout) as client:
            response = await client.get(_upstream_url("/models"), headers=_client_headers())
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
async def chat(request: LLMChatRequest) -> StreamingResponse:
    """Stream a chat completion from the LLM server as SSE.

    Chunks are passed through from the upstream server raw, without
    buffering or re-encoding.
    """
    settings = get_settings()
    messages = [{"role": message.role, "content": message.content} for message in request.messages]
    if request.system_prompt:
        messages.insert(0, {"role": "system", "content": request.system_prompt})

    client = httpx.AsyncClient(timeout=settings.llm_timeout, headers=_client_headers())
    try:
        upstream_request = client.build_request(
            "POST",
            _upstream_url("/chat/completions"),
            json={"model": request.model, "messages": messages, "stream": True},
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

    async def stream() -> AsyncIterator[bytes]:
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            # Tell any reverse proxy in front of the API not to buffer the stream.
            "X-Accel-Buffering": "no",
        },
    )