"""Mail: mailboxes, senders and messages downloaded over IMAP.

Silva keeps its own copy of every message (the raw .eml on disk under
``MAIL_DIR`` plus the parsed fields here) so it can organize and search
mail without the provider, and never changes anything on the server.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    Computed,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from app.models.files import EMBEDDING_DIMENSION, Base

#: Sender categories; senders are labelled once and their mail follows.
MAIL_CATEGORIES = (
    "personal",
    "work",
    "bills",
    "banking",
    "government",
    "insurance",
    "orders",
    "deliveries",
    "travel",
    "accounts",
    "newsletters",
    "promotions",
    "social",
    "notifications",
)
#: New mail from these is important unless the sender says otherwise.
IMPORTANT_CATEGORIES = frozenset(
    {"personal", "work", "bills", "banking", "government", "insurance", "deliveries", "travel"}
)
#: Attachments in mail from these are filed like uploads.
DOCUMENT_CATEGORIES = frozenset(
    {"bills", "banking", "government", "insurance", "orders", "travel", "work", "personal"}
)


class MailAccount(Base):
    """Sync state of one configured mailbox (MAIL_ACCOUNTS)."""

    __tablename__ = "mail_accounts"

    name: Mapped[str] = mapped_column(String(50), primary_key=True)
    address: Mapped[str | None] = mapped_column(String(255))
    folder: Mapped[str | None] = mapped_column(String(255))
    uidvalidity: Mapped[int | None] = mapped_column(BigInteger)
    #: Highest / lowest UID downloaded: new mail is above, the backlog below.
    newest_uid: Mapped[int | None] = mapped_column(BigInteger)
    oldest_uid: Mapped[int | None] = mapped_column(BigInteger)
    backfill_done: Mapped[bool] = mapped_column(Boolean, default=False)
    #: Messages on the server at the last sync.
    server_count: Mapped[int | None] = mapped_column(Integer)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)


class MailSender(Base):
    __tablename__ = "mail_senders"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    address: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str | None] = mapped_column(String(255))
    category: Mapped[str | None] = mapped_column(String(30), index=True)
    #: Notify about new mail from this sender (None = by category).
    important: Mapped[bool | None] = mapped_column(Boolean)
    #: model | user — a user choice is never overwritten.
    decided_by: Mapped[str | None] = mapped_column(String(10))
    message_count: Mapped[int] = mapped_column(Integer, default=0)
    last_seen: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class MailMessage(Base):
    __tablename__ = "mail_messages"
    __table_args__ = (
        UniqueConstraint("account", "uid", name="uq_mail_messages_account_uid"),
        Index("ix_mail_messages_account_message_id", "account", "message_id"),
        Index("ix_mail_messages_search_vector", "search_vector", postgresql_using="gin"),
        Index(
            "ix_mail_messages_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    account: Mapped[str] = mapped_column(
        String(50), ForeignKey("mail_accounts.name", ondelete="CASCADE"), index=True
    )
    uid: Mapped[int | None] = mapped_column(BigInteger)
    message_id: Mapped[str | None] = mapped_column(String(998))
    sender_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("mail_senders.id", ondelete="SET NULL"), index=True
    )
    from_name: Mapped[str | None] = mapped_column(String(255))
    from_address: Mapped[str | None] = mapped_column(String(320))
    to: Mapped[str | None] = mapped_column(Text)
    cc: Mapped[str | None] = mapped_column(Text)
    subject: Mapped[str | None] = mapped_column(Text)
    date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    snippet: Mapped[str | None] = mapped_column(String(400))
    body: Mapped[str | None] = mapped_column(Text)
    size: Mapped[int | None] = mapped_column(Integer)
    #: Read on the server when it was downloaded.
    seen: Mapped[bool] = mapped_column(Boolean, default=False)
    #: [{"filename", "mime", "size", "file_id"?, "skipped"?}]
    attachments: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    #: Attachments still to be filed (waits for the sender's category).
    attachments_pending: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    raw_path: Mapped[str | None] = mapped_column(Text)
    #: Arrived after the first sync (candidate for a notification).
    live: Mapped[bool] = mapped_column(Boolean, default=False)
    notified: Mapped[bool] = mapped_column(Boolean, default=False)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIMENSION))
    search_vector: Mapped[str] = mapped_column(
        TSVECTOR,
        Computed(
            "to_tsvector('simple', coalesce(subject, '') || ' ' || coalesce(from_name, '') "
            "|| ' ' || coalesce(from_address, '') || ' ' || left(coalesce(body, ''), 20000))",
            persisted=True,
        ),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


__all__ = [
    "DOCUMENT_CATEGORIES",
    "IMPORTANT_CATEGORIES",
    "MAIL_CATEGORIES",
    "MailAccount",
    "MailMessage",
    "MailSender",
]
