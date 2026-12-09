"""DB-backed tests for the dynamic category flow.

Covers the ``categories`` table and its endpoints (list, rename, delete)
plus the classifier's reuse-or-propose behaviour end to end: a proposed
category lands on a ``needs_review`` file that stays in ``_inbox``, and
PATCH /api/files/{id} either approves it (the category joins the table
and the file is filed under it) or drops it in favour of an existing
category.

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
from tests.test_db_ingest import _db_reachable, api_client, session_factory  # noqa: E402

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
        "category": "bills",
        "confidence": 0.9,
        "category_description": None,
        "merchant": "Delicious",
        "city": None,
        "address": None,
        "document_date": None,
        "total_amount": 3.58,
        "currency": "EUR",
        "line_items": [{"name": "Melk", "qty": 2, "price": 1.79}],
        "vat": None,
        "payment_method": None,
        "summary": "Small shop receipt.",
        "tags": [],
        "language": "nl",
        "transcription": "Delicious\nMelk 2 1.79 3.58\nTotaal 3.58",
    }
    payload.update(overrides)
    return payload


def _needs_review_file(**overrides) -> File:
    """A needs_review file carrying a classifier category proposal."""
    data = {
        "original_filename": "invite.jpg",
        "stored_path": "_inbox/invite.jpg",
        "mime_type": "image/jpeg",
        "size": 1234,
        "sha256": uuid.uuid4().hex,
        "status": FileStatus.NEEDS_REVIEW.value,
        "category": "wedding-invites",
        "extracted_text": "You are invited. Mojito on the terrace.",
        "extracted_data": {
            "category": "wedding-invites",
            "category_description": "Wedding invitations and cards",
            "confidence": 0.72,
            "summary": "Wedding invitation.",
            "tags": [],
            "transcription": "You are invited. Mojito on the terrace.",
        },
        "tags": [],
    }
    data.update(overrides)
    return File(**data)


class _FakeEmbedder:
    """Zero-vector embedder so tests never load the 2 GB real model."""

    def embed_passages(self, texts):
        return [[0.0] * EMBEDDING_DIMENSION for _ in texts]

    def embed_query(self, text):
        return [0.0] * EMBEDDING_DIMENSION


@pytest.fixture
def patch_env(session_factory, monkeypatch):
    """Point the PATCH route's re-index at the test DB and stub embeddings.

    ``PATCH /api/files/{id}`` re-indexes through the module-level
    ``async_session_factory`` imported in the route module, which is not
    the request-scoped ``get_db`` dependency — it must be redirected or
    the route would touch the dev database and the real embedder.
    """
    import app.api.routes.files as files_route

    monkeypatch.setattr(files_route, "async_session_factory", session_factory)
    monkeypatch.setattr(embeddings, "_embedder", _FakeEmbedder())
    yield


@db_only
class TestCategoryEndpoints:
    async def test_list_returns_categories_with_descriptions(
        self, api_client, session_factory
    ) -> None:
        async with session_factory() as session:
            session.add(Category(name="manuals", description="Product manuals"))
            session.add(Category(name="bills", description="Restaurant bills"))
            await session.commit()

        response = await api_client.get("/api/categories")
        assert response.status_code == 200
        # Ordered by name.
        assert response.json() == [
            {"name": "bills", "description": "Restaurant bills"},
            {"name": "manuals", "description": "Product manuals"},
        ]

    async def test_patch_description(self, api_client, session_factory) -> None:
        async with session_factory() as session:
            session.add(Category(name="bills", description="old"))
            await session.commit()

        response = await api_client.patch("/api/categories/bills", json={"description": "new"})
        assert response.status_code == 200
        assert response.json() == {"name": "bills", "description": "new"}

    async def test_patch_empty_body_is_422(self, api_client) -> None:
        assert (await api_client.patch("/api/categories/bills", json={})).status_code == 422

    async def test_patch_rename_moves_files(
        self, api_client, session_factory, tmp_path
    ) -> None:
        # A real file on disk under the temporary storage root.
        source = tmp_path / "_inbox" / "invite.jpg"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"jpeg")

        async with session_factory() as session:
            session.add(Category(name="wedding-invites", description="invites"))
            session.add(
                _needs_review_file(status=FileStatus.DONE.value, location_city="amsterdam")
            )
            await session.commit()

        response = await api_client.patch(
            "/api/categories/wedding-invites", json={"name": "cards"}
        )
        assert response.status_code == 200
        assert response.json() == {"name": "cards", "description": "invites"}

        # The file moved on disk (into the city subdirectory) and its
        # record follows.
        assert not source.exists()
        assert (tmp_path / "cards" / "amsterdam" / "invite.jpg").exists()
        async with session_factory() as session:
            record = (await session.execute(select(File))).scalar_one()
            assert record.category == "cards"
            assert record.stored_path == "cards/amsterdam/invite.jpg"
            assert record.extracted_data["category"] == "cards"

    async def test_patch_rename_to_existing_name_is_409(
        self, api_client, session_factory
    ) -> None:
        async with session_factory() as session:
            session.add(Category(name="bills", description="bills"))
            session.add(Category(name="cards", description="cards"))
            await session.commit()

        response = await api_client.patch("/api/categories/bills", json={"name": "cards"})
        assert response.status_code == 409

    async def test_delete_unknown_is_404(self, api_client) -> None:
        assert (await api_client.delete("/api/categories/nope")).status_code == 404

    async def test_delete_in_use_is_409(self, api_client, session_factory) -> None:
        async with session_factory() as session:
            session.add(Category(name="bills", description="bills"))
            session.add(_needs_review_file(category="bills"))
            await session.commit()

        assert (await api_client.delete("/api/categories/bills")).status_code == 409

    async def test_delete_unused_is_204(self, api_client, session_factory) -> None:
        async with session_factory() as session:
            session.add(Category(name="bills", description="bills"))
            await session.commit()

        assert (await api_client.delete("/api/categories/bills")).status_code == 204
        async with session_factory() as session:
            assert (await session.execute(select(Category))).scalars().all() == []


@db_only
class TestProposalApproval:
    """PATCH /api/files/{id} resolves a classifier category proposal."""

    async def test_bare_patch_approves_the_proposal(
        self, api_client, session_factory, patch_env
    ) -> None:
        async with session_factory() as session:
            record = _needs_review_file()
            session.add(record)
            await session.commit()
            file_id = str(record.id)

        response = await api_client.patch(f"/api/files/{file_id}", json={})
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == FileStatus.DONE.value
        assert body["category"] == "wedding-invites"

        # The proposal joined the categories table with its description ...
        async with session_factory() as session:
            row = (
                await session.execute(
                    select(Category).where(Category.name == "wedding-invites")
                )
            ).scalar_one()
            assert row.description == "Wedding invitations and cards"
            # ... and the file was re-indexed (searchable after review).
            chunks = (
                await session.execute(
                    select(FileChunk).where(FileChunk.file_id == uuid.UUID(file_id))
                )
            ).scalars().all()
            assert chunks

    async def test_patch_with_same_name_approves(
        self, api_client, session_factory, patch_env
    ) -> None:
        async with session_factory() as session:
            record = _needs_review_file()
            session.add(record)
            await session.commit()
            file_id = str(record.id)

        response = await api_client.patch(
            f"/api/files/{file_id}", json={"category": "wedding-invites"}
        )
        assert response.status_code == 200
        async with session_factory() as session:
            names = (await session.execute(select(Category.name))).scalars().all()
            assert names == ["wedding-invites"]

    async def test_patch_with_existing_category_drops_proposal(
        self, api_client, session_factory, patch_env
    ) -> None:
        async with session_factory() as session:
            session.add(Category(name="bills", description="bills"))
            record = _needs_review_file()
            session.add(record)
            await session.commit()
            file_id = str(record.id)

        response = await api_client.patch(
            f"/api/files/{file_id}", json={"category": "bills"}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == FileStatus.DONE.value
        assert body["category"] == "bills"

        # The proposal was dropped: only the existing category remains.
        async with session_factory() as session:
            names = (await session.execute(select(Category.name))).scalars().all()
            assert names == ["bills"]

    async def test_patch_with_unknown_category_is_422(
        self, api_client, session_factory, patch_env
    ) -> None:
        async with session_factory() as session:
            record = _needs_review_file()
            session.add(record)
            await session.commit()
            file_id = str(record.id)

        response = await api_client.patch(f"/api/files/{file_id}", json={"category": "nope"})
        assert response.status_code == 422


def _scripted_chat(responses: list[dict]):
    """A ``chat_completion`` stand-in returning scripted JSON payloads."""

    async def fake_chat(messages, *, model, response_format=None):
        return json.dumps(responses.pop(0))

    return fake_chat


@db_only
class TestPipelineCategories:
    """``_run_pipeline`` end to end: the classifier reuses or proposes
    categories, proposals stay in ``_inbox`` as ``needs_review``, and an
    image's verbatim transcription becomes its searchable
    ``extracted_text`` (images have no text layer)."""

    @pytest.fixture
    def pipeline_env(self, tmp_path, monkeypatch):
        monkeypatch.setattr(get_settings(), "storage_root", str(tmp_path))
        monkeypatch.setattr(get_settings(), "llm_vision_enabled", True)
        monkeypatch.setattr(embeddings, "_embedder", _FakeEmbedder())
        responses: list[dict] = []
        monkeypatch.setattr(ingest, "chat_completion", _scripted_chat(responses))
        return tmp_path, responses

    async def _pending_image_file(self, session_factory, tmp_path) -> str:
        source = tmp_path / "_inbox" / "bill.jpg"
        source.parent.mkdir(parents=True)
        source.write_bytes(_jpeg_bytes())
        async with session_factory() as session:
            record = File(
                original_filename="bill.jpg",
                stored_path="_inbox/bill.jpg",
                mime_type="image/jpeg",
                size=source.stat().st_size,
                sha256=uuid.uuid4().hex,
                status=FileStatus.PENDING.value,
                tags=[],
            )
            session.add(record)
            await session.commit()
            return str(record.id)

    async def test_proposed_category_lands_as_needs_review_with_transcription(
        self, session_factory, pipeline_env
    ) -> None:
        tmp_path, responses = pipeline_env
        responses.append(
            _extraction_payload(
                category="wedding-invites",
                category_description="Wedding invitations and cards",
            )
        )
        file_id = await self._pending_image_file(session_factory, tmp_path)
        async with session_factory() as session:
            session.add(Category(name="bills", description="bills"))
            await session.commit()

        await ingest._run_pipeline(session_factory, file_id)

        async with session_factory() as session:
            record = (await session.execute(select(File))).scalar_one()
            # The proposal is kept on the file, but it waits for review.
            assert record.category == "wedding-invites"
            assert record.status == FileStatus.NEEDS_REVIEW.value
            # It stays in _inbox ...
            assert record.stored_path == "_inbox/bill.jpg"
            # ... and the image's searchable text IS the transcription.
            assert "Totaal 3.58" in (record.extracted_text or "")
            # The proposal is NOT in the categories table (yet).
            names = (await session.execute(select(Category.name))).scalars().all()
            assert names == ["bills"]

    async def test_reused_category_is_filed_away(
        self, session_factory, pipeline_env
    ) -> None:
        tmp_path, responses = pipeline_env
        responses.append(_extraction_payload(category="bills"))
        file_id = await self._pending_image_file(session_factory, tmp_path)
        async with session_factory() as session:
            session.add(Category(name="bills", description="bills"))
            await session.commit()

        await ingest._run_pipeline(session_factory, file_id)

        async with session_factory() as session:
            record = (await session.execute(select(File))).scalar_one()
            assert record.category == "bills"
            assert record.status == FileStatus.DONE.value
            # Filed out of _inbox into the category directory ...
            assert record.stored_path.startswith("bills/")
            assert not (tmp_path / "_inbox" / "bill.jpg").exists()
            assert (tmp_path / record.stored_path).exists()
            # ... and the transcription is the searchable text.
            assert "Totaal 3.58" in (record.extracted_text or "")