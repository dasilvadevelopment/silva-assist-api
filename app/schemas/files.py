"""Pydantic schemas for the file ingestion and search endpoints."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.models.files import FileStatus

FileStatusLiteral = Literal["pending", "processing", "done", "failed", "needs_review"]


class FileOut(BaseModel):
    """A file record as returned by the API."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    original_filename: str
    stored_path: str
    mime_type: str
    size: int
    sha256: str
    category: str | None = None
    location_city: str | None = None
    merchant: str | None = None
    document_date: date | None = None
    total_amount: Decimal | None = None
    currency: str | None = None
    extracted_text: str | None = None
    extracted_data: dict | None = None
    summary: str | None = None
    tags: list[str] = Field(default_factory=list)
    status: str
    error: str | None = None
    confidence: float | None = None
    created_at: datetime
    updated_at: datetime


class FilePatch(BaseModel):
    """Fields the user may correct on a file (PATCH /api/files/{id})."""

    category: str | None = None
    location_city: str | None = None
    merchant: str | None = None
    document_date: date | None = None


class CategoryOut(BaseModel):
    """A category as returned by GET /api/categories."""

    name: str
    description: str


class CategoryPatch(BaseModel):
    """Body of PATCH /api/categories/{name}: rename and/or re-describe."""

    name: str | None = Field(None, description="New name (lowercase, plural)")
    description: str | None = None


class FacetBucket(BaseModel):
    """One value of a facet, with a count."""

    value: str
    count: int


class FileFacets(BaseModel):
    """Facets for the UI filters."""

    categories: list[FacetBucket]
    cities: list[FacetBucket]


class FileList(BaseModel):
    """Paginated list of files."""

    items: list[FileOut]
    total: int
    limit: int
    offset: int


class ExtractionResult(BaseModel):
    """Structured extraction from one document, validated from the LLM."""

    category: str
    confidence: float = Field(ge=0.0, le=1.0)
    # One-line description, only used when the model proposes a *new*
    # category (i.e. one that is not in the categories table yet).
    category_description: str | None = None
    merchant: str | None = None
    city: str | None = None
    address: str | None = None
    document_date: date | None = None
    total_amount: Decimal | None = None
    currency: str | None = None
    line_items: list[dict] = Field(default_factory=list)
    vat: Decimal | None = None
    payment_method: str | None = None
    summary: str | None = None
    # Full verbatim text of the document (vision/OCR). Required: the JSON
    # schema sent to the LLM lists it among the required fields, so images
    # end up with a non-empty extracted_text and full-text search covers
    # the line items.
    transcription: str = Field(
        description="Full verbatim text of the document, exactly as printed"
    )
    tags: list[str] = Field(default_factory=list)
    language: str | None = None


class UploadResult(BaseModel):
    """Response of POST /api/files for a single file.

    ``created`` is false when an identical file (same sha256) already
    existed and was returned instead of re-stored.
    """

    id: uuid.UUID
    status: FileStatusLiteral
    created: bool
    file: FileOut


class FileFilter(BaseModel):
    """Optional filters shared by search, stats and the RAG chat."""

    category: str | None = None
    city: str | None = None
    date_from: date | None = Field(None, alias="from")
    date_to: date | None = Field(None, alias="to")

    model_config = ConfigDict(populate_by_name=True)


class SearchHit(BaseModel):
    """One grouped search result (best chunk per file)."""

    file_id: uuid.UUID
    filename: str
    category: str | None = None
    city: str | None = None
    document_date: date | None = None
    merchant: str | None = None
    total_amount: Decimal | None = None
    currency: str | None = None
    chunk_index: int | None = None
    snippet: str
    score: float


class SearchResults(BaseModel):
    query: str
    results: list[SearchHit]


class StatsGroup(BaseModel):
    """Count + summed amount for one group value."""

    value: str
    count: int
    total_amount: Decimal | None = None


class FileStats(BaseModel):
    """Aggregates for GET /api/files/stats and the RAG context."""

    overall_count: int
    overall_total: Decimal | None = None
    by_category: list[StatsGroup] = Field(default_factory=list)
    by_city: list[StatsGroup] = Field(default_factory=list)
    by_month: list[StatsGroup] = Field(default_factory=list)