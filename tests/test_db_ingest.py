"""DB-backed tests for startup recovery and upload dedupe.

These run against the compose Postgres (``docker compose up -d db``).
When the database is unreachable the tests are skipped with a clear
message instead of failing.
"""

from __future__ import annotations

import socket
import uuid
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import url as urlmake
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.database import get_db
from app.main import app
from app.models.files import Base, File, FileStatus
from app.services import ingest

DATABASE_URL = get_settings().database_url

# Tests run against a *separate* database (silva_test) on the same compose
# Postgres — never the dev database from DATABASE_URL, whose real data the
# fixtures would otherwise truncate. silva_test is created automatically on
# first use (see _ensure_test_database).
TEST_DATABASE = "silva_test"


def _database_url(database: str) -> str:
    """DATABASE_URL pointed at ``database`` (same host and credentials)."""
    parsed = urlmake.make_url(DATABASE_URL)
    # SQLAlchemy 2.x: URL objects are immutable; set() returns a copy.
    return parsed.set(database=database).render_as_string(hide_password=False)


async def _ensure_test_database() -> None:
    """Create the ``silva_test`` database on the server, if missing.

    Connects to the configured database with AUTOCOMMIT isolation —
    ``CREATE DATABASE`` cannot run inside a transaction — but never reads
    or writes any of its data.
    """
    engine = create_async_engine(DATABASE_URL, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            exists = (
                await conn.execute(
                    text("SELECT 1 FROM pg_database WHERE datname = :name"),
                    {"name": TEST_DATABASE},
                )
            ).scalar()
            if not exists:
                await conn.execute(text(f'CREATE DATABASE "{TEST_DATABASE}"'))
    finally:
        await engine.dispose()


def _db_host_port() -> tuple[str, int]:
    """Parse host/port out of the asyncpg-style DATABASE_URL."""
    # postgresql+asyncpg://user:pass@host:5432/dbname
    rest = DATABASE_URL.split("://", 1)[-1]
    hostpart = rest.rsplit("@", 1)[-1]
    host, _, _ = hostpart.partition("/")
    host, colon, port = host.partition(":")
    return host or "localhost", int(port) if colon and port else 5432


def _db_reachable() -> bool:
    host, port = _db_host_port()
    try:
        with socket.create_connection((host, port), timeout=1.5):
            return True
    except OSError:
        return False


if not _db_reachable():
    # Make the skip visible even without `pytest -rs`.
    host, port = _db_host_port()
    print(
        f"\n[skip] PostgreSQL not reachable at {host}:{port}. "
        "DB-backed tests (startup recovery, upload dedupe) are skipped. "
        "Start it with 'docker compose up -d db' and run "
        "'alembic upgrade head', then re-run pytest.\n"
    )

pytestmark = pytest.mark.skipif(
    not _db_reachable(),
    reason=(
        f"PostgreSQL not reachable at {_db_host_port()[0]}:{_db_host_port()[1]} — "
        "start it with 'docker compose up -d db' and run 'alembic upgrade head'"
    ),
)


@pytest.fixture
async def session_factory():
    """Fresh engine + schema on the *test* database for one test.

    Runs against ``silva_test`` (created on demand) — never the dev
    database — and drops the schema afterwards so every test starts
    with empty tables.
    """
    await _ensure_test_database()
    engine = create_async_engine(_database_url(TEST_DATABASE))
    async with engine.begin() as conn:
        # The vector extension is needed for the embedding column; the
        # compose user is a superuser so this is allowed.
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, expire_on_commit=False)
    ingest.queue.reset()
    try:
        yield factory
    finally:
        ingest.queue.reset()
        # silva_test only ever holds test data: drop the tables this
        # fixture created so the next test starts clean.
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


@pytest.fixture
async def api_client(session_factory, tmp_path, monkeypatch):
    """Async client talking to the real app, with the DB and storage
    pointed at the test database and a temporary storage root."""
    settings = get_settings()
    monkeypatch.setattr(settings, "storage_root", str(tmp_path))

    async def override_get_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    ingest.queue.reset()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()
    ingest.queue.reset()


class TestRecoverPending:
    """Startup recovery: the in-memory queue is re-populated from the DB."""

    async def test_reenqueues_pending_and_processing_oldest_first(
        self, session_factory
    ) -> None:
        """Files left pending or processing by an earlier run are reset to
        pending and re-enqueued oldest first; done/failed files are left
        alone."""
        ids: dict[str, str] = {}
        async with session_factory() as session:
            for name, status, day in [
                ("done", FileStatus.DONE.value, 1),
                ("failed", FileStatus.FAILED.value, 2),
                ("processing", FileStatus.PROCESSING.value, 3),
                ("pending_old", FileStatus.PENDING.value, 4),
                ("pending_new", FileStatus.PENDING.value, 5),
            ]:
                record = File(
                    id=uuid.uuid4(),
                    original_filename=f"{name}.jpg",
                    stored_path=f"_inbox/{name}.jpg",
                    mime_type="image/jpeg",
                    size=1,
                    sha256=uuid.uuid4().hex,
                    status=status,
                    error="boom" if status == FileStatus.FAILED.value else None,
                    created_at=datetime(2026, 1, day, tzinfo=timezone.utc),
                    updated_at=datetime(2026, 1, day, tzinfo=timezone.utc),
                    tags=[],
                )
                session.add(record)
                ids[name] = str(record.id)
            await session.commit()

        recovered = await ingest.recover_pending(session_factory)

        # Only the three unfinished files are recovered.
        assert recovered == 3

        async with session_factory() as session:
            rows = (await session.execute(select(File))).scalars().all()
            by_id = {str(row.id): row for row in rows}
            for name in ("processing", "pending_old", "pending_new"):
                assert by_id[ids[name]].status == FileStatus.PENDING.value
            # The failed record keeps its status and error.
            assert by_id[ids["failed"]].status == FileStatus.FAILED.value
            assert by_id[ids["done"]].status == FileStatus.DONE.value

        # Re-enqueued oldest first (processing was created before the
        # pending ones).
        enqueued = list(ingest.queue._queue._queue)
        assert enqueued == [ids["processing"], ids["pending_old"], ids["pending_new"]]

    async def test_nothing_to_recover(self, session_factory) -> None:
        assert await ingest.recover_pending(session_factory) == 0


class TestUploadDedupe:
    """Dedupe on sha256 through the real upload endpoint."""

    async def test_duplicate_upload_returns_existing(
        self, api_client, session_factory
    ) -> None:
        data = b"identical bytes"
        first = await api_client.post(
            "/api/files", files=[("files", ("bill.jpg", data, "image/jpeg"))]
        )
        assert first.status_code == 201
        first_body = first.json()[0]
        assert first_body["created"] is True
        assert first_body["status"] == FileStatus.PENDING.value

        second = await api_client.post(
            "/api/files", files=[("files", ("copy.jpg", data, "image/jpeg"))]
        )
        assert second.status_code == 201
        second_body = second.json()[0]
        # Same record returned, not stored again.
        assert second_body["created"] is False
        assert second_body["id"] == first_body["id"]

    async def test_failed_file_is_reset_and_requeued_on_reupload(
        self, api_client, session_factory
    ) -> None:
        data = b"failed bytes"
        first = await api_client.post(
            "/api/files", files=[("files", ("bill.jpg", data, "image/jpeg"))]
        )
        file_id = first.json()[0]["id"]

        # Simulate a failed pipeline run for this file.
        async with session_factory() as session:
            record = await session.get(File, uuid.UUID(file_id))
            record.status = FileStatus.FAILED.value
            record.error = "LLM exploded"
            await session.commit()

        second = await api_client.post(
            "/api/files", files=[("files", ("again.jpg", data, "image/jpeg"))]
        )
        assert second.status_code == 201
        body = second.json()[0]
        # Same row re-used, reset to pending, error cleared, re-queued.
        assert body["created"] is False
        assert body["id"] == file_id
        assert body["status"] == FileStatus.PENDING.value

        async with session_factory() as session:
            record = await session.get(File, uuid.UUID(file_id))
            assert record.status == FileStatus.PENDING.value
            assert record.error is None

        assert str(ingest.queue._queue._queue[-1]) == file_id

    async def test_unsupported_type_is_415(self, api_client) -> None:
        response = await api_client.post(
            "/api/files",
            files=[("files", ("virus.exe", b"MZ", "application/x-msdownload"))],
        )
        assert response.status_code == 415

    async def test_oversized_upload_is_413(self, api_client, monkeypatch) -> None:
        monkeypatch.setattr(get_settings(), "max_upload_mb", 0)
        response = await api_client.post(
            "/api/files", files=[("files", ("big.jpg", b"x" * 10, "image/jpeg"))]
        )
        assert response.status_code == 413