"""Nested categories: turn the flat ``categories`` table into a 2-level tree.

Schema:
- ``categories`` gets an integer ``id`` primary key, ``parent_id``
  (self-reference), a unique ``path`` (``bills`` / ``bills/restaurant``)
  and ``use_location`` (top-level only: adds a ``<city>`` folder level).
  Every existing flat category becomes a top-level node.
- ``files.category`` widens to hold a path.

Data:
- ``bills`` and ``receipts`` get ``use_location = true``; the rest false.
- ``bills`` gets the subcategories restaurant, groceries, energy,
  telecom and insurance. Its old description was "Restaurant/café/bar/
  food bills and takeaway receipts", so existing ``bills`` files move to
  ``bills/restaurant`` (and ``bills`` itself is re-described as the
  umbrella it now is, unless the user had edited it).
- Every filed document (not in ``_inbox``) moves to the new layout,
  keeping its filename, e.g. ``bills/bangalore/x.jpg`` →
  ``bills/restaurant/bangalore/x.jpg`` and ``other/unknown-location/y.jpg``
  → ``other/y.jpg``. Empty old directories are removed. If a move fails,
  the moves already done are reverted and the migration aborts.

Helpers are copied here (not imported from app.services) so the
migration keeps working when the application code changes later.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

UNKNOWN_CITY_DIR = "unknown-location"
INBOX_PREFIX = "_inbox/"

OLD_BILLS_DESCRIPTION = "Restaurant/café/bar/food bills and takeaway receipts"
NEW_BILLS_DESCRIPTION = (
    "Bills for things consumed or subscribed to: restaurants, groceries, energy, "
    "telecom, insurance"
)
OLD_RECEIPTS_DESCRIPTION = "Shop/store purchase receipts"
NEW_RECEIPTS_DESCRIPTION = (
    "Shop/store purchase receipts for goods (not groceries or restaurants)"
)
OLD_OTHER_DESCRIPTION = "Everything that doesn't fit the other categories"
NEW_OTHER_DESCRIPTION = "Only for files that truly fit no other category"

LOCATION_CATEGORIES = ("bills", "receipts")
BILLS_SUBCATEGORIES = {
    "restaurant": "Restaurant/café/bar/takeaway bills",
    "groceries": "Supermarket and grocery bills",
    "energy": "Electricity, gas, water and heating bills",
    "telecom": "Phone, mobile, internet and TV bills",
    "insurance": "Insurance premiums, policies and statements",
}


def _slugify(value: str | None) -> str:
    if not value:
        return ""
    text = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _storage_root() -> Path:
    from app.core.config import get_settings

    return get_settings().storage_path


def _target_dir(root: Path, path: str, city: str | None, use_location: bool) -> Path:
    target = root.joinpath(*path.split("/"))
    if use_location:
        target = target / (_slugify(city) or UNKNOWN_CITY_DIR)
    return target


def _unique(directory: Path, name: str) -> Path:
    candidate = directory / name
    stem, suffix = candidate.stem, candidate.suffix
    counter = 2
    while candidate.exists():
        candidate = directory / f"{stem}-{counter}{suffix}"
        counter += 1
    return candidate


def _prune(directory: Path, root: Path) -> None:
    root = root.resolve()
    current = directory.resolve()
    while current != root and current.is_relative_to(root) and current.name != "_inbox":
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _relayout(conn, layout) -> None:
    """Move every filed document to ``layout(category, city) -> dir``.

    Updates ``files.stored_path``; reverts the moves on any failure.
    """
    root = _storage_root()
    rows = conn.execute(
        sa.text(
            "SELECT id, stored_path, category, location_city FROM files "
            "WHERE category IS NOT NULL AND stored_path NOT LIKE :inbox"
        ),
        {"inbox": INBOX_PREFIX + "%"},
    ).all()

    moves: list[tuple[Path, Path]] = []
    try:
        for file_id, stored_path, category, city in rows:
            source = root / stored_path
            target_dir = layout(root, category, city)
            if source.parent.resolve() == target_dir.resolve():
                continue
            target = _unique(target_dir, source.name)
            if source.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                source.replace(target)
                moves.append((source, target))
            else:
                logger.warning("Migration: %s missing on disk; updating its path only", source)
            new_path = target.resolve().relative_to(root.resolve()).as_posix()
            conn.execute(
                sa.text("UPDATE files SET stored_path = :path WHERE id = :id"),
                {"path": new_path, "id": file_id},
            )
            logger.info("Migration: moved %s → %s", stored_path, new_path)
    except Exception:
        for source, target in reversed(moves):
            if target.exists():
                source.parent.mkdir(parents=True, exist_ok=True)
                target.replace(source)
        raise

    for source, _target in moves:
        _prune(source.parent, root)


def _set_file_category(conn, old: str, new: str) -> None:
    """Re-label files (column + stored extraction) from ``old`` to ``new``."""
    conn.execute(
        sa.text(
            "UPDATE files SET category = :new, extracted_data = CASE "
            "WHEN extracted_data ? 'category' "
            "THEN jsonb_set(extracted_data, '{category}', to_jsonb(CAST(:new_json AS text))) "
            "ELSE extracted_data END "
            "WHERE category = :old"
        ),
        {"old": old, "new": new, "new_json": new},
    )


def upgrade() -> None:
    # --- schema --------------------------------------------------------
    op.drop_constraint("categories_pkey", "categories", type_="primary")
    op.add_column(
        "categories",
        sa.Column("id", sa.Integer(), sa.Identity(), nullable=False),
    )
    op.create_primary_key("categories_pkey", "categories", ["id"])
    op.add_column("categories", sa.Column("parent_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "categories_parent_id_fkey",
        "categories",
        "categories",
        ["parent_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index("ix_categories_parent_id", "categories", ["parent_id"])
    op.add_column("categories", sa.Column("path", sa.String(160), nullable=True))
    op.add_column(
        "categories",
        sa.Column("use_location", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.execute("UPDATE categories SET path = name")
    op.alter_column("categories", "path", nullable=False)
    op.create_unique_constraint("categories_path_key", "categories", ["path"])
    op.alter_column("files", "category", type_=sa.String(160), existing_type=sa.String(64))

    # --- seed the tree -------------------------------------------------
    conn = op.get_bind()
    conn.execute(
        sa.text("UPDATE categories SET use_location = true WHERE path IN :names").bindparams(
            sa.bindparam("names", expanding=True)
        ),
        {"names": list(LOCATION_CATEGORIES)},
    )
    for name, old, new in (
        ("bills", OLD_BILLS_DESCRIPTION, NEW_BILLS_DESCRIPTION),
        ("receipts", OLD_RECEIPTS_DESCRIPTION, NEW_RECEIPTS_DESCRIPTION),
        ("other", OLD_OTHER_DESCRIPTION, NEW_OTHER_DESCRIPTION),
    ):
        conn.execute(
            sa.text(
                "UPDATE categories SET description = :new "
                "WHERE path = :name AND description = :old"
            ),
            {"name": name, "old": old, "new": new},
        )

    bills_id = conn.execute(sa.text("SELECT id FROM categories WHERE path = 'bills'")).scalar()
    if bills_id is None:
        bills_id = conn.execute(
            sa.text(
                "INSERT INTO categories (name, path, description, use_location) "
                "VALUES ('bills', 'bills', :description, true) RETURNING id"
            ),
            {"description": NEW_BILLS_DESCRIPTION},
        ).scalar()
    for sub, description in BILLS_SUBCATEGORIES.items():
        conn.execute(
            sa.text(
                "INSERT INTO categories (name, path, parent_id, description) "
                "VALUES (:name, :path, :parent, :description) "
                "ON CONFLICT (path) DO NOTHING"
            ),
            {
                "name": sub,
                "path": f"bills/{sub}",
                "parent": bills_id,
                "description": description,
            },
        )

    # The old "bills" category *was* restaurant bills.
    _set_file_category(conn, "bills", "bills/restaurant")

    # --- move files to the new layout ---------------------------------
    use_location = dict(
        conn.execute(sa.text("SELECT path, use_location FROM categories")).all()
    )

    def layout(root: Path, category: str, city: str | None) -> Path:
        top = category.split("/", 1)[0]
        return _target_dir(root, category, city, bool(use_location.get(top)))

    _relayout(conn, layout)


def downgrade() -> None:
    conn = op.get_bind()

    # Collapse every subcategory into its top-level category.
    for (path,) in conn.execute(
        sa.text("SELECT path FROM categories WHERE parent_id IS NOT NULL")
    ).all():
        _set_file_category(conn, path, path.split("/", 1)[0])
    conn.execute(
        sa.text(
            "UPDATE files SET category = split_part(category, '/', 1) "
            "WHERE category LIKE '%/%'"
        )
    )

    # The flat layout: <category>/<city or unknown-location>/<file>.
    _relayout(conn, lambda root, category, city: _target_dir(root, category, city, True))

    op.execute("DELETE FROM categories WHERE parent_id IS NOT NULL")
    op.alter_column("files", "category", type_=sa.String(64), existing_type=sa.String(160))
    op.drop_constraint("categories_path_key", "categories", type_="unique")
    op.drop_column("categories", "use_location")
    op.drop_column("categories", "path")
    op.drop_index("ix_categories_parent_id", table_name="categories")
    op.drop_constraint("categories_parent_id_fkey", "categories", type_="foreignkey")
    op.drop_column("categories", "parent_id")
    op.drop_constraint("categories_pkey", "categories", type_="primary")
    op.drop_column("categories", "id")
    op.create_primary_key("categories_pkey", "categories", ["name"])
