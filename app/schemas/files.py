"""Pydantic schemas for the file ingestion and search endpoints."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, computed_field

from app.models.files import FileStatus

FileStatusLiteral = Literal["pending", "processing", "done", "failed", "needs_review"]


class CategoryOption(BaseModel):
    """One answer to a classifier question: a category path to file into.

    ``is_new`` is true when the path (or its top-level category) does not
    exist yet; answering with it creates the missing nodes using
    ``description`` (and ``parent_description`` for a new top level).
    """

    path: str
    is_new: bool = False
    description: str | None = None
    parent_description: str | None = None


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
    # The user's note on the upload, e.g. "work dinner".
    caption: str | None = None
    # Open classifier question (needs_review files): one short sentence
    # plus 2–4 concrete options; answered via POST /api/files/{id}/answer.
    question: str | None = None
    options: list[CategoryOption] | None = None
    created_at: datetime
    updated_at: datetime

    @computed_field  # type: ignore[prop-decorator]
    @property
    def content_url(self) -> str:
        """Signed, expiring path to the original bytes (no token needed),
        for image previews and "Open original"."""
        from app.services.auth import content_path

        return content_path(str(self.id))


class FilePatch(BaseModel):
    """Fields the user may correct on a file (PATCH /api/files/{id})."""

    category: str | None = None
    location_city: str | None = None
    merchant: str | None = None
    document_date: date | None = None


class ReprocessRequest(BaseModel):
    """Optional body of POST /api/files/{id}/reprocess.

    ``caption`` sets (or, with ``""``, clears) the user's note before the
    file is classified again, so a note added later re-files it.
    """

    caption: str | None = None


class FileAnswer(BaseModel):
    """Body of POST /api/files/{id}/answer.

    ``path`` is one of the file's options or any custom path the user
    typed (``<category>`` or ``<category>/<subcategory>``). Missing nodes
    are created; ``description`` describes a new custom node (an option's
    own proposed description is used otherwise).
    """

    path: str = Field(description="Chosen category path, e.g. 'bills/restaurant'")
    description: str | None = None


class AcceptSuggestionsIn(BaseModel):
    """Body of POST /api/files/accept-suggestions: which waiting files to
    put in their suggested folder (``None`` = all of them)."""

    file_ids: list[uuid.UUID] | None = None


class AcceptFailure(BaseModel):
    id: uuid.UUID
    error: str


class AcceptSuggestionsResult(BaseModel):
    accepted: int = 0
    #: Waiting files without a suggested folder (left waiting).
    skipped: list[uuid.UUID] = []
    failed: list[AcceptFailure] = []
    created_folders: list[str] = []


class CategoryNode(BaseModel):
    """A node of the category tree (GET /api/categories).

    ``file_count`` counts the files in this node only; ``total_count``
    includes its subcategories.
    """

    name: str
    path: str
    description: str
    use_location: bool
    file_count: int = 0
    total_count: int = 0
    children: list[CategoryNode] = Field(default_factory=list)


class CategoryCreate(BaseModel):
    """Body of POST /api/categories."""

    name: str = Field(description="Name of the new node, e.g. 'restaurant'")
    parent: str | None = Field(None, description="Top-level path to nest under, e.g. 'bills'")
    description: str = ""
    use_location: bool = False


class CategoryPatch(BaseModel):
    """Body of PATCH /api/categories/{path}.

    Any combination: ``name`` renames, ``parent`` moves (``null`` or
    ``""`` = make top-level), ``use_location`` changes the folder layout
    of a top-level category. Files on disk follow every change.
    """

    name: str | None = Field(None, description="New name of this level")
    description: str | None = None
    parent: str | None = Field(None, description="New parent path; null/'' = top-level")
    use_location: bool | None = None


class FolderOut(BaseModel):
    """A folder under STORAGE_ROOT, as the Files tab shows it.

    ``kind`` is ``category``/``subcategory`` (a node of the tree),
    ``city`` (a location level), ``inbox`` (``_inbox``: files waiting
    for input, processing or failed) or ``folder`` (anything else).
    ``label`` is the display name — the original city spelling for
    city folders. ``file_count`` includes everything below it.
    """

    name: str
    path: str
    kind: Literal["category", "subcategory", "city", "inbox", "folder"]
    label: str
    description: str | None = None
    file_count: int


class Breadcrumb(BaseModel):
    name: str
    label: str
    path: str


class BrowseResult(BaseModel):
    """GET /api/files/browse: one folder's subfolders and files."""

    path: str
    breadcrumbs: list[Breadcrumb]
    folders: list[FolderOut]
    files: list[FileOut]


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

    # "<category>" or "<category>/<subcategory>". Extractions stored
    # before the category tree used the key "category"; both are read.
    category_path: str = Field(validation_alias=AliasChoices("category_path", "category"))
    confidence: float = Field(ge=0.0, le=1.0)
    # One-line description of category_path when it is a *new* path.
    category_description: str | None = None
    # A clarifying question for the user when the model is unsure or
    # proposes a new (sub)category, with 2–4 concrete options.
    question: str | None = None
    options: list[CategoryOption] = Field(default_factory=list)
    merchant: str | None = None
    city: str | None = None
    address: str | None = None
    document_date: date | None = None
    total_amount: Decimal | None = None
    currency: str | None = None
    line_items: list[dict] = Field(default_factory=list)
    vat: Decimal | None = None
    payment_method: str | None = None
    # A date the user must act on: "payment", "appointment" or "deadline".
    due_kind: str | None = None
    due_date: date | None = None
    due_time: str | None = None
    due_title: str | None = None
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