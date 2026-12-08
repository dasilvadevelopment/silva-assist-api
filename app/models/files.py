"""SQLAlchemy 2.0 models for uploaded files and their search chunks."""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Computed,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# Fixed embedding dimension for intfloat/multilingual-e5-large. The startup
# check in app.services.embeddings fails loudly if the model disagrees.
EMBEDDING_DIMENSION = 1024


class Base(DeclarativeBase):
    """Declarative base for all models."""


class Category(Base):
    """A document category the classifier may assign.

    Seeded from the ``CATEGORIES`` setting at startup; the user can add,
    rename and remove categories through ``/api/categories``.
    """

    __tablename__ = "categories"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    description: Mapped[str] = mapped_column(Text, default="")


class FileStatus(str, enum.Enum):
    """Lifecycle of an ingested file."""

    PENDING = "pending"
    PROCESSING = "processing"
    DONE = "done"
    FAILED = "failed"
    NEEDS_REVIEW = "needs_review"


class File(Base):
    """An uploaded document or photo and everything extracted from it."""

    __tablename__ = "files"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    original_filename: Mapped[str] = mapped_column(String(512))
    # Path relative to STORAGE_ROOT (e.g. "bills/Amsterdam/2026-12-05_x.jpg").
    stored_path: Mapped[str] = mapped_column(String(1024))
    mime_type: Mapped[str] = mapped_column(String(128))
    size: Mapped[int] = mapped_column(BigInteger)
    # Unique hash of the stored bytes, used for deduplication.
    sha256: Mapped[str] = mapped_column(String(64), unique=True, index=True)

    category: Mapped[str | None] = mapped_column(String(64), index=True)
    location_city: Mapped[str | None] = mapped_column(String(128), index=True)
    merchant: Mapped[str | None] = mapped_column(String(256))
    document_date: Mapped[date | None] = mapped_column(Date, index=True)
    total_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str | None] = mapped_column(String(8))

    extracted_text: Mapped[str | None] = mapped_column(Text)
    # Full structured extraction from the LLM (line items, VAT, ...).
    extracted_data: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    summary: Mapped[str | None] = mapped_column(Text)
    tags: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)

    status: Mapped[str] = mapped_column(
        String(16), default=FileStatus.PENDING.value, index=True
    )
    error: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(Float)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    chunks: Mapped[list[FileChunk]] = relationship(
        cascade="all, delete-orphan", passive_deletes=True
    )


class FileChunk(Base):
    """A searchable chunk of a file, with its embedding and tsvector."""

    __tablename__ = "file_chunks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    file_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("files.id", ondelete="CASCADE"),
        index=True,
    )
    chunk_index: Mapped[int] = mapped_column(Integer)
    content: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float]] = mapped_column(Vector(EMBEDDING_DIMENSION))
    # Generated column for full-text search; the 'simple' config works for
    # both Dutch and English without stemming dictionaries.
    search_vector: Mapped[str] = mapped_column(
        TSVECTOR,
        Computed("to_tsvector('simple', content)", persisted=True),
    )