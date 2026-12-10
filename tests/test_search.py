"""Tests for hybrid search, stats and the RAG chat helpers.

The unit tests (RRF merge, keyword heuristic, context builder, query
rewrite) run everywhere; the DB-backed ones run against the compose
Postgres and are skipped when it is unreachable — same pattern as
``test_db_ingest``.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.core.llm import LLMUpstreamError
from app.schemas.files import FileStats, SearchHit, StatsGroup
from app.services import rag, search


class TestRrfScores:
    """Reciprocal Rank Fusion: agreement between the lists beats single lists."""

    def test_chunk_in_both_lists_outranks_single_list_chunks(self) -> None:
        a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        scores = search._rrf_scores([a, b], [a, c])
        assert scores[a] > scores[b]
        assert scores[a] > scores[c]

    def test_higher_rank_scores_higher(self) -> None:
        a, b = uuid.uuid4(), uuid.uuid4()
        scores = search._rrf_scores([a, b], [])
        assert scores[a] > scores[b]
        assert scores[b] == pytest.approx(1.0 / (search.RRF_K + 2))

    def test_empty_lists(self) -> None:
        assert search._rrf_scores([], []) == {}


class TestMakeSnippet:
    def test_whitespace_collapsed(self) -> None:
        assert search._make_snippet("  hello \n\t world  ") == "hello world"

    def test_short_content_kept_whole(self) -> None:
        assert search._make_snippet("a bill") == "a bill"

    def test_long_content_truncated_with_ellipsis(self) -> None:
        snippet = search._make_snippet("x" * (search.SNIPPET_CHARS + 100))
        assert len(snippet) <= search.SNIPPET_CHARS + 1  # cap + "…"
        assert snippet.endswith("…")
        assert snippet.startswith("xxx")


class TestWantsStats:
    @pytest.mark.parametrize(
        "query",
        [
            "How much did I spend on bills?",
            "What is the total for 2026?",
            "gemiddelde kosten per maand",
            "hoeveel heb ik besteed?",
            "wat is het bedrag?",
        ],
    )
    def test_total_questions(self, query: str) -> None:
        assert rag.wants_stats(query)

    @pytest.mark.parametrize(
        "query",
        [
            "what does the manual say about warranty",
            "welke restaurant stond er op de foto",
            "samenvatting van dit document",
            "wat staat er op de factuur?",
        ],
    )
    def test_other_questions(self, query: str) -> None:
        assert not rag.wants_stats(query)


def _hit(**overrides) -> SearchHit:
    data = dict(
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
    data.update(overrides)
    return SearchHit(**data)


class TestBuildRagContext:
    def test_numbered_sources_and_citation_instruction(self) -> None:
        hit = _hit()
        context, sources = rag.build_rag_context([hit], None)
        assert "[1]" in context
        assert str(hit.file_id) in context
        assert "THE LOCAL DINERS" in context
        assert "ONLY" in context
        assert sources[0]["file_id"] == str(hit.file_id)
        assert sources[0]["snippet"] == hit.snippet

    def test_stats_block_when_provided(self) -> None:
        stats = FileStats(
            overall_count=3,
            overall_total=Decimal("3327.50"),
            by_category=[
                StatsGroup(value="bills", count=2, total_amount=Decimal("3327.50"))
            ],
        )
        context, _ = rag.build_rag_context([], stats)
        assert "Aggregated" in context
        assert "3327.50" in context
        assert "category bills: 2 files" in context

    def test_no_hits_no_stats_says_nothing_found(self) -> None:
        context, sources = rag.build_rag_context([], None)
        assert "nothing" in context.lower()
        assert sources == []

    def test_hits_without_stats_has_no_stats_block(self) -> None:
        context, _ = rag.build_rag_context([_hit()], None)
        assert "Aggregated" not in context


class TestRewriteQuery:
    async def test_uses_history_and_latest_message(self, monkeypatch) -> None:
        captured: dict = {}

        async def fake_chat(messages, *, model, response_format=None):
            captured["messages"] = messages
            captured["model"] = model
            return "restaurant bill bangalore june 2015"

        monkeypatch.setattr(rag, "chat_completion", fake_chat)
        query = await rag.rewrite_query(
            [
                {"role": "user", "content": "ik had een restaurant aan zee"},
                {"role": "assistant", "content": "Leuk! Wil je weten hoeveel het kostte?"},
                {"role": "user", "content": "hoeveel kostte dat?"},
            ],
            model="m",
        )
        assert query == "restaurant bill bangalore june 2015"
        assert captured["model"] == "m"
        prompt = captured["messages"][-1]["content"]
        assert "hoeveel kostte dat?" in prompt
        assert "restaurant aan zee" in prompt

    async def test_falls_back_to_original_on_upstream_error(self, monkeypatch) -> None:
        async def boom(messages, *, model, response_format=None):
            raise LLMUpstreamError("down")

        monkeypatch.setattr(rag, "chat_completion", boom)
        query = await rag.rewrite_query(
            [{"role": "user", "content": "wat kostte het?"}], model="m"
        )
        assert query == "wat kostte het?"

    async def test_empty_rewrite_falls_back(self, monkeypatch) -> None:
        async def blank(messages, *, model, response_format=None):
            return "   "

        monkeypatch.setattr(rag, "chat_completion", blank)
        query = await rag.rewrite_query([{"role": "user", "content": "x"}], model="m")
        assert query == "x"

    async def test_strips_quotes(self, monkeypatch) -> None:
        async def quoted(messages, *, model, response_format=None):
            return '"restaurant bill"'

        monkeypatch.setattr(rag, "chat_completion", quoted)
        query = await rag.rewrite_query([{"role": "user", "content": "x"}], model="m")
        assert query == "restaurant bill"


# --- DB-backed tests --------------------------------------------------------
#
# Same pattern as test_db_ingest: real compose Postgres, skipped when it
# is unreachable. Fixtures are reused from that module.

from tests.test_db_ingest import _db_reachable, api_client, session_factory  # noqa: E402

from app.models.files import EMBEDDING_DIMENSION, File, FileChunk, FileStatus  # noqa: E402
from app.schemas.files import FileFilter  # noqa: E402
from app.services import embeddings, search  # noqa: E402

db_only = pytest.mark.skipif(
    not _db_reachable(),
    reason=(
        "PostgreSQL not reachable — start it with 'docker compose up -d db' "
        "and run 'alembic upgrade head'"
    ),
)


def _unit_vector(index: int) -> list[float]:
    """A 1024-dim unit vector with a single 1 at ``index`` (orthogonal legs)."""
    vector = [0.0] * EMBEDDING_DIMENSION
    vector[index] = 1.0
    return vector


class _FakeEmbedder:
    """Deterministic stand-in: every text embeds to the same vector."""

    def __init__(self, vector: list[float]) -> None:
        self.vector = vector

    def embed_query(self, text: str) -> list[float]:
        return self.vector


def _install_embedder(monkeypatch, index: int) -> None:
    monkeypatch.setattr(embeddings, "_embedder", _FakeEmbedder(_unit_vector(index)))


async def _add_file(session, *, name, chunks=(), status=None, **fields) -> File:
    """Create a file record (plus chunks) for the DB-backed tests."""
    record = File(
        original_filename=name,
        stored_path=f"_inbox/{name}",
        mime_type="image/jpeg",
        size=1,
        sha256=uuid.uuid4().hex,
        status=status or FileStatus.DONE.value,
        tags=[],
        **fields,
    )
    session.add(record)
    await session.flush()
    for chunk_index, (content, vector_index) in enumerate(chunks):
        session.add(
            FileChunk(
                file_id=record.id,
                chunk_index=chunk_index,
                content=content,
                embedding=_unit_vector(vector_index),
            )
        )
    return record


@db_only
class TestHybridSearch:
    async def test_both_legs_rank_and_group_per_file(
        self, session_factory, monkeypatch
    ) -> None:
        """The bill matches both legs and wins; the manual only the vector
        leg; the two bill chunks collapse into a single hit."""
        async with session_factory() as session:
            bill = await _add_file(
                session,
                name="DSC_3896.jpg",
                category="bills",
                location_city="Bangalore",
                merchant="THE LOCAL DINERS",
                document_date=date(2015, 6, 6),
                total_amount=Decimal("3280.00"),
                currency="INR",
                chunks=[
                    ("restaurant bill the local diners bangalore mojito 3280", 0),
                    ("restaurant bill continued items mojito mocktail", 0),
                ],
            )
            manual = await _add_file(
                session,
                name="manual.pdf",
                category="manuals",
                chunks=[("product manual instructions warranty", 1)],
            )
            bill_id, manual_id = bill.id, manual.id
            await session.commit()

        _install_embedder(monkeypatch, 0)
        async with session_factory() as session:
            results = await search.hybrid_search(session, "restaurant bill", limit=10)

        assert results.query == "restaurant bill"
        # One hit per file, best first: both legs agree the bill is closest.
        assert [hit.file_id for hit in results.results] == [bill_id, manual_id]
        top = results.results[0]
        assert top.filename == "DSC_3896.jpg"
        assert top.merchant == "THE LOCAL DINERS"
        assert "restaurant" in top.snippet

    async def test_filters_narrow_the_results(
        self, session_factory, monkeypatch
    ) -> None:
        async with session_factory() as session:
            await _add_file(session, name="bill.jpg", category="bills",
                            chunks=[("restaurant bill", 0)])
            manual = await _add_file(session, name="manual.pdf", category="manuals",
                                     chunks=[("restaurant manual", 0)])
            manual_id = manual.id
            await session.commit()

        _install_embedder(monkeypatch, 0)
        async with session_factory() as session:
            results = await search.hybrid_search(
                session, "restaurant", FileFilter(category="manuals"), limit=10
            )
        assert [hit.file_id for hit in results.results] == [manual_id]

    async def test_limit_caps_the_file_hits(
        self, session_factory, monkeypatch
    ) -> None:
        async with session_factory() as session:
            for index in range(3):
                await _add_file(
                    session,
                    name=f"file-{index}.jpg",
                    chunks=[(f"restaurant bill {index}", 0)],
                )
            await session.commit()

        _install_embedder(monkeypatch, 0)
        async with session_factory() as session:
            results = await search.hybrid_search(session, "restaurant", limit=2)
        assert len(results.results) == 2

    async def test_blank_query_returns_nothing(self, session_factory, monkeypatch) -> None:
        _install_embedder(monkeypatch, 0)
        async with session_factory() as session:
            results = await search.hybrid_search(session, "   ")
        assert results.results == []


@db_only
class TestComputeStats:
    async def test_counts_sums_and_grouping(self, session_factory) -> None:
        async with session_factory() as session:
            await _add_file(
                session,
                name="a.jpg",
                category="bills",
                location_city="Amsterdam",
                document_date=date(2026, 11, 5),
                total_amount=Decimal("47.50"),
            )
            await _add_file(
                session,
                name="b.jpg",
                category="bills",
                location_city="Amsterdam",
                document_date=date(2026, 11, 20),
                total_amount=Decimal("12.00"),
            )
            await _add_file(
                session,
                name="c.jpg",
                category="manuals",
                document_date=date(2026, 1, 1),
            )
            # Files that did not make it through the pipeline are excluded.
            await _add_file(
                session,
                name="d.jpg",
                category="bills",
                location_city="Amsterdam",
                document_date=date(2026, 11, 21),
                total_amount=Decimal("99.00"),
                status=FileStatus.FAILED.value,
            )
            await _add_file(
                session,
                name="e.jpg",
                category="bills",
                location_city="Amsterdam",
                document_date=date(2026, 11, 22),
                total_amount=Decimal("5.00"),
                status=FileStatus.PENDING.value,
            )
            await session.commit()

        async with session_factory() as session:
            stats = await search.compute_stats(session)

        assert stats.overall_count == 3
        assert stats.overall_total == Decimal("59.50")
        bills = next(group for group in stats.by_category if group.value == "bills")
        assert bills.count == 2
        assert bills.total_amount == Decimal("59.50")
        manuals = next(group for group in stats.by_category if group.value == "manuals")
        assert manuals.count == 1
        assert manuals.total_amount is None
        amsterdam = next(group for group in stats.by_city if group.value == "Amsterdam")
        assert amsterdam.count == 2
        months = {group.value: group for group in stats.by_month}
        assert months["2026-11"].count == 2
        assert months["2026-01"].count == 1

        # The shared FileFilter narrows the aggregates too.
        async with session_factory() as session:
            stats = await search.compute_stats(session, FileFilter(category="bills"))
        assert stats.overall_count == 2


@db_only
class TestSearchRoutes:
    async def test_search_endpoint_returns_grouped_hits(
        self, api_client, session_factory, monkeypatch
    ) -> None:
        async with session_factory() as session:
            await _add_file(
                session,
                name="bill.jpg",
                category="bills",
                chunks=[("restaurant bill the local diners", 0)],
            )
            await session.commit()

        _install_embedder(monkeypatch, 0)
        response = await api_client.get("/api/search", params={"q": "restaurant bill"})
        assert response.status_code == 200
        body = response.json()
        assert body["query"] == "restaurant bill"
        assert len(body["results"]) == 1
        assert body["results"][0]["filename"] == "bill.jpg"
        assert "snippet" in body["results"][0]

    async def test_search_requires_q(self, api_client) -> None:
        assert (await api_client.get("/api/search")).status_code == 422

    async def test_search_without_embedder_is_503(
        self, api_client, session_factory, monkeypatch
    ) -> None:
        monkeypatch.setattr(embeddings, "_embedder", None)
        response = await api_client.get("/api/search", params={"q": "anything"})
        assert response.status_code == 503

    async def test_stats_endpoint(self, api_client, session_factory) -> None:
        async with session_factory() as session:
            await _add_file(
                session,
                name="a.jpg",
                category="bills",
                location_city="Amsterdam",
                document_date=date(2026, 11, 5),
                total_amount=Decimal("47.50"),
            )
            await session.commit()

        # "stats" must not be swallowed by /{file_id} (that would 422).
        response = await api_client.get("/api/files/stats")
        assert response.status_code == 200
        body = response.json()
        assert body["overall_count"] == 1
        assert body["overall_total"] == "47.50"
        assert body["by_category"][0]["value"] == "bills"

    async def test_stats_filter_params(self, api_client, session_factory) -> None:
        async with session_factory() as session:
            await _add_file(session, name="a.jpg", category="bills")
            await _add_file(session, name="b.jpg", category="manuals")
            await session.commit()

        response = await api_client.get(
            "/api/files/stats", params={"category": "manuals"}
        )
        assert response.status_code == 200
        assert response.json()["overall_count"] == 1