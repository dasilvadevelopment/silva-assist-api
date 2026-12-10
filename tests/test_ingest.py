"""Unit tests for the ingestion pipeline logic (no DB, no network).

The LLM call is mocked; these cover schema validation, the retry-once
behaviour on invalid JSON, and the queue itself.
"""

from decimal import Decimal
import json

import pytest

from app.services import ingest
from app.services.categories import CategoryIndex, CategoryInfo


def _valid_payload(**overrides) -> dict:
    payload = {
        "category_path": "receipts",
        "confidence": 0.9,
        "category_description": None,
        "question": None,
        "options": [],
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


CATEGORIES = CategoryIndex(
    [
        CategoryInfo("bills", "bills", "Bills", True),
        CategoryInfo("bills/restaurant", "restaurant", "Restaurant bills", False, "bills"),
        *(
            CategoryInfo(name, name, "", False)
            for name in ("receipts", "invoices", "documents", "manuals", "photos", "other")
        ),
    ]
)


class TestValidateExtraction:
    def test_valid_payload(self) -> None:
        result = ingest.validate_extraction(_valid_payload(), CATEGORIES)
        assert result.category_path == "receipts"
        assert result.question is None
        assert result.options == []
        assert result.merchant == "Albert Heijn"
        assert result.total_amount == Decimal("47.5")
        assert result.document_date.isoformat() == "2026-12-01"

    def test_legacy_category_key_is_accepted(self) -> None:
        """Extractions stored before the tree used "category"."""
        payload = _valid_payload()
        payload["category"] = payload.pop("category_path")
        assert ingest.validate_extraction(payload, CATEGORIES).category_path == "receipts"

    def test_subcategory_path_is_normalised(self) -> None:
        result = ingest.validate_extraction(
            _valid_payload(category_path=" Bills / Restaurant "), CATEGORIES
        )
        assert result.category_path == "bills/restaurant"
        assert result.options == []

    def test_unusable_path_becomes_a_question_with_the_top_folders(self) -> None:
        result = ingest.validate_extraction(_valid_payload(category_path="///"), CATEGORIES)
        assert result.category_path == "bills"
        assert result.question == ingest.NO_FOLDER_QUESTION
        assert [o.path for o in result.options] == ["bills", "documents", "invoices", "manuals"]

    def test_other_is_never_a_folder(self) -> None:
        """'other' (still in this tree) is a catch-all: ask, with the model's real options."""
        result = ingest.validate_extraction(
            _valid_payload(
                category_path="other",
                options=[
                    {"path": "other", "is_new": False, "description": None,
                     "parent_description": None},
                    {"path": "manuals", "is_new": False, "description": None,
                     "parent_description": None},
                ],
            ),
            CATEGORIES,
        )
        assert result.category_path == "manuals"
        assert result.question == ingest.NO_FOLDER_QUESTION
        assert [o.path for o in result.options] == ["manuals"]
        reason = ingest.review_reason(result, CATEGORIES, 0.6)
        assert reason == "the classifier asked a question"

    def test_new_path_becomes_an_option_with_its_description(self) -> None:
        """A new path is a proposal: it is always offered, with its description."""
        result = ingest.validate_extraction(
            _valid_payload(
                category_path="DnD/Characters",
                category_description="D&D character sheets",
            ),
            CATEGORIES,
        )
        assert result.category_path == "dnd/characters"
        assert result.category_description == "D&D character sheets"
        assert [o.model_dump() for o in result.options] == [
            {
                "path": "dnd/characters",
                "is_new": True,
                "description": "D&D character sheets",
                "parent_description": None,
            }
        ]

    def test_question_and_options_are_parsed(self) -> None:
        result = ingest.validate_extraction(
            _valid_payload(
                category_path="bills/restaurant",
                confidence=0.55,
                question=" This looks like a restaurant bill. Put it in bills/restaurant, "
                "or make a separate top-level folder restaurant? ",
                options=[
                    {"path": "bills/restaurant", "is_new": False},
                    {"path": "Restaurant", "is_new": True, "description": "Restaurant bills"},
                ],
            ),
            CATEGORIES,
        )
        assert result.question.startswith("This looks like a restaurant bill.")
        assert [(o.path, o.is_new, o.description) for o in result.options] == [
            ("bills/restaurant", False, None),
            ("restaurant", True, "Restaurant bills"),
        ]

    def test_is_new_is_recomputed_and_options_cleaned(self) -> None:
        """The model's is_new claim is not trusted; duplicates and junk go;
        at most four options survive; the chosen path is included."""
        result = ingest.validate_extraction(
            _valid_payload(
                category_path="dnd/characters",
                question="Waar hoort dit?",
                options=[
                    {"path": "bills", "is_new": True},
                    {"path": "BILLS", "is_new": False},
                    {"path": "!!!", "is_new": True},
                    {"path": "a/b/c/d/e/f", "is_new": True},
                    {
                        "path": "games/dnd",
                        "is_new": False,
                        "description": "D&D",
                        "parent_description": "Games",
                    },
                    {"path": "bills/restaurant", "is_new": True, "description": "x"},
                    {"path": "manuals", "is_new": False},
                    {"path": "photos", "is_new": False},
                ],
            ),
            CATEGORIES,
        )
        assert [(o.path, o.is_new) for o in result.options] == [
            ("dnd/characters", True),
            ("bills", False),
            ("games/dnd", True),
            ("bills/restaurant", False),
        ]
        games = result.options[2]
        assert (games.description, games.parent_description) == ("D&D", "Games")
        # Existing paths carry no proposal descriptions.
        assert result.options[3].description is None

    def test_new_parent_borrows_the_description_of_its_own_option(self) -> None:
        result = ingest.validate_extraction(
            _valid_payload(
                category_path="dnd/characters",
                question="D&D?",
                options=[
                    {"path": "dnd/characters", "is_new": True, "description": "Sheets"},
                    {"path": "dnd", "is_new": True, "description": "All D&D material"},
                ],
            ),
            CATEGORIES,
        )
        assert result.options[0].parent_description == "All D&D material"

    def test_known_path_loses_its_description(self) -> None:
        """The description is only meaningful for proposals."""
        result = ingest.validate_extraction(
            _valid_payload(category_path="receipts", category_description="Shop receipts"),
            CATEGORIES,
        )
        assert result.category_path == "receipts"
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


class TestNeedsInput:
    """When a file waits for the user, and what it asks."""

    MIN = 0.6

    def _extraction(self, **overrides):
        return ingest.validate_extraction(_valid_payload(**overrides), CATEGORIES)

    def test_confident_existing_path_is_filed(self) -> None:
        assert ingest.review_reason(self._extraction(), CATEGORIES, self.MIN) is None

    def test_low_confidence_asks_about_the_chosen_path(self) -> None:
        extraction = self._extraction(confidence=0.4)
        assert "confidence" in ingest.review_reason(extraction, CATEGORIES, self.MIN)
        question, options = ingest.ensure_question(extraction)
        assert question == "Not sure where this belongs. File it under receipts?"
        assert [(o.path, o.is_new) for o in options] == [("receipts", False)]

    def test_new_path_asks_even_when_confident(self) -> None:
        extraction = self._extraction(
            category_path="dnd/characters", confidence=0.95, category_description="Sheets"
        )
        assert "new category" in ingest.review_reason(extraction, CATEGORIES, self.MIN)
        question, options = ingest.ensure_question(extraction)
        assert question == "Create a new folder dnd/characters for this file?"
        assert [(o.path, o.is_new, o.description) for o in options] == [
            ("dnd/characters", True, "Sheets")
        ]

    def test_a_question_from_the_model_is_kept(self) -> None:
        extraction = self._extraction(
            category_path="bills/restaurant",
            confidence=0.9,
            question="Restaurant of supermarkt?",
            options=[{"path": "bills/groceries", "is_new": True}],
        )
        assert ingest.review_reason(extraction, CATEGORIES, self.MIN)
        question, options = ingest.ensure_question(extraction)
        assert question == "Restaurant of supermarkt?"
        assert [o.path for o in options] == ["bills/restaurant", "bills/groceries"]

    def test_note_lets_a_new_path_be_created_without_asking(self) -> None:
        extraction = self._extraction(
            category_path="bills/work/restaurant", confidence=0.9, category_description="Work"
        )
        assert ingest.review_reason(extraction, CATEGORIES, self.MIN, "work dinner") is None
        # Without the note, or with a blank one, it still asks.
        assert ingest.review_reason(extraction, CATEGORIES, self.MIN, "  ")
        assert ingest.review_reason(extraction, CATEGORIES, self.MIN)

    def test_note_does_not_silence_a_question_or_low_confidence(self) -> None:
        unsure = self._extraction(category_path="bills/work", confidence=0.3)
        assert "confidence" in ingest.review_reason(unsure, CATEGORIES, self.MIN, "work")
        asked = self._extraction(category_path="bills/work", question="Work or private?")
        assert ingest.review_reason(asked, CATEGORIES, self.MIN, "work")

    def test_deep_new_path_borrows_its_parents_description(self) -> None:
        extraction = self._extraction(
            category_path="bills/work/restaurant",
            category_description="Work dinners",
            question="Work?",
            options=[
                {"path": "bills/work/restaurant", "is_new": True, "description": "Work dinners"},
                {"path": "bills/work", "is_new": True, "description": "Work bills"},
            ],
        )
        assert extraction.options[0].parent_description == "Work bills"
        assert ingest.new_path_descriptions(extraction) == ("Work dinners", "Work bills")

    def test_every_schema_property_is_required(self) -> None:
        """The LLM server's grammar lets the model skip optional properties
        (it dropped merchant/city/date/total on images), so all are required."""
        schema = ingest.CLASSIFY_JSON_SCHEMA
        assert set(schema["required"]) == set(schema["properties"])
        option = schema["properties"]["options"]["items"]
        assert set(option["required"]) == set(option["properties"])

    def test_schema_extracts_before_it_classifies(self) -> None:
        order = list(ingest.CLASSIFY_JSON_SCHEMA["properties"])
        assert order.index("transcription") < order.index("merchant") < order.index("category_path")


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
        assert raw["category_path"] == "receipts"
        assert len(self.calls) == 1

    async def test_invalid_json_retried_once_then_succeeds(self) -> None:
        self.responses = ["not json", json.dumps(_valid_payload())]
        raw = await ingest.classify_with_retry("text", None, None)
        assert raw["category_path"] == "receipts"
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

    async def test_live_category_tree_is_sent_in_the_prompt(self) -> None:
        """The DB-backed tree (path → description) and the rules reach the prompt."""
        self.responses = [json.dumps(_valid_payload())]
        await ingest.classify_with_retry("text", None, None, CATEGORIES)
        system = self.calls[0]["messages"][0]["content"]
        assert "- bills: Bills\n  - bills/restaurant: Restaurant bills" in system
        assert "There is NO catch-all folder" in system
        assert "dnd/characters" in system

    async def test_caption_is_sent_as_a_note(self) -> None:
        self.responses = [json.dumps(_valid_payload())]
        await ingest.classify_with_retry("receipt text", None, None, CATEGORIES, "work dinner")
        user = self.calls[0]["messages"][1]["content"]
        assert user == 'Note from the user about this file: "work dinner"\n\nreceipt text'
        system = self.calls[0]["messages"][0]["content"]
        assert '"work dinner"' in system and "ASK with" in system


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