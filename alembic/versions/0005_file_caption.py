"""Captions and deeper category paths.

``files.caption`` holds the user's note on an upload; category paths
(``categories.path``, ``files.category``) widen to fit up to five levels.

A note such as "work dinner" is the strongest classification hint (it
can file a restaurant bill under ``bills/work/restaurant``) and becomes
part of the file's searchable text.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("files", sa.Column("caption", sa.Text(), nullable=True))
    op.alter_column("categories", "path", type_=sa.String(330), existing_type=sa.String(160))
    op.alter_column("files", "category", type_=sa.String(330), existing_type=sa.String(160))


def downgrade() -> None:
    op.alter_column("files", "category", type_=sa.String(160), existing_type=sa.String(330))
    op.alter_column("categories", "path", type_=sa.String(160), existing_type=sa.String(330))
    op.drop_column("files", "caption")
