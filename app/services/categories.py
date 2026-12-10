"""The category tree: seeding, lookups, CRUD and the folder layout.

Categories form a tree (at most ``MAX_DEPTH`` = 5 levels) — a top-level
category and nested subcategories (``bills`` → ``bills/restaurant``, or
``bills`` → ``bills/work`` → ``bills/work/restaurant``). Every node has a
one-line description the classifier sees; top-level nodes carry a
``use_location`` flag that adds a ``<city>`` level to the folder layout:

    use_location = true   <category>/<subcategory…>/<city>/<file>
    use_location = false  <category>/<subcategory…>/<file>

(Without subcategories those levels are left out.) ``files.category``
stores the node's path, and the folders on disk always mirror it: every
rename, move, layout change or delete here relocates the affected files
in the same operation, and empty directories are pruned afterwards.
Files waiting in ``_inbox`` (needs_review, failed, pending) are only
re-labelled, never moved — they are filed when the user answers.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.files import Category, File
from app.services import storage

logger = logging.getLogger(__name__)

#: Categories nest at most this deep, e.g. bills/work/restaurant. Paths
#: should be as precise as they need to be; this is only a safety cap.
MAX_DEPTH = 5

#: Directory under STORAGE_ROOT where unfiled uploads wait.
INBOX_DIR = "_inbox"

# Descriptions shown to the classifier for the seeded top-level categories.
DEFAULT_CATEGORY_DESCRIPTIONS: dict[str, str] = {
    "bills": (
        "Bills for things consumed or subscribed to: restaurants, groceries, "
        "energy, telecom, insurance"
    ),
    "receipts": "Shop/store purchase receipts for goods (not groceries or restaurants)",
    "invoices": "Invoices from companies/services to be paid",
    "documents": "Letters, contracts, official papers",
    "manuals": "Product manuals",
    "photos": "Photos that aren't documents",
}

#: Catch-all folders Silva no longer uses: when unsure it asks instead.
#: Never seeded, even when still listed in CATEGORIES.
RETIRED_CATEGORIES: frozenset[str] = frozenset({"other"})

#: Seeded top-level categories filed per city (``use_location``).
LOCATION_CATEGORIES: frozenset[str] = frozenset({"bills", "receipts"})

#: Subcategories created together with their seeded top-level category.
DEFAULT_SUBCATEGORIES: dict[str, dict[str, str]] = {
    "bills": {
        "restaurant": "Restaurant/café/bar/takeaway bills",
        "groceries": "Supermarket and grocery bills",
        "energy": "Electricity, gas, water and heating bills",
        "telecom": "Phone, mobile, internet and TV bills",
        "insurance": "Insurance premiums, policies and statements",
    },
}

FALLBACK_DESCRIPTION = "Miscellaneous documents"


class CategoryError(RuntimeError):
    """An invalid category operation; ``status_code`` maps it to HTTP."""

    status_code = 409


class CategoryNotFound(CategoryError):
    status_code = 404


class InvalidCategoryPath(CategoryError):
    status_code = 422


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def normalize_path(path: str | None) -> str:
    """Normalise a user/model-supplied path to ``slug[/slug[/slug]]``.

    Each segment is slugified (``"Bills / Restaurant"`` →
    ``"bills/restaurant"``). Raises ``InvalidCategoryPath`` when nothing
    is left or the path is deeper than ``MAX_DEPTH``.
    """
    raw = (path or "").replace("\\", "/")
    parts = [storage.slugify(part) for part in raw.split("/")]
    parts = [part[:64].strip("-") for part in parts if part]
    if not parts:
        raise InvalidCategoryPath(f"Category path {path!r} is empty after normalisation")
    if len(parts) > MAX_DEPTH:
        raise InvalidCategoryPath(
            f"Category path {path!r} is too deep: at most {MAX_DEPTH} levels, "
            "e.g. bills/work/restaurant"
        )
    return "/".join(parts)


def top_level_of(path: str) -> str:
    """``bills/restaurant`` → ``bills``."""
    return path.split("/", 1)[0]


def depth_of(path: str) -> int:
    """``bills`` → 1, ``bills/work/restaurant`` → 3."""
    return path.count("/") + 1


def ancestors_of(path: str) -> list[str]:
    """``bills/work/restaurant`` → ``["bills", "bills/work"]``."""
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def in_subtree(column, path: str):
    """SQL condition: ``column`` is ``path`` itself or one of its children."""
    return or_(column == path, column.startswith(f"{path}/", autoescape=True))


# ---------------------------------------------------------------------------
# A read-only snapshot of the tree
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CategoryInfo:
    """One node of the tree, detached from the session."""

    path: str
    name: str
    description: str
    use_location: bool
    parent: str | None = None


class CategoryIndex:
    """An in-memory snapshot of the category tree.

    Answers "does this path exist", "is it filed per city" and renders
    the tree for the classification prompt, without further queries.
    """

    def __init__(self, infos: Iterable[CategoryInfo]) -> None:
        self._by_path = {info.path: info for info in infos}

    @classmethod
    def from_names(cls, names: Iterable[str]) -> CategoryIndex:
        """A flat index from bare names (fallback when the DB is empty)."""
        return cls(
            CategoryInfo(
                path=name,
                name=name,
                description=DEFAULT_CATEGORY_DESCRIPTIONS.get(name, ""),
                use_location=name in LOCATION_CATEGORIES,
            )
            for name in names
        )

    def __contains__(self, path: object) -> bool:
        return path in self._by_path

    def __len__(self) -> int:
        return len(self._by_path)

    def get(self, path: str) -> CategoryInfo | None:
        return self._by_path.get(path)

    @property
    def paths(self) -> list[str]:
        return sorted(self._by_path)

    def top_level(self) -> list[CategoryInfo]:
        return sorted(
            (info for info in self._by_path.values() if info.parent is None),
            key=lambda info: info.path,
        )

    def children(self, path: str) -> list[CategoryInfo]:
        return sorted(
            (info for info in self._by_path.values() if info.parent == path),
            key=lambda info: info.path,
        )

    def uses_location(self, path: str) -> bool:
        """Whether files in ``path`` get a ``<city>`` directory level.

        The flag lives on the top-level node; unknown paths file without.
        """
        top = self._by_path.get(top_level_of(path))
        return bool(top and top.use_location)

    def target_dir(self, storage_root: Path, path: str, city: str | None) -> Path:
        """The directory a file of ``path`` (and ``city``) belongs in."""
        return storage.build_target_dir(storage_root, path, city, self.uses_location(path))

    def describe_for_prompt(self) -> str:
        """The tree as an indented list with descriptions, for the LLM."""
        lines: list[str] = []

        def walk(info: CategoryInfo, level: int) -> None:
            indent = "  " * level
            lines.append(
                f"{indent}- {info.path}: {info.description}"
                if info.description
                else f"{indent}- {info.path}"
            )
            for child in self.children(info.path):
                walk(child, level + 1)

        for top in self.top_level():
            walk(top, 0)
        return "\n".join(lines)


async def load_index(session: AsyncSession) -> CategoryIndex:
    """Snapshot the categories table."""
    rows = (await session.execute(select(Category))).scalars().all()
    paths_by_id = {row.id: row.path for row in rows}
    return CategoryIndex(
        CategoryInfo(
            path=row.path,
            name=row.name,
            description=row.description or "",
            use_location=bool(row.use_location),
            parent=paths_by_id.get(row.parent_id) if row.parent_id is not None else None,
        )
        for row in rows
    )


async def file_counts(session: AsyncSession) -> dict[str, int]:
    """Number of files per category path (direct, not including children)."""
    rows = (
        await session.execute(
            select(File.category, func.count())
            .where(File.category.is_not(None))
            .group_by(File.category)
        )
    ).all()
    return {path: count for path, count in rows}


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


async def ensure_seeded(session: AsyncSession) -> None:
    """Insert every configured top-level category that is missing.

    Idempotent; runs at startup so a fresh database gets the defaults and
    an existing one picks up newly configured names. The default
    subcategories (``bills/restaurant``, …) are only created together
    with a newly seeded parent, so a subcategory the user deleted stays
    deleted.
    """
    settings = get_settings()
    existing = set((await session.execute(select(Category.path))).scalars().all())
    added: list[str] = []
    for configured in settings.category_list:
        name = storage.slugify(configured)
        if not name or name in existing or name in RETIRED_CATEGORIES:
            continue
        parent = Category(
            name=name,
            path=name,
            description=DEFAULT_CATEGORY_DESCRIPTIONS.get(name, FALLBACK_DESCRIPTION),
            use_location=name in LOCATION_CATEGORIES,
        )
        session.add(parent)
        await session.flush()
        existing.add(name)
        added.append(name)
        for sub, description in DEFAULT_SUBCATEGORIES.get(name, {}).items():
            session.add(
                Category(
                    name=sub,
                    path=f"{name}/{sub}",
                    parent_id=parent.id,
                    description=description,
                )
            )
            added.append(f"{name}/{sub}")
    if added:
        await session.commit()
        logger.info("Seeded categories: %s", ", ".join(added))


# ---------------------------------------------------------------------------
# Moving files into place
# ---------------------------------------------------------------------------

Move = tuple[Path, Path]


def set_category(file_record: File, path: str | None) -> None:
    """Set a file's category and keep its stored extraction in step."""
    file_record.category = path
    if isinstance(file_record.extracted_data, dict):
        data = dict(file_record.extracted_data)
        for key in ("category_path", "category"):
            if key in data:
                data[key] = path
        file_record.extracted_data = data


async def place_file(
    file_record: File, index: CategoryIndex, *, new_stem: str | None = None
) -> Move | None:
    """Move a file into the folder its category, city and layout dictate.

    Keeps the current filename unless ``new_stem`` is given (fresh
    ``<date>_<merchant>_<total>`` names when filing from the inbox).
    Updates ``stored_path`` and prunes the directory it left when empty.
    Returns the ``(source, destination)`` move, or ``None`` when the file
    already is where it belongs.
    """
    if not file_record.category:
        return None
    root = get_settings().storage_path
    current = root / file_record.stored_path
    target_dir = index.target_dir(root, file_record.category, file_record.location_city)

    if new_stem is None:
        if current.parent.resolve() == target_dir.resolve():
            return None
        target = storage.unique_path(target_dir, current.stem, current.suffix)
    else:
        target = storage.unique_path(target_dir, new_stem, current.suffix, ignore=current)
        if target.resolve() == current.resolve():
            return None

    if current.exists():
        await asyncio.to_thread(storage.atomic_move, current, target)
        await asyncio.to_thread(storage.prune_empty_dirs, current.parent, root)
    else:
        logger.warning("File %s is missing on disk; updating its path only", current)
    file_record.stored_path = target.resolve().relative_to(root.resolve()).as_posix()
    return current, target


async def _revert(moves: Sequence[Move]) -> None:
    """Best-effort undo of ``place_file`` moves (newest first)."""
    for source, destination in reversed(moves):
        try:
            if destination.exists():
                await asyncio.to_thread(storage.atomic_move, destination, source)
        except OSError:
            logger.exception("Could not move %s back to %s", destination, source)


async def _relocate_subtree(session: AsyncSession, path: str) -> list[Move]:
    """Move every filed file under ``path`` to match the current tree.

    Files in ``_inbox`` stay put. On failure the moves done so far are
    undone before the error propagates (the caller's transaction then
    rolls back, so disk and database stay consistent).
    """
    index = await load_index(session)
    files = (
        await session.execute(
            select(File).where(
                in_subtree(File.category, path),
                File.stored_path.not_like(f"{INBOX_DIR}/%"),
            )
        )
    ).scalars().all()
    moves: list[Move] = []
    try:
        for file_record in files:
            move = await place_file(file_record, index)
            if move is not None:
                moves.append(move)
    except Exception:
        await _revert(moves)
        raise
    return moves


async def _commit_or_revert(session: AsyncSession, moves: Sequence[Move]) -> None:
    try:
        await session.commit()
    except Exception:
        await session.rollback()
        await _revert(moves)
        raise


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


async def _find(session: AsyncSession, path: str) -> Category | None:
    return (
        await session.execute(select(Category).where(Category.path == path))
    ).scalar_one_or_none()


async def get_category(session: AsyncSession, path: str) -> Category:
    row = await _find(session, normalize_path(path))
    if row is None:
        raise CategoryNotFound(f"Category {path!r} does not exist")
    return row


async def create_category(
    session: AsyncSession,
    name: str,
    parent: str | None = None,
    description: str = "",
    use_location: bool = False,
) -> Category:
    """Create a top-level category, or a subcategory under ``parent``."""
    slug = normalize_path(name)
    if "/" in slug:
        raise InvalidCategoryPath("Give the name of one level; use 'parent' to nest it")
    parent_row = await get_category(session, parent) if parent else None
    if parent_row is not None and depth_of(parent_row.path) >= MAX_DEPTH:
        raise InvalidCategoryPath(
            f"{parent_row.path!r} is already {MAX_DEPTH} levels deep; categories nest "
            f"at most {MAX_DEPTH} levels"
        )
    if parent_row is not None and use_location:
        raise InvalidCategoryPath("use_location can only be set on top-level categories")
    path = f"{parent_row.path}/{slug}" if parent_row else slug
    if await _find(session, path) is not None:
        raise CategoryError(f"Category {path!r} already exists")

    row = Category(
        name=slug,
        path=path,
        parent_id=parent_row.id if parent_row else None,
        description=description.strip() or FALLBACK_DESCRIPTION,
        use_location=use_location,
    )
    session.add(row)
    await session.commit()
    logger.info("Created category %r", path)
    return row


async def ensure_path(
    session: AsyncSession,
    path: str,
    description: str | None = None,
    parent_description: str | None = None,
    fallback_description: str | None = None,
) -> list[str]:
    """Create the missing nodes of ``path`` (flushes, does not commit).

    ``description`` describes the leaf; ``parent_description`` the new
    node directly above it. Other new levels get ``fallback_description``
    (or a generic one). Returns the created paths, top-down.
    """
    path = normalize_path(path)
    created: list[str] = []
    parent: Category | None = None
    levels = [*ancestors_of(path), path]

    for level in levels:
        row = await _find(session, level)
        if row is None:
            if level == path:
                text = description
            elif level == levels[-2]:
                text = parent_description
            else:
                text = None
            row = Category(
                name=level.rsplit("/", 1)[-1],
                path=level,
                parent_id=parent.id if parent else None,
                description=(text or fallback_description or "").strip() or FALLBACK_DESCRIPTION,
                use_location=False,
            )
            session.add(row)
            await session.flush()
            created.append(level)
        parent = row

    if created:
        logger.info("Created categories %s", ", ".join(created))
    return created


UNSET = object()


async def update_category(
    session: AsyncSession,
    path: str,
    *,
    name: str | None = None,
    parent: str | None | object = UNSET,
    description: str | None = None,
    use_location: bool | None = None,
) -> tuple[Category, int]:
    """Rename, move, re-describe and/or change the layout of a node.

    ``parent`` moves the node: ``None``/``""`` makes it top-level, any
    other path nests it (and its subcategories) there, as long as the
    result stays within ``MAX_DEPTH`` levels. Files under the node follow
    on disk. Returns the updated row and the number of files moved.
    """
    row = await get_category(session, path)
    descendants = (
        await session.execute(
            select(Category).where(Category.path.startswith(f"{row.path}/", autoescape=True))
        )
    ).scalars().all()
    # Levels below the node itself (0 for a leaf).
    height = max((depth_of(d.path) - depth_of(row.path) for d in descendants), default=0)

    parent_row: Category | None = (
        await session.get(Category, row.parent_id) if row.parent_id is not None else None
    )
    if parent is not UNSET:
        if parent in (None, ""):
            parent_row = None
        else:
            parent_row = await get_category(session, str(parent))
            if parent_row.id == row.id or parent_row.path.startswith(f"{row.path}/"):
                raise InvalidCategoryPath("A category cannot move into itself")
            if depth_of(parent_row.path) + 1 + height > MAX_DEPTH:
                raise InvalidCategoryPath(
                    f"Moving {row.path!r} under {parent_row.path!r} would nest deeper than "
                    f"{MAX_DEPTH} levels"
                )

    if use_location is not None and parent_row is not None:
        raise InvalidCategoryPath("use_location can only be set on top-level categories")

    new_name = normalize_path(name) if name is not None else row.name
    if "/" in new_name:
        raise InvalidCategoryPath("A name is one level; use 'parent' to move a category")
    new_path = f"{parent_row.path}/{new_name}" if parent_row else new_name
    old_path = row.path

    if new_path != old_path:
        if await _find(session, new_path) is not None:
            raise CategoryError(f"Category {new_path!r} already exists")
        row.name = new_name
        row.path = new_path
        row.parent_id = parent_row.id if parent_row else None
        for descendant in descendants:
            descendant.path = new_path + descendant.path[len(old_path) :]
        files = (
            await session.execute(select(File).where(in_subtree(File.category, old_path)))
        ).scalars().all()
        for file_record in files:
            set_category(file_record, new_path + file_record.category[len(old_path) :])

    if description is not None:
        row.description = description.strip() or FALLBACK_DESCRIPTION
    if use_location is not None:
        row.use_location = use_location

    await session.flush()
    moves = await _relocate_subtree(session, new_path)
    await _commit_or_revert(session, moves)
    if new_path != old_path or moves:
        logger.info("Updated category %r → %r (%d file(s) moved)", old_path, new_path, len(moves))
    return row, len(moves)


async def delete_category(session: AsyncSession, path: str) -> int:
    """Delete a node; returns the number of files moved.

    A subcategory's files move up into its parent category. A top-level
    category is refused (``CategoryError``) while it still has
    subcategories or files.
    """
    row = await get_category(session, path)
    has_children = (
        await session.execute(select(Category.id).where(Category.parent_id == row.id).limit(1))
    ).first()
    if has_children is not None:
        raise CategoryError(f"Category {row.path!r} has subcategories; delete those first")

    moves: list[Move] = []
    if row.parent_id is None:
        in_use = (
            await session.execute(select(File.id).where(File.category == row.path).limit(1))
        ).first()
        if in_use is not None:
            raise CategoryError(
                f"Category {row.path!r} is still used by files; move or delete them first"
            )
        await session.delete(row)
        await session.flush()
    else:
        parent_row = await session.get(Category, row.parent_id)
        files = (
            await session.execute(select(File).where(File.category == row.path))
        ).scalars().all()
        for file_record in files:
            set_category(file_record, parent_row.path)
        await session.delete(row)
        await session.flush()
        moves = await _relocate_subtree(session, parent_row.path)

    await _commit_or_revert(session, moves)
    logger.info("Deleted category %r (%d file(s) moved)", path, len(moves))
    return len(moves)
