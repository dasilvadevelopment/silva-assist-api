"""Unit tests for the ingestion pipeline logic (no DB, no network).

The LLM call is mocked; these cover schema validation, the retry-once
behaviour on invalid JSON, and the queue itself.
"""

from decimal import Decimal
import json

import pytest

from app.services import ingest


def _valid_payload(**overrides) -> dict:
    payload = {
        "category": "receipts",
        "confidence": 0.9,
        "merchant": "Albert Heijn",
        "city": "Amsterdam",
        "address": None,
        "document_date": "2026-12-01",
        "total_amount": 47.5,
        "currency": "EUR",
        "line_items": [{"name": "Melk", "qty": 2, "price": 1.79}],
        "vat": 8.05,
        "payment_method": "pin",
        "summary": "Boodschappen bij Albert Heijn.",
        "tags": ["boodschappen", "etenswaren"],
        "language": "nl",
        "transcription": "Albert Heijn\nMelk 2 1.79 3.58\nTotaal 47.50",
    }
    payload.update(overrides)
    return payload


CATEGORIES = ["bills", "receipts", "invoices", "documents", "manuals", "photos", "other"]


class TestValidateExtraction:
    def test_valid_payload(self) -> None:
        result = ingest.validate_extraction(_valid_payload(), CATEGORIES)
        assert result.category == "receipts"
        assert result.merchant == "Albert Heijn"
        assert result.total_amount == Decimal("47.5")
        assert result.document_date.isoformat() == "2026-12-01"

    def test_unknown_category_becomes_other(self) -> None:
        result = ingest.validate_extraction(_valid_payload(category="groceries"), CATEGORIES)
        assert result.category == "other"

    def test_proposed_category_with_description_is_kept(self) -> None:
        """A new category *with* a description is a proposal, not an error."""
        result = ingest.validate_extraction(
            _valid_payload(
                category="wedding-invites",
                category_description="Wedding invitations and cards",
            ),
            CATEGORIES,
        )
        assert result.category == "wedding-invites"
        assert result.category_description == "Wedding invitations and cards"

    def test_proposed_category_name_is_slugified(self) -> None:
        result = ingest.validate_extraction(
            _valid_payload(category="Wedding Invites", category_description="Cards"),
            CATEGORIES,
        )
        assert result.category == "wedding-invites"

    def test_known_category_loses_its_description(self) -> None:
        """The description is only meaningful for proposals."""
        result = ingest.validate_extraction(
            _valid_payload(category="receipts", category_description="Shop receipts"),
            CATEGORIES,
        )
        assert result.category == "receipts"
        assert result.category_description is None

    def test_missing_required_field_raises(self) -> None:
        payload = _valid_payload()
        del payload["confidence"]
        with pytest.raises(ingest.IngestError):
            ingest.validate_extraction(payload, CATEGORIES)

    def test_missing_transcription_raises(self) -> None:
        """``transcription`` is required so images always yield searchable text."""
        payload = _valid_payload()
        del payload["transcription"]
        with pytest.raises(ingest.IngestError):
            ingest.validate_extraction(payload, CATEGORIES)

    def test_transcription_is_required_in_the_json_schema(self) -> None:
        """The JSON schema sent to the LLM lists transcription as required."""
        assert "transcription" in ingest.CLASSIFY_JSON_SCHEMA["required"]

    def test_confidence_out_of_range_raises(self) -> None:
        with pytest.raises(ingest.IngestError):
            ingest.validate_extraction(_valid_payload(confidence=1.5), CATEGORIES)

    def test_tags_capped_at_eight(self) -> None:
        payload = _valid_payload(tags=[f"tag{i}" for i in range(20)])
        result = ingest.validate_extraction(payload, CATEGORIES)
        assert len(result.tags) == 8


class TestResolveExtractedText:
    """``extracted_text`` prefers the file's text layer and falls back to
    the model's verbatim transcription (images have no text layer)."""

    def test_pdf_text_layer_wins(self) -> None:
        extraction = ingest.validate_extraction(
            _valid_payload(transcription="ignored"), CATEGORIES
        )
        assert ingest.resolve_extracted_text("  PDF text  ", extraction) == "PDF text"

    def test_falls_back_to_transcription(self) -> None:
        extraction = ingest.validate_extraction(
            _valid_payload(transcription="Melk 2 1.79\nBieren 3 3.50"), CATEGORIES
        )
        assert ingest.resolve_extracted_text(None, extraction).startswith("Melk")
        assert ingest.resolve_extracted_text("   ", extraction).startswith("Melk")

    def test_both_empty(self) -> None:
        extraction = ingest.validate_extraction(_valid_payload(transcription=""), CATEGORIES)
        assert ingest.resolve_extracted_text(None, extraction) == ""


class TestClassifyWithRetry:
    @pytest.fixture(autouse=True)
    def _mock_chat(self, monkeypatch: pytest.MonkeyPatch):
        """Replace chat_completion with a scripted responder."""
        self.calls: list[dict] = []
        self.responses: list[str | Exception] = []

        async def fake_chat(messages, *, model, response_format=None):
            self.calls.append({"model": model, "messages": messages})
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response

        monkeypatch.setattr(ingest, "chat_completion", fake_chat)

    async def test_success_first_attempt(self) -> None:
        self.responses = [json.dumps(_valid_payload())]
        raw = await ingest.classify_with_retry("text", None, None)
        assert raw["category"] == "receipts"
        assert len(self.calls) == 1

    async def test_invalid_json_retried_once_then_succeeds(self) -> None:
        self.responses = ["not json", json.dumps(_valid_payload())]
        raw = await ingest.classify_with_retry("text", None, None)
        assert raw["category"] == "receipts"
        assert len(self.calls) == 2

    async def test_invalid_json_twice_fails(self) -> None:
        self.responses = ["not json", "also not json"]
        with pytest.raises(ingest.IngestError, match="invalid JSON twice"):
            await ingest.classify_with_retry("text", None, None)
        assert len(self.calls) == 2  # exactly one retry

    async def test_upstream_error_is_not_retried(self) -> None:
        from app.core.llm import LLMUpstreamError

        self.responses = [LLMUpstreamError("server down")]
        with pytest.raises(ingest.IngestError, match="server down"):
            await ingest.classify_with_retry("text", None, None)
        assert len(self.calls) == 1

    async def test_live_category_map_is_sent_in_the_prompt(self) -> None:
        """The DB-backed category list (name → description) reaches the prompt."""
        self.responses = [json.dumps(_valid_payload())]
        await ingest.classify_with_retry(
            "text",
            None,
            None,
            {"wedding-invites": "Wedding invitations and cards"},
        )
        system = self.calls[0]["messages"][0]["content"]
        assert "- wedding-invites: Wedding invitations and cards" in system


class TestIngestQueue:
    async def test_processes_in_fifo_order(self) -> None:
        queue = ingest.IngestQueue()
        processed: list[str] = []

        async def handler(file_id: str) -> None:
            processed.append(file_id)

        queue.start(handler)
        for file_id in ("a", "b", "c"):
            queue.enqueue(file_id)
        await queue.drain()
        await queue.stop()

        assert processed == ["a", "b", "c"]

    async def test_reset_drops_queued_items(self) -> None:
        queue = ingest.IngestQueue()
        queue.enqueue("x")
        queue.enqueue("y")
        assert queue.pending_count == 2
        queue.reset()
        assert queue.pending_count == 0