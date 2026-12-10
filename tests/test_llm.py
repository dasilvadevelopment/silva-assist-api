"""Tests for the LLM proxy endpoints."""

import json
import uuid
from collections.abc import AsyncIterator
from datetime import date
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import app
from app.schemas.files import FileStats, SearchHit, SearchResults, StatsGroup
from app.services import embeddings, rag, search

client = TestClient(app)


class FakeUpstreamResponse:
    """Mimics the slice of `httpx.Response` used by the llm routes."""

    def __init__(
        self,
        status_code: int = 200,
        json_data: dict | None = None,
        stream_chunks: list[bytes] | None = None,
    ) -> None:
        self.status_code = status_code
        self._json = json_data or {}
        self._chunks = stream_chunks or []

    def json(self) -> dict:
        return self._json

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            request = httpx.Request("GET", "http://fake-llm.local/models")
            response = httpx.Response(self.status_code, request=request, json=self._json)
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}", request=request, response=response
            )

    async def aread(self) -> bytes:
        return json.dumps(self._json).encode()

    def aiter_raw(self) -> AsyncIterator[bytes]:
        async def _iter() -> AsyncIterator[bytes]:
            for chunk in self._chunks:
                yield chunk

        return _iter()

    async def aclose(self) -> None:
        pass


class FakeUpstream:
    """Stands in for the LLM server behind `httpx.AsyncClient`."""

    def __init__(self) -> None:
        self.models_payload: dict = {"data": []}
        self.chat_chunks: list[bytes] = []
        self.chat_status = 200
        self.chat_error_payload: dict = {}
        self.chat_request_payload: dict | None = None
        self.get_error: Exception | None = None

    async def __aenter__(self) -> "FakeUpstream":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def get(self, url: str, **kwargs: object) -> FakeUpstreamResponse:
        assert url.endswith("/models")
        if self.get_error is not None:
            raise self.get_error
        return FakeUpstreamResponse(200, self.models_payload)

    def build_request(
        self, method: str, url: str, json: dict | None = None, **kwargs: object
    ) -> httpx.Request:
        assert url.endswith("/chat/completions")
        self.chat_request_payload = json
        return httpx.Request(method, url, json=json)

    async def send(self, request: httpx.Request, stream: bool = False) -> FakeUpstreamResponse:
        if self.chat_status >= 400:
            return FakeUpstreamResponse(self.chat_status, self.chat_error_payload)
        return FakeUpstreamResponse(200, stream_chunks=self.chat_chunks)

    async def aclose(self) -> None:
        pass


@pytest.fixture
def fake_upstream(monkeypatch: pytest.MonkeyPatch) -> FakeUpstream:
    """Replace `httpx.AsyncClient` so no test touches the network."""
    upstream = FakeUpstream()
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: upstream)
    return upstream


def sse(*contents: str) -> list[bytes]:
    """Build SSE `data:` frames (ending with `[DONE]`) for the given deltas."""
    chunks = [
        ("data: " + json.dumps({"choices": [{"delta": {"content": content}}]}) + "\n\n").encode()
        for content in contents
    ]
    chunks.append(b"data: [DONE]\n\n")
    return chunks


def test_models_lists_upstream_models_and_default(fake_upstream: FakeUpstream) -> None:
    """The configured default model should be reported when the server has it."""
    fake_upstream.models_payload = {"data": [{"id": "qwen3.8 27b"}, {"id": "other-7b"}]}
    response = client.get("/api/llm/models")
    assert response.status_code == 200
    data = response.json()
    assert data["models"] == ["qwen3.8 27b", "other-7b"]
    assert data["default"] == "qwen3.8 27b"


def test_models_default_falls_back_to_first_model(fake_upstream: FakeUpstream) -> None:
    """When the configured model is unavailable, the first one is the default."""
    fake_upstream.models_payload = {"data": [{"id": "only-model"}, {"id": "second"}]}
    response = client.get("/api/llm/models")
    assert response.status_code == 200
    assert response.json()["default"] == "only-model"


def test_chat_streams_sse_chunks(fake_upstream: FakeUpstream) -> None:
    """Chat chunks should be passed through verbatim as an SSE stream."""
    fake_upstream.chat_chunks = sse("Hel", "lo")
    response = client.post(
        "/api/llm/chat",
        json={"model": "qwen3.8 27b", "messages": [{"role": "user", "content": "Hi"}]},
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.content == b"".join(fake_upstream.chat_chunks)
    # The upstream request mirrors the OpenAI streaming API shape.
    assert fake_upstream.chat_request_payload == {
        "model": "qwen3.8 27b",
        "messages": [{"role": "user", "content": "Hi"}],
        "stream": True,
    }


def test_chat_prepends_system_prompt(fake_upstream: FakeUpstream) -> None:
    """An optional system prompt should become the first message upstream."""
    fake_upstream.chat_chunks = sse("ok")
    response = client.post(
        "/api/llm/chat",
        json={
            "model": "m",
            "messages": [{"role": "user", "content": "Hi"}],
            "system_prompt": "Be brief.",
        },
    )
    assert response.status_code == 200
    messages = fake_upstream.chat_request_payload["messages"]
    assert messages[0] == {"role": "system", "content": "Be brief."}
    assert messages[1] == {"role": "user", "content": "Hi"}


def test_chat_maps_upstream_error_to_502(fake_upstream: FakeUpstream) -> None:
    """Upstream error bodies should surface as a 502 with the detail text."""
    fake_upstream.chat_status = 404
    fake_upstream.chat_error_payload = {"error": "model not found"}
    response = client.post(
        "/api/llm/chat",
        json={"model": "missing", "messages": [{"role": "user", "content": "Hi"}]},
    )
    assert response.status_code == 502
    assert "model not found" in response.json()["detail"]


def test_models_unreachable_is_502(fake_upstream: FakeUpstream) -> None:
    """A connection failure to the LLM server should surface as a 502."""
    fake_upstream.get_error = httpx.ConnectError("no route to host")
    response = client.get("/api/llm/models")
    assert response.status_code == 502
    assert "unreachable" in response.json()["detail"]


def test_chat_requires_at_least_one_message() -> None:
    """Empty message lists should be rejected by request validation."""
    response = client.post("/api/llm/chat", json={"model": "m", "messages": []})
    assert response.status_code == 422


# --- RAG chat (`use_files: true`) --------------------------------------------


def _rag_hit() -> SearchHit:
    return SearchHit(
        file_id=uuid.uuid4(),
        filename="DSC_3896.jpg",
        category="bills",
        city="Bangalore",
        document_date=date(2015, 6, 6),
        merchant="THE LOCAL DINERS",
        total_amount=Decimal("3280.00"),
        currency="INR",
        chunk_index=0,
        snippet="restaurant bill the local diners mojito 3280.00",
        score=0.032787,
    )


class TestChatRag:
    def test_sources_event_precedes_done_and_context_injected(
        self, fake_upstream: FakeUpstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The sources frame arrives before [DONE], content passes through,
        and the context is injected right before the latest user message."""
        fake_upstream.chat_chunks = sse("The bill is 3280.")
        hit = _rag_hit()

        async def fake_rewrite(messages, *, model):
            return "restaurant bill bangalore"

        async def fake_hybrid_search(session, query, filters=None, limit=10):
            assert query == "restaurant bill bangalore"
            return SearchResults(query=query, results=[hit])

        async def no_stats(session, filters=None):
            raise AssertionError("stats must not run for a non-total question")

        monkeypatch.setattr(rag, "rewrite_query", fake_rewrite)
        monkeypatch.setattr(search, "hybrid_search", fake_hybrid_search)
        monkeypatch.setattr(search, "compute_stats", no_stats)

        response = client.post(
            "/api/llm/chat",
            json={
                "model": "m",
                "messages": [
                    {"role": "user", "content": "ik had een restaurant aan zee"},
                    {"role": "assistant", "content": "Leuk!"},
                    {"role": "user", "content": "hoeveel kostte dat?"},
                ],
                "use_files": True,
            },
        )
        assert response.status_code == 200
        body = response.content
        # The sources event arrives before the final [DONE] frame.
        assert body.index(b"event: sources") < body.index(b"data: [DONE]")
        # Content deltas still pass through verbatim.
        assert b"3280." in body
        # Exactly one sources frame, carrying the hit's file id.
        source_frames = [
            line
            for line in body.decode().splitlines()
            if line.startswith('data: {"sources"')
        ]
        assert len(source_frames) == 1
        payload = json.loads(source_frames[0][len("data: ") :])
        assert payload["sources"][0]["file_id"] == str(hit.file_id)
        # The context was injected as a system message right before the
        # latest user message.
        messages = fake_upstream.chat_request_payload["messages"]
        assert messages[-1] == {"role": "user", "content": "hoeveel kostte dat?"}
        assert messages[-2]["role"] == "system"
        assert str(hit.file_id) in messages[-2]["content"]
        assert "[1]" in messages[-2]["content"]

    def test_total_question_includes_stats_block(
        self, fake_upstream: FakeUpstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_upstream.chat_chunks = sse("Okay.")
        hit = _rag_hit()
        stats = FileStats(
            overall_count=3,
            overall_total=Decimal("3327.50"),
            by_category=[
                StatsGroup(value="bills", count=3, total_amount=Decimal("3327.50"))
            ],
        )

        async def fake_rewrite(messages, *, model):
            return "how much did I spend in total"

        async def fake_hybrid_search(session, query, filters=None, limit=10):
            return SearchResults(query=query, results=[hit])

        async def fake_stats(session, filters=None):
            return stats

        monkeypatch.setattr(rag, "rewrite_query", fake_rewrite)
        monkeypatch.setattr(search, "hybrid_search", fake_hybrid_search)
        monkeypatch.setattr(search, "compute_stats", fake_stats)

        response = client.post(
            "/api/llm/chat",
            json={
                "model": "m",
                "messages": [{"role": "user", "content": "Hoeveel heb ik besteed?"}],
                "use_files": True,
            },
        )
        assert response.status_code == 200
        messages = fake_upstream.chat_request_payload["messages"]
        context = messages[-2]["content"]
        assert "Aggregated" in context
        assert "3327.50" in context
        assert "category bills: 3 files" in context

    def test_filters_reach_the_search(
        self, fake_upstream: FakeUpstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_upstream.chat_chunks = sse("ok")
        captured: dict = {}

        async def fake_rewrite(messages, *, model):
            return "what does the bill say"

        async def fake_hybrid_search(session, query, filters=None, limit=10):
            captured["filters"] = filters
            captured["limit"] = limit
            return SearchResults(query=query, results=[])

        async def no_stats(session, filters=None):
            raise AssertionError("stats must not run for this query")

        monkeypatch.setattr(rag, "rewrite_query", fake_rewrite)
        monkeypatch.setattr(search, "hybrid_search", fake_hybrid_search)
        monkeypatch.setattr(search, "compute_stats", no_stats)

        response = client.post(
            "/api/llm/chat",
            json={
                "model": "m",
                "messages": [{"role": "user", "content": "Hi"}],
                "use_files": True,
                "filters": {"category": "bills"},
            },
        )
        assert response.status_code == 200
        assert captured["filters"].category == "bills"
        # The configured max sources is the retrieval limit.
        assert captured["limit"] == get_settings().rag_max_sources

    def test_without_use_files_search_is_not_used(
        self, fake_upstream: FakeUpstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_upstream.chat_chunks = sse("ok")

        async def no_search(*args, **kwargs):
            raise AssertionError("search must not run without use_files")

        monkeypatch.setattr(search, "hybrid_search", no_search)
        response = client.post(
            "/api/llm/chat",
            json={"model": "m", "messages": [{"role": "user", "content": "Hi"}]},
        )
        assert response.status_code == 200

    def test_rag_without_embedder_is_503(
        self, fake_upstream: FakeUpstream, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def fake_rewrite(messages, *, model):
            return "restaurant bill"

        async def failing_search(session, query, filters=None, limit=10):
            raise embeddings.EmbeddingError("model not loaded")

        monkeypatch.setattr(rag, "rewrite_query", fake_rewrite)
        monkeypatch.setattr(search, "hybrid_search", failing_search)
        response = client.post(
            "/api/llm/chat",
            json={
                "model": "m",
                "messages": [{"role": "user", "content": "x"}],
                "use_files": True,
            },
        )
        assert response.status_code == 503
        assert "unavailable" in response.json()["detail"]