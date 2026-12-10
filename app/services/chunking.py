"""Chunking and searchable-text building for the RAG index.

The embedding model (multilingual-e5-large) truncates its input at 512
tokens, so chunks are kept to ~350 words with ~50 words of overlap.
Word-based sizing is model-agnostic and safe against token overflow.
"""

from __future__ import annotations

import re

from app.schemas.files import ExtractionResult

# ~350 words per chunk, 50 words of overlap.
CHUNK_WORDS = 350
CHUNK_OVERLAP_WORDS = 50


def build_searchable_text(
    extraction: ExtractionResult, extracted_text: str, caption: str | None = None
) -> str:
    """Build one searchable text per file for the RAG index.

    Combines the user's note, the structured fields (summary, merchant,
    city, date, amount, tags) and the extracted document text.
    """
    parts: list[str] = []
    if caption and caption.strip():
        parts.append(f"Note: {caption.strip()}")
    if extraction.summary:
        parts.append(extraction.summary)
    if extraction.merchant:
        parts.append(f"Merchant: {extraction.merchant}")
    if extraction.city:
        parts.append(f"City: {extraction.city}")
    if extraction.document_date:
        parts.append(f"Date: {extraction.document_date.isoformat()}")
    if extraction.total_amount is not None:
        parts.append(f"Total: {extraction.total_amount} {extraction.currency or ''}".strip())
    if extraction.tags:
        parts.append("Tags: " + ", ".join(extraction.tags))
    if extracted_text.strip():
        parts.append(extracted_text.strip())
    return "\n".join(parts)


def chunk_text(text: str) -> list[str]:
    """Split text into overlapping chunks of ~CHUNK_WORDS words."""
    words = re.split(r"\s+", text.strip())
    words = [w for w in words if w]
    if not words:
        return []
    if len(words) <= CHUNK_WORDS:
        return [" ".join(words)]

    chunks: list[str] = []
    step = CHUNK_WORDS - CHUNK_OVERLAP_WORDS
    for start in range(0, len(words), step):
        chunk = words[start : start + CHUNK_WORDS]
        if not chunk:
            break
        chunks.append(" ".join(chunk))
        if start + CHUNK_WORDS >= len(words):
            break
    return chunks