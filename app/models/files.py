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
    Boolean,
    Computed,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Integer,
    Numeric,
    String,
    Text,
    false,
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
    """A node in the category tree (up to 5 levels) the classifier files into.

    Top-level categories (``parent_id`` is null) come from the
    ``CATEGORIES`` setting plus whatever the user creates; each may have
    subcategories one level down. ``path`` is the denormalised
    ``<category>`` or ``<category>/<subcategory>`` string that
    ``files.category`` stores and the folder layout on disk follows; the
    category service keeps it in step on rename/move.

    ``use_location`` only matters on top-level nodes: when set, files are
    stored under an extra ``<city>`` directory below the (sub)category.
    """

    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    parent_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("categories.id", ondelete="RESTRICT"), index=True
    )
    name: Mapped[str] = mapped_column(String(64))
    # "bills" or "bills/restaurant": what files.category stores.
    path: Mapped[str] = mapped_column(String(330), unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    use_location: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )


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

    # Category path: "bills" or "bills/restaurant" (see Category.path).
    category: Mapped[str | None] = mapped_column(String(330), index=True)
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
    # The user's own note on the upload ("work dinner"): the strongest
    # classification hint, and part of the searchable text.
    caption: Mapped[str | None] = mapped_column(Text)
    # Open classifier question for needs_review files ("Put it in
    # bills/restaurant, or a new top-level folder restaurant?") and its
    # options: [{"path", "is_new", "description", "parent_description"}].
    question: Mapped[str | None] = mapped_column(Text)
    options: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)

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