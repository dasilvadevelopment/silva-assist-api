"""Saved chats: list, open, rename, delete, and reply (streamed).

Answers run on the server (``app.services.chat_runs``), not in the
request: a message goes into the chat's queue and is answered in order,
also when the app disconnects (phone locked). The app sends with
``POST /api/chats/{id}/messages`` and follows with
``GET /api/chats/{id}/events``; ``POST /api/chats/{id}/stop`` stops the
running answer.

``POST /api/chats/{id}/reply`` queues the user's message and streams its
answer once its turn comes. The context is built on the server (summary
+ recall from earlier chats + recent messages, see
``app.services.chats``); the frames are those of ``/api/llm/chat`` plus:

- ``event: chat`` first — ``{"chat_id", "title", "user_message_id"}``;
- ``event: recall`` when earlier chats were used —
  ``{"recalled": [{"chat_id", "chat_title", "date"}]}``;
- ``event: sources`` before ``[DONE]`` with ``use_files``.

The answer is saved when it ends — also when it is stopped (then marked
``stopped``) — and its turn is embedded for recall. Disconnecting does
not stop it.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.routes import llm as llm_routes
from app.core.database import get_db
from app.models.assistant import ActionStatus, PendingAction
from app.models.chats import Chat, ChatMessage, QueuedMessage
from app.schemas.files import FileFilter
from app.services import chat_runs
from app.services import chats as chat_service

router = APIRouter(prefix="/api/chats", tags=["chats"])

logger = logging.getLogger(__name__)

#: Answer and save tasks still running (tests wait for them).
_background: set[asyncio.Task] = chat_runs.background


# --- schemas -------------------------------------------------------------------


class ChatMessageOut(BaseModel):
    id: int
    role: Literal["user", "assistant"]
    kind: Literal["text", "upload", "action"]
    content: str
    meta: dict[str, Any] | None
    created_at: datetime


class ChatSummary(BaseModel):
    id: uuid.UUID
    title: str
    model: str | None
    preview: str
    message_count: int
    created_at: datetime
    updated_at: datetime


class QueuedOut(BaseModel):
    id: int
    content: str
    created_at: datetime


class ChatOut(BaseModel):
    id: uuid.UUID
    title: str
    model: str | None
    created_at: datetime
    updated_at: datetime
    messages: list[ChatMessageOut]
    #: Sent while Silva was answering; answered in this order.
    queued: list[QueuedOut] = []
    #: An answer is being written right now (follow it with /events).
    answering: bool = False
    #: The queue waits until the user confirms or cancels a proposed change.
    paused: bool = False


class ChatCreate(BaseModel):
    title: str | None = Field(None, max_length=200)
    model: str | None = Field(None, max_length=100)


class ChatPatch(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class ReplyRequest(BaseModel):
    model: str = Field(min_length=1, max_length=100)
    content: str = Field(min_length=1, max_length=20000)
    #: Answer from the uploaded files (RAG), as in /api/llm/chat.
    use_files: bool = False
    filters: FileFilter | None = None


class SendRequest(ReplyRequest):
    #: Stop the running answer and answer this first (a voice message).
    interrupt: bool = False


class UploadNote(BaseModel):
    """Files sent from the chat with an optional note (shown, not sent to the model)."""

    note: str = Field("", max_length=500)
    files: list[str] = Field(min_length=1, max_length=50)
    file_ids: list[uuid.UUID] = Field(default_factory=list, max_length=50)


# --- helpers -------------------------------------------------------------------


def _message_out(message: ChatMessage) -> ChatMessageOut:
    meta = {k: v for k, v in (message.meta or {}).items() if k != "turn"} or None
    return ChatMessageOut(
        id=message.id,
        role=message.role,  # type: ignore[arg-type]
        kind=message.kind,  # type: ignore[arg-type]
        content=message.content,
        meta=meta,
        created_at=message.created_at,
    )


def _chat_out(
    chat: Chat, queued: list[QueuedMessage] | None = None, paused: bool = False
) -> ChatOut:
    return ChatOut(
        id=chat.id,
        title=chat.title,
        model=chat.model,
        created_at=chat.created_at,
        updated_at=chat.updated_at,
        messages=[_message_out(m) for m in chat.messages],
        queued=[
            QueuedOut(id=q.id, content=q.content, created_at=q.created_at)
            for q in queued or []
        ],
        answering=chat_runs.is_answering(chat.id),
        paused=paused,
    )


async def _full_chat_out(session: AsyncSession, chat: Chat) -> ChatOut:
    queued = list(
        (
            await session.execute(
                select(QueuedMessage)
                .where(QueuedMessage.chat_id == chat.id)
                .order_by(QueuedMessage.first.desc(), QueuedMessage.id)
            )
        ).scalars()
    )
    paused = bool(queued) and (
        await session.execute(
            select(PendingAction.id)
            .where(
                PendingAction.chat_id == chat.id,
                PendingAction.status == ActionStatus.PENDING.value,
            )
            .limit(1)
        )
    ).first() is not None
    return _chat_out(chat, queued, paused)


async def _load(session: AsyncSession, chat_id: uuid.UUID) -> Chat:
    chat = (
        await session.execute(
            select(Chat)
            .where(Chat.id == chat_id)
            .options(selectinload(Chat.messages))
            # Re-read the messages even when the chat is already in this
            # session (reply() reloads it after adding the question).
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    return chat


# --- endpoints -----------------------------------------------------------------


@router.get("", response_model=list[ChatSummary])
async def list_chats(
    q: str | None = Query(None, max_length=200, description="Search titles and messages"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_db),
) -> list[ChatSummary]:
    """Chats, most recently active first."""
    last_id = (
        select(func.max(ChatMessage.id))
        .where(ChatMessage.chat_id == Chat.id)
        .correlate(Chat)
        .scalar_subquery()
    )
    count = (
        select(func.count(ChatMessage.id))
        .where(ChatMessage.chat_id == Chat.id)
        .correlate(Chat)
        .scalar_subquery()
    )
    query = select(Chat, last_id.label("last_id"), count.label("count")).order_by(
        Chat.updated_at.desc()
    )
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        in_messages = (
            select(ChatMessage.id)
            .where(ChatMessage.chat_id == Chat.id, ChatMessage.content.ilike(pattern))
            .correlate(Chat)
            .exists()
        )
        query = query.where(or_(Chat.title.ilike(pattern), in_messages))
    rows = (await session.execute(query.limit(limit).offset(offset))).all()

    last_ids = [row.last_id for row in rows if row.last_id is not None]
    previews: dict[int, str] = {}
    if last_ids:
        for message_id, content in (
            await session.execute(
                select(ChatMessage.id, ChatMessage.content).where(ChatMessage.id.in_(last_ids))
            )
        ).all():
            previews[message_id] = " ".join(content.split())[:140]

    return [
        ChatSummary(
            id=chat.id,
            title=chat.title,
            model=chat.model,
            preview=previews.get(last_message, ""),
            message_count=message_count,
            created_at=chat.created_at,
            updated_at=chat.updated_at,
        )
        for chat, last_message, message_count in rows
    ]


@router.post("", response_model=ChatOut, status_code=201)
async def create_chat(body: ChatCreate, session: AsyncSession = Depends(get_db)) -> ChatOut:
    chat = Chat(title=(body.title or "").strip() or "New chat", model=body.model)
    session.add(chat)
    await session.commit()
    return _chat_out(await _load(session, chat.id))


@router.get("/{chat_id}", response_model=ChatOut)
async def get_chat(chat_id: uuid.UUID, session: AsyncSession = Depends(get_db)) -> ChatOut:
    return await _full_chat_out(session, await _load(session, chat_id))


@router.patch("/{chat_id}", response_model=ChatOut)
async def rename_chat(
    chat_id: uuid.UUID, body: ChatPatch, session: AsyncSession = Depends(get_db)
) -> ChatOut:
    chat = await _load(session, chat_id)
    chat.title = body.title.strip()
    await session.commit()
    return _chat_out(chat)


@router.delete("/{chat_id}", status_code=204)
async def delete_chat(chat_id: uuid.UUID, session: AsyncSession = Depends(get_db)) -> None:
    chat = await _load(session, chat_id)
    chat_runs.forget(chat_id)
    await session.delete(chat)
    await session.commit()


@router.post("/{chat_id}/uploads", response_model=ChatMessageOut, status_code=201)
async def add_upload_note(
    chat_id: uuid.UUID, body: UploadNote, session: AsyncSession = Depends(get_db)
) -> ChatMessageOut:
    """Record files sent from this chat, so the chat still shows them later."""
    chat = await _load(session, chat_id)
    message = ChatMessage(
        chat_id=chat.id,
        role="user",
        kind="upload",
        content=body.note.strip(),
        meta={"files": body.files, "file_ids": [str(i) for i in body.file_ids]},
    )
    session.add(message)
    if chat.title == "New chat":
        chat.title = chat_service.title_from(body.note) if body.note.strip() else "Uploads"
    chat.updated_at = chat_service.now_local()
    await session.commit()
    return _message_out(message)


@router.post("/{chat_id}/messages", response_model=QueuedOut, status_code=201)
async def send_message(chat_id: uuid.UUID, body: SendRequest) -> QueuedOut:
    """Queue a message; it's answered after what's already queued (or
    right away). Follow the answers with ``GET /{chat_id}/events``."""
    queued = await chat_runs.enqueue(
        chat_id,
        content=body.content.strip(),
        model=body.model,
        use_files=body.use_files,
        filters=body.filters.model_dump(exclude_none=True) if body.filters else None,
        interrupt=body.interrupt,
    )
    return QueuedOut(id=queued.id, content=queued.content, created_at=queued.created_at)


@router.delete("/{chat_id}/queue/{queued_id}", status_code=204)
async def remove_queued(chat_id: uuid.UUID, queued_id: int) -> None:
    """Take a message out of the queue before Silva gets to it."""
    if not await chat_runs.remove_queued(chat_id, queued_id):
        raise HTTPException(status_code=404, detail="Not in the queue (already answered?)")


@router.post("/{chat_id}/stop")
async def stop_answer(chat_id: uuid.UUID) -> dict[str, bool]:
    """Stop the running answer (saved as far as it got); the queue goes on."""
    return {"stopped": chat_runs.stop(chat_id)}


@router.get("/{chat_id}/events")
async def follow_chat(chat_id: uuid.UUID, session: AsyncSession = Depends(get_db)) -> StreamingResponse:
    """SSE: the running answer from its start, then every queued one, each
    between ``event: run`` and ``event: run_end``; ``event: idle`` when the
    queue is empty. Disconnecting changes nothing for the answers."""
    await _load(session, chat_id)
    return llm_routes.sse_response(chat_runs.follow_chat(chat_id))


@router.post("/{chat_id}/reply")
async def reply(chat_id: uuid.UUID, body: ReplyRequest) -> StreamingResponse:
    """Queue the user's message and stream its answer (see module docs)."""
    queued = await chat_runs.enqueue(
        chat_id,
        content=body.content.strip(),
        model=body.model,
        use_files=body.use_files,
        filters=body.filters.model_dump(exclude_none=True) if body.filters else None,
    )
    run = chat_runs._state(chat_id).run_for(chat_runs.queued_key(queued.id))
    return llm_routes.sse_response(chat_runs.follow_run(run))


class ContinueRequest(BaseModel):
    action_id: uuid.UUID


@router.post("/{chat_id}/continue")
async def continue_answer(
    chat_id: uuid.UUID, body: ContinueRequest, session: AsyncSession = Depends(get_db)
) -> StreamingResponse:
    """Follow the rest of the answer that stopped for an action.

    Confirming or cancelling the action already continues the answer on
    the server; this streams it (and starts it, when that didn't happen).
    The model gets the chat as before plus its own tool calls of that
    answer and the action's outcome (done, failed or cancelled) — and may
    propose the next change.
    """
    action = await session.get(PendingAction, body.action_id)
    if action is None or action.chat_id != chat_id:
        raise HTTPException(status_code=404, detail="Action not found in this chat")
    if action.status == ActionStatus.PENDING.value:
        raise HTTPException(status_code=409, detail="Confirm or cancel the action first")
    run = chat_runs.request_continue(chat_id, action.id)
    return llm_routes.sse_response(chat_runs.follow_run(run))
