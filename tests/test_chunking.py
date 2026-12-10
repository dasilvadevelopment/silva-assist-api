"""Unit tests for chunking and searchable-text building."""

from datetime import date
from decimal import Decimal

from app.schemas.files import ExtractionResult
from app.services.chunking import CHUNK_OVERLAP_WORDS, CHUNK_WORDS, build_searchable_text, chunk_text


def _extraction(**overrides) -> ExtractionResult:
    data = {
        "category": "receipts",
        "confidence": 0.9,
        "merchant": "Albert Heijn",
        "city": "Amsterdam",
        "document_date": date(2026, 12, 1),
        "total_amount": Decimal("47.50"),
        "currency": "EUR",
        "tags": ["boodschappen"],
        "summary": "Boodschappen bij Albert Heijn.",
        "transcription": "Melk Brood Bieren",
    }
    data.update(overrides)
    return ExtractionResult.model_validate(data)


class TestBuildSearchableText:
    def test_contains_key_fields(self) -> None:
        text = build_searchable_text(_extraction(), "Melk Brood Bieren")
        assert "Albert Heijn" in text
        assert "Amsterdam" in text
        assert "2026-12-01" in text
        assert "47.50" in text
        assert "boodschappen" in text
        assert "Melk Brood Bieren" in text

    def test_empty_extraction(self) -> None:
        extraction = _extraction(
            merchant=None, city=None, document_date=None,
            total_amount=None, tags=[], summary=None,
        )
        assert build_searchable_text(extraction, "") == ""


class TestChunkText:
    def test_short_text_single_chunk(self) -> None:
        chunks = chunk_text("one two three")
        assert chunks == ["one two three"]

    def test_empty(self) -> None:
        assert chunk_text("") == []
        assert chunk_text("   ") == []

    def test_long_text_chunks_with_overlap(self) -> None:
        words = [f"woord{i}" for i in range(CHUNK_WORDS * 3)]
        chunks = chunk_text(" ".join(words))

        assert len(chunks) >= 3
        # Each chunk holds ~CHUNK_WORDS words.
        for chunk in chunks:
            assert len(chunk.split()) <= CHUNK_WORDS
        # Overlap: the end of one chunk reappears at the start of the next.
        second_start = chunks[1].split()[:CHUNK_OVERLAP_WORDS]
        first_end = chunks[0].split()[-CHUNK_OVERLAP_WORDS:]
        assert second_start == first_end