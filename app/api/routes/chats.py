"""Saved chats: list, open, rename, delete, and reply (streamed).

``POST /api/chats/{id}/reply`` stores the user's message, builds the
model's context on the server (summary + recall from earlier chats + recent
messages, see ``app.services.chats``) and streams the answer as SSE, the
same frames as ``/api/llm/chat`` plus:

- ``event: chat`` first — ``{"chat_id", "title", "user_message_id"}``;
- ``event: recall`` when earlier chats were used —
  ``{"recalled": [{"chat_id", "chat_title", "date"}]}``;
- ``event: sources`` before ``[DONE]`` with ``use_files``.

The answer is saved when the stream ends — also when the app stops it
early (then marked ``stopped``) — and its turn is embedded for recall.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.routes import llm as llm_routes
from app.core import database
from app.core.config import get_settings
from app.core.database import get_db
from app.models.assistant import ActionStatus, PendingAction
from app.models.chats import Chat, ChatMessage
from app.schemas.files import FileFilter
from app.services import actions as actions_service
from app.services import agent
from app.services import chats as chat_service
from app.services.tools import ToolContext

router = APIRouter(prefix="/api/chats", tags=["chats"])

logger = logging.getLogger(__name__)

#: Save tasks still running (kept referenced so they are not collected).
_background: set[asyncio.Task] = set()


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


class ChatOut(BaseModel):
    id: uuid.UUID
    title: str
    model: str | None
    created_at: datetime
    updated_at: datetime
    messages: list[ChatMessageOut]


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


def _chat_out(chat: Chat) -> ChatOut:
    return ChatOut(
        id=chat.id,
        title=chat.title,
        model=chat.model,
        created_at=chat.created_at,
        updated_at=chat.updated_at,
        messages=[_message_out(m) for m in chat.messages],
    )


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


def _event(name: str, payload: dict) -> bytes:
    return f"event: {name}\ndata: {json.dumps(payload, default=str)}\n\n".encode()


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
    return _chat_out(await _load(session, chat_id))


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


def _recall_frames(recalled: list[chat_service.Recalled]) -> list[bytes]:
    if not recalled:
        return []
    return [
        _event(
            "recall",
            {
                "recalled": [
                    {
                        "chat_id": str(r.chat_id),
                        "chat_title": r.chat_title,
                        "date": r.created_at.date().isoformat(),
                    }
                    for r in recalled
                ]
            },
        )
    ]


def _answer_stream(
    *,
    chat_id: uuid.UUID,
    question: str,
    head: list[bytes],
    runner: agent.Agent,
    meta: dict,
) -> StreamingResponse:
    """Stream an answer and save it (also when stopped) when it ends."""

    async def stream() -> AsyncIterator[bytes]:
        collector = chat_service.DeltaCollector()
        finished = False
        try:
            for frame in head:
                yield frame
            async for chunk in runner.stream():
                collector.feed(chunk)
                yield chunk
            finished = True
        finally:
            collector.close()
            sources = runner.ctx.state.sources
            saved_meta = {**meta, **({"sources": sources} if sources else {})}
            action = runner.result.action
            # Runs even when the client stopped the stream (cancellation):
            # the save continues as its own task.
            task = asyncio.create_task(
                chat_service.save_reply(
                    database.async_session_factory,
                    chat_id,
                    question,
                    collector.text,
                    saved_meta or None,
                    stopped=not finished,
                    action_id=action.id if action is not None else None,
                )
            )
            _background.add(task)
            task.add_done_callback(_background.discard)

    return llm_routes.sse_response(stream())


@router.post("/{chat_id}/reply")
async def reply(
    chat_id: uuid.UUID, body: ReplyRequest, session: AsyncSession = Depends(get_db)
) -> StreamingResponse:
    """Add the user's message and stream Silva's answer (see module docs)."""
    chat = await _load(session, chat_id)
    question = body.content.strip()
    user_message = ChatMessage(chat_id=chat.id, role="user", kind="text", content=question)
    session.add(user_message)
    if chat.title == "New chat":
        chat.title = chat_service.title_from(question)
    chat.model = body.model
    chat.updated_at = chat_service.now_local()
    await session.commit()
    chat = await _load(session, chat_id)  # with the new message

    messages, recalled = await chat_service.build_context(session, chat, body.model)
    ctx = ToolContext(session_factory=database.async_session_factory, chat_id=chat.id)
    if body.use_files:
        for source in await llm_routes.prepare_rag(body.model, body.filters, messages, session):
            ctx.state.add_source({"type": "file", **source})

    runner = agent.Agent(model=body.model, messages=messages, ctx=ctx, question=question)
    await runner.start()

    head = [
        _event(
            "chat",
            {"chat_id": str(chat.id), "title": chat.title, "user_message_id": user_message.id},
        ),
        *_recall_frames(recalled),
    ]
    meta: dict = {}
    if recalled:
        meta["recalled"] = [{"chat_id": str(r.chat_id), "chat_title": r.chat_title} for r in recalled]
    return _answer_stream(chat_id=chat.id, question=question, head=head, runner=runner, meta=meta)


class ContinueRequest(BaseModel):
    action_id: uuid.UUID


@router.post("/{chat_id}/continue")
async def continue_answer(
    chat_id: uuid.UUID, body: ContinueRequest, session: AsyncSession = Depends(get_db)
) -> StreamingResponse:
    """Continue the answer that stopped for an action, once it is answered.

    The model gets the chat as before plus its own tool calls of that
    answer and the action's outcome (done, failed or cancelled), and
    streams the rest of its answer — which may propose the next change.
    """
    action = await session.get(PendingAction, body.action_id)
    if action is None or action.chat_id != chat_id:
        raise HTTPException(status_code=404, detail="Action not found in this chat")
    if action.status == ActionStatus.PENDING.value:
        raise HTTPException(status_code=409, detail="Confirm or cancel the action first")
    chat = await _load(session, chat_id)
    model = action.model or chat.model or get_settings().llm_default_model
    exclude = [action.message_id] if action.message_id is not None else []
    messages, _ = await chat_service.build_context(session, chat, model, exclude_ids=exclude)
    turn = [*(action.turn_messages or []), actions_service.result_message(action)]
    messages.extend(turn)

    ctx = ToolContext(session_factory=database.async_session_factory, chat_id=chat.id)
    runner = agent.Agent(
        model=model,
        messages=messages,
        ctx=ctx,
        question=action.question or "",
        turn_messages=turn,
    )
    await runner.start()
    head = [_event("chat", {"chat_id": str(chat.id), "title": chat.title})]
    return _answer_stream(
        chat_id=chat.id, question=action.question or "", head=head, runner=runner, meta={}
    )
