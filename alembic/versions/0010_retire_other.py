"""Retire the catch-all ``other`` folder.

Silva no longer files anything into ``other``: when it is unsure where a
file goes it asks. Files that were in ``other`` (or below it) get a
question with the top-level folders as options and wait under "Needs your
input" (they stay where they are on disk until answered); the ``other``
category nodes are removed.

Revision ID: 0010
Revises: 0009
"""

from __future__ import annotations

import json

import sqlalchemy as sa

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

QUESTION = 'Where should this file go? (The "other" folder no longer exists.)'


def upgrade() -> None:
    bind = op.get_bind()
    top = bind.execute(
        sa.text(
            "SELECT path FROM categories WHERE parent_id IS NULL AND path <> 'other' "
            "ORDER BY path LIMIT 4"
        )
    ).scalars().all()
    options = [
        {"path": path, "is_new": False, "description": None, "parent_description": None}
        for path in top
    ]
    bind.execute(
        sa.text(
            "UPDATE files SET status = 'needs_review', category = NULL, question = :question, "
            "options = CAST(:options AS JSONB) "
            "WHERE category = 'other' OR category LIKE 'other/%'"
        ),
        {"question": QUESTION, "options": json.dumps(options)},
    )
    # Deepest first: parent_id is ON DELETE RESTRICT.
    rows = bind.execute(
        sa.text("SELECT id, path FROM categories WHERE path = 'other' OR path LIKE 'other/%'")
    ).all()
    for row in sorted(rows, key=lambda r: r.path.count("/"), reverse=True):
        bind.execute(sa.text("DELETE FROM categories WHERE id = :id"), {"id": row.id})


def downgrade() -> None:
    # The files keep their answers; only the empty top-level node comes back.
    op.execute(
        "INSERT INTO categories (name, path, description, use_location) "
        "SELECT 'other', 'other', 'Only for files that truly fit no other category', false "
        "WHERE NOT EXISTS (SELECT 1 FROM categories WHERE path = 'other')"
    )
