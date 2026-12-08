"""Shared helpers for talking to the OpenAI-compatible LLM server.

Used by both the ``/api/llm`` proxy routes and the ingestion pipeline, so
upstream URL construction, headers and client creation live in one place.
"""

from collections.abc import Sequence
from typing import Any

import httpx

from app.core.config import get_settings


class LLMUpstreamError(RuntimeError):
    """Raised when the LLM server is unreachable or returns a bad response."""


def upstream_url(path: str) -> str:
    """Build a full URL for a path on the LLM server (e.g. ``/models``)."""
    return f"{get_settings().llm_base_url}{path}"


def client_headers() -> dict[str, str]:
    """Headers for requests to the upstream LLM server."""
    headers: dict[str, str] = {}
    if get_settings().llm_api_key:
        headers["Authorization"] = f"Bearer {get_settings().llm_api_key}"
    return headers


def build_client(timeout: float | None = None) -> httpx.AsyncClient:
    """Create an ``httpx.AsyncClient`` configured for the LLM server."""
    return httpx.AsyncClient(
        timeout=timeout if timeout is not None else get_settings().llm_timeout,
        headers=client_headers(),
    )


async def chat_completion(
    messages: Sequence[dict[str, Any]],
    *,
    model: str,
    response_format: dict[str, Any] | None = None,
) -> str:
    """Run a non-streaming chat completion and return the message content.

    ``messages`` entries follow the OpenAI shape; ``content`` may be a plain
    string or a list of content parts (text and base64 ``image_url`` parts
    for vision models).
    """
    payload: dict[str, Any] = {"model": model, "messages": list(messages), "stream": False}
    if response_format is not None:
        payload["response_format"] = response_format

    try:
        async with build_client() as client:
            response = await client.post(upstream_url("/chat/completions"), json=payload)
            response.raise_for_status()
            data = response.json()
        content = data["choices"][0]["message"]["content"]
    except httpx.HTTPError as exc:
        raise LLMUpstreamError(f"LLM server unreachable or errored: {exc}") from exc
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMUpstreamError("LLM server returned an unexpected response shape") from exc

    if not isinstance(content, str):
        raise LLMUpstreamError("LLM server returned a non-string message content")
    return content