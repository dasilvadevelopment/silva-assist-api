"""Initial schema: files + file_chunks with pgvector and full-text indexes.

Enables the ``vector`` extension, creates the ``files`` table and the
``file_chunks`` table with:
- a fixed ``vector(1024)`` embedding column (multilingual-e5-large),
- a generated ``tsvector`` column (``simple`` config) with a GIN index,
- an HNSW index on the embedding column for cosine similarity search.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR, UUID

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # pgvector must exist before the embedding column can be created.
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "files",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("original_filename", sa.String(512), nullable=False),
        sa.Column("stored_path", sa.String(1024), nullable=False),
        sa.Column("mime_type", sa.String(128), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False, unique=True),
        sa.Column("category", sa.String(64)),
        sa.Column("location_city", sa.String(128)),
        sa.Column("merchant", sa.String(256)),
        sa.Column("document_date", sa.Date()),
        sa.Column("total_amount", sa.Numeric(12, 2)),
        sa.Column("currency", sa.String(8)),
        sa.Column("extracted_text", sa.Text()),
        sa.Column("extracted_data", JSONB()),
        sa.Column("summary", sa.Text()),
        sa.Column("tags", ARRAY(sa.Text()), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error", sa.Text()),
        sa.Column("confidence", sa.Float()),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.create_index("ix_files_sha256", "files", ["sha256"], unique=True)
    op.create_index("ix_files_category", "files", ["category"])
    op.create_index("ix_files_location_city", "files", ["location_city"])
    op.create_index("ix_files_document_date", "files", ["document_date"])
    op.create_index("ix_files_status", "files", ["status"])

    op.create_table(
        "file_chunks",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "file_id",
            UUID(as_uuid=True),
            sa.ForeignKey("files.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("embedding", Vector(1024), nullable=False),
        # Generated column: PostgreSQL keeps the tsvector in sync with
        # 'content' automatically. 'simple' works for Dutch and English.
        sa.Column(
            "search_vector",
            TSVECTOR(),
            sa.Computed("to_tsvector('simple', content)", persisted=True),
        ),
    )
    op.create_index("ix_file_chunks_file_id", "file_chunks", ["file_id"])
    op.create_index(
        "ix_file_chunks_search_vector",
        "file_chunks",
        ["search_vector"],
        postgresql_using="gin",
    )
    # HNSW index for fast approximate cosine-similarity search.
    op.execute(
        "CREATE INDEX ix_file_chunks_embedding_hnsw "
        "ON file_chunks USING hnsw (embedding vector_cosine_ops)"
    )


def downgrade() -> None:
    op.drop_table("file_chunks")
    op.drop_table("files")
    # The vector extension is intentionally left in place: other future
    # migrations may depend on it.