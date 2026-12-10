"""Assistant state: personal memories and actions waiting for confirmation."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import BigInteger, DateTime, ForeignKey, Identity, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.files import EMBEDDING_DIMENSION, Base


class Memory(Base):
    """A fact about the user that Silva keeps ("my car's MOT is in March").

    Created only through the ``remember`` tool (after confirmation) or the
    API; the relevant ones are put in the system prompt of every chat.
    """

    __tablename__ = "memories"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    content: Mapped[str] = mapped_column(Text)
    source_chat_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("chats.id", ondelete="SET NULL")
    )
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIMENSION))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ActionStatus(str, enum.Enum):
    """Lifecycle of a proposed change."""

    PENDING = "pending"
    DONE = "done"
    CANCELLED = "cancelled"
    FAILED = "failed"


class PendingAction(Base):
    """A change Silva wants to make (add a todo, remember a fact, ...).

    Nothing that creates, changes or deletes data runs without the user's
    OK: the tool call is stored here, the app shows a confirmation card,
    and ``POST /api/actions/{id}/confirm`` runs it.

    ``chat_id`` is set for actions proposed in a chat; ``turn_messages``
    then holds the model's messages of that turn (its tool calls and the
    results so far), so the chat can continue after the confirmation.
    Actions without a chat are suggestions (e.g. a deadline found in an
    uploaded invoice) linked to ``file_id``.
    """

    __tablename__ = "pending_actions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tool: Mapped[str] = mapped_column(String(64))
    args: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    #: Human-readable summary shown on the card ("Add todo: ...").
    summary: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        String(16), default=ActionStatus.PENDING.value, index=True
    )
    #: What the tool returned (or the error), once run.
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    chat_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("chats.id", ondelete="CASCADE"), index=True
    )
    #: The chat message showing this action's card.
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    tool_call_id: Mapped[str | None] = mapped_column(String(128))
    turn_messages: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    #: The user's question that led to it (to save the continued answer).
    question: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None] = mapped_column(String(100))

    file_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("files.id", ondelete="CASCADE"), index=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))




class PushDevice(Base):
    """A phone registered for Silva's own notifications (UnifiedPush / Web Push)."""

    __tablename__ = "push_devices"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    #: The push endpoint the distributor (e.g. ntfy) gave the app.
    endpoint: Mapped[str] = mapped_column(Text, unique=True)
    p256dh: Mapped[str] = mapped_column(String(200))
    auth: Mapped[str] = mapped_column(String(100))
    device: Mapped[str | None] = mapped_column(String(100))
    #: Per-channel switches, e.g. {"Reminders": true, "Briefing": false}.
    channels: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    failures: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SentNotification(Base):
    """Notifications already sent, so a reminder never goes out twice."""

    __tablename__ = "sent_notifications"

    key: Mapped[str] = mapped_column(String(300), primary_key=True)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class KeyValue(Base):
    """Small persistent values (the generated VAPID keys, today's briefing)."""

    __tablename__ = "key_values"

    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


__all__ = [
    "ActionStatus",
    "KeyValue",
    "Memory",
    "PendingAction",
    "PushDevice",
    "SentNotification",
]
