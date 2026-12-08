"""Category management: seeding, listing, renaming and deleting.

Categories live in the ``categories`` table (seeded from the
``CATEGORIES`` setting at startup). The classification prompt receives
the current list with descriptions; a proposed new category only
becomes a real one when the user approves the file (PATCH /api/files).
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.files import Category, File
from app.services import storage

logger = logging.getLogger(__name__)

# Descriptions shown to the classifier for the seeded categories.
DEFAULT_CATEGORY_DESCRIPTIONS: dict[str, str] = {
    "bills": "Restaurant/café/bar/food bills and takeaway receipts",
    "receipts": "Shop/store purchase receipts",
    "invoices": "Invoices from companies/services to be paid",
    "documents": "Letters, contracts, official papers",
    "manuals": "Product manuals",
    "photos": "Photos that aren't documents",
    "other": "Everything that doesn't fit the other categories",
}

FALLBACK_DESCRIPTION = "Miscellaneous documents"


class CategoryError(RuntimeError):
    """Raised for invalid category operations (conflicts, bad names)."""


async def ensure_seeded(session) -> None:
    """Insert any category from ``CATEGORIES`` that is not in the table yet.

    Idempotent; runs at startup so a fresh database gets the defaults and
    an existing one picks up newly configured names.
    """
    settings = get_settings()
    known = set((await session.execute(select(Category.name))).scalars().all())
    missing = [name for name in settings.category_list if name not in known]
    if not missing:
        return
    for name in missing:
        session.add(
            Category(
                name=name,
                description=DEFAULT_CATEGORY_DESCRIPTIONS.get(name, FALLBACK_DESCRIPTION),
            )
        )
    await session.commit()
    logger.info("Seeded categories: %s", ", ".join(missing))


async def list_categories(session: AsyncSession) -> list[tuple[str, str]]:
    """All categories as ``(name, description)`` pairs, ordered by name."""
    rows = (
        await session.execute(select(Category.name, Category.description).order_by(Category.name))
    ).all()
    return [(name, description or "") for name, description in rows]


async def category_map(session: AsyncSession) -> dict[str, str]:
    """Category name → description, for the classification prompt."""
    return dict(await list_categories(session))


def _normalize_name(name: str) -> str:
    """Lowercase, hyphenated slug; raises when nothing is left."""
    slug = storage.slugify(name)
    if not slug:
        raise CategoryError(f"Category name {name!r} is empty after normalisation")
    return slug


async def rename_category(
    session: AsyncSession, name: str, new_name: str | None, description: str | None = None
) -> tuple[str, str, int]:
    """Rename and/or re-describe a category; moves its files on disk.

    Returns ``(old_name, new_name, moved_files)``. ``new_name`` equals
    ``name`` when only the description changed.
    """
    row = (
        await session.execute(select(Category).where(Category.name == name))
    ).scalar_one_or_none()
    if row is None:
        raise CategoryError(f"Category {name!r} does not exist")

    moved = 0
    target_name = name
    if new_name is not None and new_name != name:
        target_name = _normalize_name(new_name)
        clash = (
            await session.execute(select(Category).where(Category.name == target_name))
        ).scalar_one_or_none()
        if clash is not None:
            raise CategoryError(f"Category {target_name!r} already exists")

        # Move the files first, then flip the rows and the category name.
        moved = await _move_category_files(session, name, target_name)
        await session.execute(
            update(File).where(File.category == name).values(category=target_name)
        )
        row.name = target_name

    if description is not None:
        row.description = description

    await session.commit()
    logger.info("Renamed category %r → %r (%d files moved)", name, target_name, moved)
    return name, target_name, moved


async def _move_category_files(session: AsyncSession, old_name: str, new_name: str) -> int:
    """Move every file of ``old_name`` into the ``new_name`` directory."""
    root = get_settings().storage_path
    rows = (
        await session.execute(select(File).where(File.category == old_name))
    ).scalars().all()

    moved = 0
    for file_record in rows:
        source = root / file_record.stored_path
        if not source.exists():
            logger.warning("Category rename: file %s missing on disk", file_record.stored_path)
            continue
        target_dir = storage.build_target_dir(root, new_name, file_record.location_city)
        target = storage.unique_path(target_dir, source.stem, source.suffix)
        await asyncio.to_thread(storage.atomic_move, source, target)
        file_record.stored_path = target.relative_to(root).as_posix()
        # Keep the stored extraction consistent with the new category.
        if isinstance(file_record.extracted_data, dict):
            file_record.extracted_data = {**file_record.extracted_data, "category": new_name}
        moved += 1
    return moved


async def delete_category(session: AsyncSession, name: str) -> None:
    """Delete a category. Refused (``CategoryError``) while files use it."""
    row = (
        await session.execute(select(Category).where(Category.name == name))
    ).scalar_one_or_none()
    if row is None:
        raise CategoryError(f"Category {name!r} does not exist")

    in_use = (
        await session.execute(select(File.id).where(File.category == name).limit(1))
    ).first()
    if in_use is not None:
        raise CategoryError(
            f"Category {name!r} is still used by files; reclassify or delete them first"
        )

    await session.delete(row)
    await session.commit()
    logger.info("Deleted category %r", name)