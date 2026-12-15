"""DB-backed tests for clarifying questions and answering them.

Covers the pipeline end to end with a mocked LLM (a confident existing
path is filed; a new path, low confidence or a question from the model
keeps the file in ``_inbox`` with its question + options stored), and
``POST /api/files/{id}/answer`` with an existing option, a new option
(which creates the categories) and a custom path. The category tree
endpoints themselves live in test_category_tree.

Runs against the compose Postgres (``docker compose up -d db``) on the
dedicated ``silva_test`` database — never the dev database. Skipped when
the database is unreachable. Fixtures are reused from test_db_ingest.
"""

from __future__ import annotations

import io
import json
import uuid

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.files import EMBEDDING_DIMENSION, Category, File, FileChunk, FileStatus
from app.services import embeddings, ingest
from tests.test_db_ingest import _db_reachable, api_client, session_factory  # noqa: F401

db_only = pytest.mark.skipif(
    not _db_reachable(),
    reason="PostgreSQL not reachable — start it with 'docker compose up -d db'",
)


def _jpeg_bytes() -> bytes:
    """A small real JPEG so the pipeline's resize step succeeds."""
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(buffer, format="JPEG")
    return buffer.getvalue()


def _extraction_payload(**overrides) -> dict:
    """A valid classifier response (as the mocked LLM would return)."""
    payload = {
        "category_path": "bills/restaurant",
        "confidence": 0.9,
        "category_description": None,
        "question": None,
        "options": [],
        "merchant": "The Local Diners",
        "city": "Bangalore",
        "address": None,
        "document_date": "2015-06-06",
        "total_amount": 3280.0,
        "currency": "INR",
        "line_items": [{"name": "Thali", "qty": 2, "price": 450}],
        "vat": None,
        "payment_method": None,
        "summary": "Restaurant bill.",
        "tags": [],
        "language": "en",
        "transcription": "The Local Diners\nThali 2 450\nTotal 3280",
    }
    payload.update(overrides)
    return payload


class _FakeEmbedder:
    """Zero-vector embedder so tests never load the 2 GB real model."""

    def embed_passages(self, texts):
        return [[0.0] * EMBEDDING_DIMENSION for _ in texts]

    def embed_query(self, text):
        return [0.0] * EMBEDDING_DIMENSION


def _scripted_chat(responses: list[dict]):
    """A ``chat_completion`` stand-in returning scripted JSON payloads."""

    async def fake_chat(messages, *, model, response_format=None):
        return json.dumps(responses.pop(0))

    return fake_chat


async def _seed_tree(session_factory) -> None:
    """bills (per city) → restaurant, groceries; manuals; other."""
    async with session_factory() as session:
        bills = Category(name="bills", path="bills", description="Bills", use_location=True)
        session.add_all(
            [
                bills,
                Category(name="manuals", path="manuals", description="Manuals"),
                Category(name="other", path="other", description="Other"),
            ]
        )
        await session.flush()
        for sub in ("restaurant", "groceries"):
            session.add(
                Category(name=sub, path=f"bills/{sub}", parent_id=bills.id, description=sub)
            )
        await session.commit()


@pytest.fixture
def env(session_factory, tmp_path, monkeypatch):
    """Temporary storage root, fake embedder, scripted LLM; returns
    ``(tmp_path, responses)``.

    The answer/PATCH routes re-index through the module-level
    ``async_session_factory`` imported in the route module (not the
    request-scoped ``get_db``), so it is pointed at the test DB too.
    """
    import app.api.routes.files as files_route

    monkeypatch.setattr(get_settings(), "storage_root", str(tmp_path))
    monkeypatch.setattr(get_settings(), "llm_vision_enabled", True)
    monkeypatch.setattr(get_settings(), "classify_min_confidence", 0.6)
    monkeypatch.setattr(files_route, "async_session_factory", session_factory)
    monkeypatch.setattr(embeddings, "_embedder", _FakeEmbedder())
    responses: list[dict] = []
    monkeypatch.setattr(ingest, "chat_completion", _scripted_chat(responses))
    return tmp_path, responses


async def _pending_image(session_factory, tmp_path, name: str = "bill.jpg") -> str:
    source = tmp_path / "_inbox" / name
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(_jpeg_bytes())
    async with session_factory() as session:
        record = File(
            original_filename=name,
            stored_path=f"_inbox/{name}",
            mime_type="image/jpeg",
            size=source.stat().st_size,
            sha256=uuid.uuid4().hex,
            status=FileStatus.PENDING.value,
            tags=[],
        )
        session.add(record)
        await session.commit()
        return str(record.id)


async def _processed(
    session_factory, tmp_path, responses, payload: dict, *, seed: bool = True, name: str = "bill.jpg"
) -> str:
    """Run the real pipeline on a fresh inbox image with ``payload``
    (``seed=False`` for the second file of a test)."""
    if seed:
        await _seed_tree(session_factory)
    file_id = await _pending_image(session_factory, tmp_path, name)
    responses.append(payload)
    await ingest._run_pipeline(session_factory, file_id)
    return file_id


async def _get(session_factory, file_id: str) -> File:
    async with session_factory() as session:
        return await session.get(File, uuid.UUID(file_id))


async def _paths(session_factory) -> list[str]:
    async with session_factory() as session:
        return sorted((await session.execute(select(Category.path))).scalars().all())


async def _chunk_count(session_factory, file_id: str) -> int:
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(FileChunk).where(FileChunk.file_id == uuid.UUID(file_id))
            )
        ).scalars().all()
    return len(rows)


@db_only
class TestPipelineQuestions:
    async def test_confident_existing_path_is_filed_with_location(
        self, session_factory, env
    ) -> None:
        tmp_path, responses = env
        file_id = await _processed(session_factory, tmp_path, responses, _extraction_payload())

        record = await _get(session_factory, file_id)
        assert record.status == FileStatus.DONE.value
        assert record.category == "bills/restaurant"
        assert record.question is None and record.options is None
        assert record.stored_path == (
            "bills/restaurant/bangalore/2015-06-06_the-local-diners_3280.00.jpg"
        )
        assert (tmp_path / record.stored_path).exists()
        assert not (tmp_path / "_inbox" / "bill.jpg").exists()
        # The image's transcription is its searchable text.
        assert "Total 3280" in (record.extracted_text or "")

    async def test_new_category_waits_in_inbox_with_question_and_options(
        self, session_factory, env
    ) -> None:
        """A D&D character sheet: the model proposes dnd/characters (new)."""
        tmp_path, responses = env
        file_id = await _processed(
            session_factory,
            tmp_path,
            responses,
            _extraction_payload(
                category_path="dnd/characters",
                confidence=0.85,
                category_description="Dungeons & Dragons character sheets",
                question="This is a D&D character sheet. Create a new folder dnd/characters?",
                options=[
                    {
                        "path": "dnd/characters",
                        "is_new": True,
                        "description": "Dungeons & Dragons character sheets",
                        "parent_description": "Dungeons & Dragons material",
                    },
                    {"path": "other", "is_new": False},
                ],
                city=None,
            ),
        )

        record = await _get(session_factory, file_id)
        assert record.status == FileStatus.NEEDS_REVIEW.value
        assert record.stored_path == "_inbox/bill.jpg"
        assert record.question.startswith("This is a D&D character sheet.")
        assert record.options == [
            {
                "path": "dnd/characters",
                "is_new": True,
                "description": "Dungeons & Dragons character sheets",
                "parent_description": "Dungeons & Dragons material",
            },
        ]  # the model's "other" option is dropped: there is no catch-all folder
        # Proposals are not categories until answered ...
        assert "dnd" not in await _paths(session_factory)
        # ... but the file is indexed (searchable) while it waits.
        assert await _chunk_count(session_factory, file_id) > 0

    async def test_low_confidence_gets_a_generated_question(self, session_factory, env) -> None:
        tmp_path, responses = env
        file_id = await _processed(
            session_factory, tmp_path, responses, _extraction_payload(confidence=0.3)
        )
        record = await _get(session_factory, file_id)
        assert record.status == FileStatus.NEEDS_REVIEW.value
        assert record.question == "Not sure where this belongs. File it under bills/restaurant?"
        assert [option["path"] for option in record.options] == ["bills/restaurant"]

    async def test_a_question_alone_triggers_review(self, session_factory, env) -> None:
        tmp_path, responses = env
        file_id = await _processed(
            session_factory,
            tmp_path,
            responses,
            _extraction_payload(
                question="Restaurant or groceries?",
                options=[{"path": "bills/groceries", "is_new": False}],
            ),
        )
        record = await _get(session_factory, file_id)
        assert record.status == FileStatus.NEEDS_REVIEW.value
        assert [option["path"] for option in record.options] == [
            "bills/restaurant",
            "bills/groceries",
        ]


@db_only
class TestAnswer:
    async def _waiting(self, session_factory, env, **payload) -> str:
        tmp_path, responses = env
        return await _processed(
            session_factory,
            tmp_path,
            responses,
            _extraction_payload(
                question="This looks like a restaurant bill. Put it in bills/restaurant, "
                "or make a separate top-level folder restaurant?",
                options=[
                    {"path": "bills/restaurant", "is_new": False},
                    {
                        "path": "restaurant",
                        "is_new": True,
                        "description": "Restaurant, café and bar bills",
                    },
                    {
                        "path": "food/eating-out",
                        "is_new": True,
                        "description": "Eating out",
                        "parent_description": "Food and drink",
                    },
                ],
                **payload,
            ),
        )

    async def test_existing_option_files_the_document(
        self, api_client, session_factory, env
    ) -> None:
        tmp_path, _ = env
        file_id = await self._waiting(session_factory, env)

        response = await api_client.post(
            f"/api/files/{file_id}/answer", json={"path": "bills/restaurant"}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == FileStatus.DONE.value
        assert body["category"] == "bills/restaurant"
        assert body["question"] is None and body["options"] is None
        assert body["stored_path"] == (
            "bills/restaurant/bangalore/2015-06-06_the-local-diners_3280.00.jpg"
        )
        assert (tmp_path / body["stored_path"]).exists()
        assert not (tmp_path / "_inbox" / "bill.jpg").exists()

    async def test_new_option_creates_the_category_with_its_description(
        self, api_client, session_factory, env
    ) -> None:
        file_id = await self._waiting(session_factory, env)

        response = await api_client.post(
            f"/api/files/{file_id}/answer", json={"path": "restaurant"}
        )
        assert response.status_code == 200
        # A new top-level category files without a city level by default.
        assert response.json()["stored_path"] == (
            "restaurant/2015-06-06_the-local-diners_3280.00.jpg"
        )
        async with session_factory() as session:
            row = (
                await session.execute(select(Category).where(Category.path == "restaurant"))
            ).scalar_one()
        assert row.description == "Restaurant, café and bar bills"
        assert row.parent_id is None and row.use_location is False

    async def test_new_two_level_option_creates_parent_and_child(
        self, api_client, session_factory, env
    ) -> None:
        file_id = await self._waiting(session_factory, env)
        response = await api_client.post(
            f"/api/files/{file_id}/answer", json={"path": "food/eating-out"}
        )
        assert response.status_code == 200
        assert response.json()["category"] == "food/eating-out"
        async with session_factory() as session:
            rows = {
                row.path: row
                for row in (
                    await session.execute(select(Category).where(Category.path.like("food%")))
                ).scalars()
            }
        assert rows["food"].description == "Food and drink"
        assert rows["food/eating-out"].description == "Eating out"
        assert rows["food/eating-out"].parent_id == rows["food"].id

    async def test_custom_path_is_normalised_and_created(
        self, api_client, session_factory, env
    ) -> None:
        file_id = await self._waiting(session_factory, env)
        response = await api_client.post(
            f"/api/files/{file_id}/answer",
            json={"path": "Bills / Eating Out", "description": "Dinners and lunches"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["category"] == "bills/eating-out"
        # Under bills, so the city level applies.
        assert body["stored_path"].startswith("bills/eating-out/bangalore/")
        async with session_factory() as session:
            row = (
                await session.execute(
                    select(Category).where(Category.path == "bills/eating-out")
                )
            ).scalar_one()
        assert row.description == "Dinners and lunches"

    async def test_invalid_answers(self, api_client, session_factory, env) -> None:
        file_id = await self._waiting(session_factory, env)
        assert (
            await api_client.post(f"/api/files/{file_id}/answer", json={"path": "a/b/c/d/e/f"})
        ).status_code == 422
        assert (
            await api_client.post(f"/api/files/{file_id}/answer", json={"path": "  "})
        ).status_code == 422
        assert (
            await api_client.post(f"/api/files/{uuid.uuid4()}/answer", json={"path": "x"})
        ).status_code == 404

        # Answered once → no open question any more.
        await api_client.post(f"/api/files/{file_id}/answer", json={"path": "bills/restaurant"})
        assert (
            await api_client.post(f"/api/files/{file_id}/answer", json={"path": "other"})
        ).status_code == 409

    async def test_answered_file_is_reindexed_under_its_new_path(
        self, api_client, session_factory, env
    ) -> None:
        file_id = await self._waiting(session_factory, env)
        await api_client.post(f"/api/files/{file_id}/answer", json={"path": "restaurant"})
        record = await _get(session_factory, file_id)
        assert record.extracted_data["category_path"] == "restaurant"
        assert await _chunk_count(session_factory, file_id) > 0


@db_only
class TestAcceptSuggestions:
    async def test_accept_all_takes_each_files_suggested_folder(
        self, api_client, session_factory, env
    ) -> None:
        tmp_path, responses = env
        # Low confidence → waiting, suggested bills/restaurant (exists).
        known = await _processed(
            session_factory, tmp_path, responses, _extraction_payload(confidence=0.3)
        )
        # New folder without a caption → waiting, suggested "restaurant".
        new = await _processed(
            session_factory,
            tmp_path,
            responses,
            _extraction_payload(
                category_path="restaurant",
                category_description="Restaurant, café and bar bills",
            ),
            seed=False,
            name="dinner.jpg",
        )
        # An old waiting row without any suggestion is skipped.
        bare = await _processed(
            session_factory,
            tmp_path,
            responses,
            _extraction_payload(confidence=0.3),
            seed=False,
            name="old.jpg",
        )
        async with session_factory() as session:
            record = await session.get(File, uuid.UUID(bare))
            record.category = None
            await session.commit()
        for file_id in (known, new, bare):
            assert (await _get(session_factory, file_id)).status == FileStatus.NEEDS_REVIEW.value

        response = await api_client.post("/api/files/accept-suggestions", json={})
        assert response.status_code == 200
        body = response.json()
        assert body["accepted"] == 2 and body["failed"] == []
        assert body["skipped"] == [bare] and body["created_folders"] == ["restaurant"]

        known_record = await _get(session_factory, known)
        assert known_record.status == FileStatus.DONE.value and known_record.question is None
        assert known_record.stored_path.startswith("bills/restaurant/")
        assert (await _get(session_factory, new)).stored_path.startswith("restaurant/")
        assert (await _get(session_factory, bare)).status == FileStatus.NEEDS_REVIEW.value
        assert "restaurant" in await _paths(session_factory)

    async def test_accept_only_the_given_files(self, api_client, session_factory, env) -> None:
        tmp_path, responses = env
        first = await _processed(
            session_factory, tmp_path, responses, _extraction_payload(confidence=0.3)
        )
        second = await _processed(
            session_factory,
            tmp_path,
            responses,
            _extraction_payload(confidence=0.3),
            seed=False,
            name="lunch.jpg",
        )
        response = await api_client.post(
            "/api/files/accept-suggestions", json={"file_ids": [first]}
        )
        assert response.json()["accepted"] == 1
        assert (await _get(session_factory, first)).status == FileStatus.DONE.value
        assert (await _get(session_factory, second)).status == FileStatus.NEEDS_REVIEW.value


@db_only
class TestPatchCorrections:
    async def test_patch_moves_the_file_and_clears_the_question(
        self, api_client, session_factory, env
    ) -> None:
        tmp_path, responses = env
        file_id = await _processed(
            session_factory, tmp_path, responses, _extraction_payload(confidence=0.3)
        )
        response = await api_client.patch(
            f"/api/files/{file_id}",
            json={"category": "bills/groceries", "location_city": "Delft"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == FileStatus.DONE.value
        assert body["question"] is None
        assert body["stored_path"].startswith("bills/groceries/delft/")

    async def test_patch_with_unknown_category_is_422(
        self, api_client, session_factory, env
    ) -> None:
        tmp_path, responses = env
        file_id = await _processed(session_factory, tmp_path, responses, _extraction_payload())
        response = await api_client.patch(f"/api/files/{file_id}", json={"category": "nope"})
        assert response.status_code == 422


async def _captioned(session_factory, tmp_path, responses, payload: dict, caption: str) -> str:
    """Run the pipeline on an inbox image that carries the user's note."""
    await _seed_tree(session_factory)
    file_id = await _pending_image(session_factory, tmp_path)
    async with session_factory() as session:
        record = await session.get(File, uuid.UUID(file_id))
        record.caption = caption
        await session.commit()
    responses.append(payload)
    await ingest._run_pipeline(session_factory, file_id)
    return file_id


@db_only
class TestCaptions:
    """A note like "work dinner" steers (and may create) the folder."""

    async def test_note_files_into_new_nested_folders_without_asking(
        self, session_factory, env
    ) -> None:
        tmp_path, responses = env
        file_id = await _captioned(
            session_factory,
            tmp_path,
            responses,
            _extraction_payload(
                category_path="bills/work/restaurant",
                confidence=0.9,
                category_description="Restaurant bills for work",
                options=[
                    {
                        "path": "bills/work/restaurant",
                        "is_new": True,
                        "description": "Restaurant bills for work",
                        "parent_description": "Work-related bills",
                    }
                ],
            ),
            caption="work dinner",
        )

        record = await _get(session_factory, file_id)
        assert record.status == FileStatus.DONE.value
        assert record.caption == "work dinner"
        assert record.category == "bills/work/restaurant"
        # bills keeps its city level below the deepest folder.
        assert record.stored_path == (
            "bills/work/restaurant/bangalore/2015-06-06_the-local-diners_3280.00.jpg"
        )
        assert (tmp_path / record.stored_path).exists()
        assert {"bills/work", "bills/work/restaurant"} <= set(await _paths(session_factory))
        async with session_factory() as session:
            rows = {
                c.path: c.description
                for c in (await session.execute(select(Category))).scalars()
            }
        assert rows["bills/work"] == "Work-related bills"
        assert rows["bills/work/restaurant"] == "Restaurant bills for work"
        # The note is searchable too.
        async with session_factory() as session:
            chunk = (
                await session.execute(
                    select(FileChunk.content).where(FileChunk.file_id == uuid.UUID(file_id))
                )
            ).scalars().first()
        assert chunk.startswith("Note: work dinner")

    async def test_note_reaches_the_model(self, session_factory, env, monkeypatch) -> None:
        tmp_path, responses = env
        seen: list = []
        original = ingest._build_classify_messages

        def spy(*args):
            messages = original(*args)
            seen.append(messages)
            return messages

        monkeypatch.setattr(ingest, "_build_classify_messages", spy)
        await _captioned(
            session_factory, tmp_path, responses, _extraction_payload(), caption="work dinner"
        )
        text = seen[0][1]["content"][0]["text"]
        assert text.startswith('Note from the user about this file: "work dinner"')

    async def test_ambiguous_note_still_asks(self, session_factory, env) -> None:
        tmp_path, responses = env
        file_id = await _captioned(
            session_factory,
            tmp_path,
            responses,
            _extraction_payload(
                category_path="bills/work/restaurant",
                category_description="Work dinners",
                question="Is this a work dinner or a team outing?",
                options=[
                    {"path": "bills/work/restaurant", "is_new": True, "description": "Work"},
                    {"path": "bills/work/team-outings", "is_new": True, "description": "Outings"},
                ],
            ),
            caption="work",
        )
        record = await _get(session_factory, file_id)
        assert record.status == FileStatus.NEEDS_REVIEW.value
        assert record.stored_path == "_inbox/bill.jpg"
        assert "bills/work" not in await _paths(session_factory)

    async def test_upload_stores_the_caption(self, api_client, session_factory, env) -> None:
        response = await api_client.post(
            "/api/files",
            files=[("files", ("dinner.jpg", _jpeg_bytes(), "image/jpeg"))],
            data={"caption": "  work   dinner  "},
        )
        assert response.status_code == 201, response.text
        (result,) = response.json()
        assert result["file"]["caption"] == "work dinner"
        assert (await _get(session_factory, result["id"])).caption == "work dinner"

        plain = await api_client.post(
            "/api/files", files=[("files", ("plain.txt", b"hello", "text/plain"))]
        )
        assert plain.json()[0]["file"]["caption"] is None

    async def test_reprocess_sets_and_clears_the_caption(
        self, api_client, session_factory, env
    ) -> None:
        tmp_path, _ = env
        await _seed_tree(session_factory)
        file_id = await _pending_image(session_factory, tmp_path)

        response = await api_client.post(
            f"/api/files/{file_id}/reprocess", json={"caption": "holiday Portugal"}
        )
        assert response.status_code == 200, response.text
        assert response.json()["caption"] == "holiday Portugal"

        # Without a body the note is kept ...
        response = await api_client.post(f"/api/files/{file_id}/reprocess")
        assert response.json()["caption"] == "holiday Portugal"
        # ... and an empty one clears it.
        response = await api_client.post(f"/api/files/{file_id}/reprocess", json={"caption": ""})
        assert response.json()["caption"] is None
