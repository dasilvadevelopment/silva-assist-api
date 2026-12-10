"""Clarifying questions: ``files.question`` and ``files.options``.

When the classifier is unsure, or its best fit is a new (sub)category,
it asks the user one short question with 2–4 category-path options; the
file waits in ``_inbox`` as ``needs_review`` until it is answered via
``POST /api/files/{id}/answer``.

Files that were already waiting for review get a generic question with
their current (possibly proposed) category as the single option, so
they show up in the app's "Needs your input" list too.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

GENERIC_QUESTION = "Where should this file go?"


def upgrade() -> None:
    op.add_column("files", sa.Column("question", sa.Text(), nullable=True))
    op.add_column("files", sa.Column("options", JSONB(), nullable=True))

    conn = op.get_bind()
    known = set(conn.execute(sa.text("SELECT path FROM categories")).scalars().all())
    rows = conn.execute(
        sa.text(
            "SELECT id, category, extracted_data FROM files "
            "WHERE status = 'needs_review' AND question IS NULL"
        )
    ).all()
    for file_id, category, data in rows:
        options = []
        if category:
            description = (data or {}).get("category_description")
            options.append(
                {
                    "path": category,
                    "is_new": category not in known,
                    "description": description,
                    "parent_description": None,
                }
            )
        conn.execute(
            sa.text(
                "UPDATE files SET question = :question, options = CAST(:options AS jsonb) "
                "WHERE id = :id"
            ),
            {"question": GENERIC_QUESTION, "options": json.dumps(options), "id": file_id},
        )


def downgrade() -> None:
    op.drop_column("files", "options")
    op.drop_column("files", "question")
