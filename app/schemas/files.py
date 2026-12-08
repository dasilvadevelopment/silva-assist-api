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