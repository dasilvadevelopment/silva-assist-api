"""Mail (accounts, senders, messages) and daily watch data (Health Connect).

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-10 23:47:11.564482

"""

from collections.abc import Sequence

import pgvector.sqlalchemy
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "body_daily",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("steps", sa.Integer(), nullable=True),
        sa.Column("distance_m", sa.Float(), nullable=True),
        sa.Column("active_kcal", sa.Float(), nullable=True),
        sa.Column("total_kcal", sa.Float(), nullable=True),
        sa.Column("resting_hr", sa.SmallInteger(), nullable=True),
        sa.Column("avg_hr", sa.SmallInteger(), nullable=True),
        sa.Column("max_hr", sa.SmallInteger(), nullable=True),
        sa.Column("sleep_start", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sleep_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sleep_minutes", sa.Integer(), nullable=True),
        sa.Column("sleep_deep", sa.Integer(), nullable=True),
        sa.Column("sleep_light", sa.Integer(), nullable=True),
        sa.Column("sleep_rem", sa.Integer(), nullable=True),
        sa.Column("sleep_awake", sa.Integer(), nullable=True),
        sa.Column("exercises", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("source", sa.String(length=20), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("day"),
    )
    op.create_table(
        "mail_accounts",
        sa.Column("name", sa.String(length=50), nullable=False),
        sa.Column("address", sa.String(length=255), nullable=True),
        sa.Column("folder", sa.String(length=255), nullable=True),
        sa.Column("uidvalidity", sa.BigInteger(), nullable=True),
        sa.Column("newest_uid", sa.BigInteger(), nullable=True),
        sa.Column("oldest_uid", sa.BigInteger(), nullable=True),
        sa.Column("backfill_done", sa.Boolean(), nullable=False),
        sa.Column("server_count", sa.Integer(), nullable=True),
        sa.Column("last_sync_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("name"),
    )
    op.create_table(
        "mail_senders",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("address", sa.String(length=320), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=True),
        sa.Column("category", sa.String(length=30), nullable=True),
        sa.Column("important", sa.Boolean(), nullable=True),
        sa.Column("decided_by", sa.String(length=10), nullable=True),
        sa.Column("message_count", sa.Integer(), nullable=False),
        sa.Column("last_seen", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("address"),
    )
    with op.batch_alter_table("mail_senders", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_mail_senders_category"), ["category"], unique=False
        )

    op.create_table(
        "mail_messages",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("account", sa.String(length=50), nullable=False),
        sa.Column("uid", sa.BigInteger(), nullable=True),
        sa.Column("message_id", sa.String(length=998), nullable=True),
        sa.Column("sender_id", sa.BigInteger(), nullable=True),
        sa.Column("from_name", sa.String(length=255), nullable=True),
        sa.Column("from_address", sa.String(length=320), nullable=True),
        sa.Column("to", sa.Text(), nullable=True),
        sa.Column("cc", sa.Text(), nullable=True),
        sa.Column("subject", sa.Text(), nullable=True),
        sa.Column("date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("snippet", sa.String(length=400), nullable=True),
        sa.Column("body", sa.Text(), nullable=True),
        sa.Column("size", sa.Integer(), nullable=True),
        sa.Column("seen", sa.Boolean(), nullable=False),
        sa.Column(
            "attachments", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column("attachments_pending", sa.Boolean(), nullable=False),
        sa.Column("raw_path", sa.Text(), nullable=True),
        sa.Column("live", sa.Boolean(), nullable=False),
        sa.Column("notified", sa.Boolean(), nullable=False),
        sa.Column(
            "embedding", pgvector.sqlalchemy.vector.VECTOR(dim=1024), nullable=True
        ),
        sa.Column(
            "search_vector",
            postgresql.TSVECTOR(),
            sa.Computed(
                "to_tsvector('simple', coalesce(subject, '') || ' ' || coalesce(from_name, '') || ' ' || coalesce(from_address, '') || ' ' || left(coalesce(body, ''), 20000))",
                persisted=True,
            ),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["account"], ["mail_accounts.name"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["sender_id"], ["mail_senders.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("account", "uid", name="uq_mail_messages_account_uid"),
    )
    with op.batch_alter_table("mail_messages", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_mail_messages_account"), ["account"], unique=False
        )
        batch_op.create_index(
            "ix_mail_messages_account_message_id",
            ["account", "message_id"],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f("ix_mail_messages_attachments_pending"),
            ["attachments_pending"],
            unique=False,
        )
        batch_op.create_index(
            batch_op.f("ix_mail_messages_date"), ["date"], unique=False
        )
        batch_op.create_index(
            "ix_mail_messages_embedding",
            ["embedding"],
            unique=False,
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        )
        batch_op.create_index(
            "ix_mail_messages_search_vector",
            ["search_vector"],
            unique=False,
            postgresql_using="gin",
        )
        batch_op.create_index(
            batch_op.f("ix_mail_messages_sender_id"), ["sender_id"], unique=False
        )

    with op.batch_alter_table("body_weights", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "source", sa.String(length=20), server_default="manual", nullable=False
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("body_weights", schema=None) as batch_op:
        batch_op.drop_column("source")

    with op.batch_alter_table("mail_messages", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_mail_messages_sender_id"))
        batch_op.drop_index("ix_mail_messages_search_vector", postgresql_using="gin")
        batch_op.drop_index(
            "ix_mail_messages_embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        )
        batch_op.drop_index(batch_op.f("ix_mail_messages_date"))
        batch_op.drop_index(batch_op.f("ix_mail_messages_attachments_pending"))
        batch_op.drop_index("ix_mail_messages_account_message_id")
        batch_op.drop_index(batch_op.f("ix_mail_messages_account"))

    op.drop_table("mail_messages")
    with op.batch_alter_table("mail_senders", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_mail_senders_category"))

    op.drop_table("mail_senders")
    op.drop_table("mail_accounts")
    op.drop_table("body_daily")
    # ### end Alembic commands ###
