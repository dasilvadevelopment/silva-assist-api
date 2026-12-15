"""Saved chats and their messages."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Identity,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.files import EMBEDDING_DIMENSION, Base


class Chat(Base):
    """One conversation. Older messages fold into ``summary`` as it grows."""

    __tablename__ = "chats"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(String(200), default="New chat")
    #: Last model used, so a reopened chat continues with it.
    model: Mapped[str | None] = mapped_column(String(100))
    #: Running summary of the messages up to and including ``summarized_upto``.
    summary: Mapped[str | None] = mapped_column(Text)
    summarized_upto: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )

    messages: Mapped[list[ChatMessage]] = relationship(
        back_populates="chat",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="ChatMessage.id",
    )


class ChatMessage(Base):
    """A message in a chat.

    ``kind`` is ``text`` (part of the conversation with the model) or
    ``upload`` (files sent from the chat with a note; shown, never sent to
    the model). An assistant message's ``embedding`` covers its whole turn
    (question + answer) so later chats can recall it.
    """

    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    chat_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("chats.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))
    kind: Mapped[str] = mapped_column(String(16), default="text", server_default="text")
    content: Mapped[str] = mapped_column(Text, default="")
    meta: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIMENSION))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    chat: Mapped[Chat] = relationship(back_populates="messages")


__all__ = ["Chat", "ChatMessage"]


class QueuedMessage(Base):
    """A message sent while Silva was still answering. It becomes a
    ``ChatMessage`` when its turn comes (so the conversation stays in
    order), answered by the server whether or not the app is open."""

    __tablename__ = "chat_queue"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    chat_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("chats.id", ondelete="CASCADE"), index=True
    )
    content: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(String(100))
    use_files: Mapped[bool] = mapped_column(Boolean, default=False)
    #: FileFilter fields for ``use_files``.
    filters: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: Goes before the rest of the queue (a voice message that interrupted).
    first: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
