"""File naming, slugification and safe moves under STORAGE_ROOT."""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

# Fallbacks used when a field is missing from the extraction.
UNKNOWN_CITY_DIR = "unknown-location"
UNKNOWN_DATE_STEM = "unknown-date"
UNKNOWN_MERCHANT_STEM = "unknown"


def slugify(value: str | None) -> str:
    """Turn a name into a lowercase ascii slug (Dutch accents included).

    ``"De Gouden Leeuw"`` → ``"de-gouden-leeuw"``, ``"Café Zürich"`` →
    ``"cafe-zurich"``. Returns an empty string for empty/ascii-less input.
    """
    if not value:
        return ""
    # NFKD splits accented characters into base + combining marks, which
    # the ascii encode below then drops (é → e, ü → u).
    text = unicodedata.normalize("NFKD", value)
    text = text.encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^a-z0-9]+", "-", text.lower())
    return text.strip("-")


def format_amount(amount: Decimal | float | int | None) -> str | None:
    """Format a total for a filename, e.g. ``47.5`` → ``"47.50"``."""
    if amount is None:
        return None
    try:
        return f"{Decimal(str(amount)):.2f}"
    except (InvalidOperation, ValueError):
        return None


def build_file_stem(
    document_date: date | None,
    merchant: str | None,
    total_amount: Decimal | float | None,
) -> str:
    """Build the ``<date>_<merchant>_<total>`` stem of a filed filename.

    Missing pieces degrade gracefully: ``unknown-date`` and ``unknown``
    placeholders are used, and the total segment is omitted entirely when
    there is no amount.
    """
    parts = [document_date.isoformat() if document_date else UNKNOWN_DATE_STEM]
    parts.append(slugify(merchant) or UNKNOWN_MERCHANT_STEM)
    if (amount := format_amount(total_amount)) is not None:
        parts.append(amount)
    return "_".join(parts)


def build_target_dir(storage_root: Path, category: str, city: str | None) -> Path:
    """The ``STORAGE_ROOT/<category>/<city>/`` directory for a file."""
    city_dir = slugify(city) or UNKNOWN_CITY_DIR
    return storage_root / category / city_dir


def unique_path(directory: Path, stem: str, suffix: str) -> Path:
    """A path in ``directory`` that does not exist yet.

    Appends ``-2``, ``-3``, ... before the suffix on collisions.
    """
    candidate = directory / f"{stem}{suffix}"
    counter = 2
    while candidate.exists():
        candidate = directory / f"{stem}-{counter}{suffix}"
        counter += 1
    return candidate


def atomic_move(source: Path, destination: Path) -> Path:
    """Move ``source`` to ``destination`` (creating parent dirs).

    Uses ``os.replace``, which is atomic within a filesystem — STORAGE_ROOT
    is a single tree, so the inbox move never crosses filesystems. Returns
    the destination path.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    source.replace(destination)
    return destination