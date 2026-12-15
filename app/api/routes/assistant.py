"""Pending actions (confirm / edit / cancel) and personal memories."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import database
from app.core.database import get_db
from app.models.assistant import ActionStatus, Memory, PendingAction
from app.services import actions as action_service
from app.services import chat_runs
from app.services import memory as memory_service
from app.services.tools import ToolError

router = APIRouter(tags=["assistant"])


class ActionOut(BaseModel):
    id: uuid.UUID
    tool: str
    summary: str
    status: str
    args: dict[str, Any]
    result: dict[str, Any] | None
    chat_id: uuid.UUID | None
    file_id: uuid.UUID | None
    created_at: datetime
    resolved_at: datetime | None


def _out(action: PendingAction) -> ActionOut:
    return ActionOut(
        id=action.id,
        tool=action.tool,
        summary=action.summary,
        status=action.status,
        args=action.args or {},
        result=action.result,
        chat_id=action.chat_id,
        file_id=action.file_id,
        created_at=action.created_at,
        resolved_at=action.resolved_at,
    )


class ConfirmRequest(BaseModel):
    #: Changed fields from the card's Edit form (merged into the arguments).
    args: dict[str, Any] | None = None


@router.get("/api/actions", response_model=list[ActionOut])
async def list_actions(
    status: str = Query(ActionStatus.PENDING.value),
    suggestions_only: bool = Query(
        False, description="Only actions not proposed in a chat (e.g. deadlines from files)"
    ),
    file_id: uuid.UUID | None = None,
    limit: int = Query(50, ge=1, le=200),
    session: AsyncSession = Depends(get_db),
) -> list[ActionOut]:
    query = select(PendingAction).where(PendingAction.status == status)
    if suggestions_only:
        query = query.where(PendingAction.chat_id.is_(None))
    if file_id is not None:
        query = query.where(PendingAction.file_id == file_id)
    rows = await session.execute(query.order_by(PendingAction.created_at.desc()).limit(limit))
    return [_out(a) for a in rows.scalars()]


@router.post("/api/actions/{action_id}/confirm", response_model=ActionOut)
async def confirm_action(action_id: uuid.UUID, body: ConfirmRequest | None = None) -> ActionOut:
    """Run the change (with the user's edits). In a chat, the answer that
    proposed it then continues on the server (follow it with
    ``POST /api/chats/{chat_id}/continue`` or ``/events``)."""
    try:
        action = await action_service.confirm(
            database.async_session_factory, action_id, body.args if body else None
        )
    except action_service.ActionNotPending as exc:
        raise HTTPException(status_code=409, detail="This action was already answered") from exc
    if action.chat_id is not None:
        chat_runs.request_continue(action.chat_id, action.id)
    return _out(action)


@router.post("/api/actions/{action_id}/cancel", response_model=ActionOut)
async def cancel_action(action_id: uuid.UUID) -> ActionOut:
    try:
        action = await action_service.cancel(database.async_session_factory, action_id)
    except action_service.ActionNotPending as exc:
        raise HTTPException(status_code=409, detail="This action was already answered") from exc
    if action.chat_id is not None:
        # No answer follows a cancel; messages queued behind the change go on.
        chat_runs.kick(action.chat_id)
    return _out(action)


# --- memories -------------------------------------------------------------------


class MemoryOut(BaseModel):
    id: int
    content: str
    source_chat_id: uuid.UUID | None
    created_at: datetime


class MemoryCreate(BaseModel):
    content: str = Field(min_length=1, max_length=memory_service.MAX_MEMORY_CHARS)


def _memory_out(memory: Memory) -> MemoryOut:
    return MemoryOut(
        id=memory.id,
        content=memory.content,
        source_chat_id=memory.source_chat_id,
        created_at=memory.created_at,
    )


@router.get("/api/memories", response_model=list[MemoryOut])
async def list_memories(session: AsyncSession = Depends(get_db)) -> list[MemoryOut]:
    rows = await session.execute(select(Memory).order_by(Memory.created_at.desc()))
    return [_memory_out(m) for m in rows.scalars()]


@router.post("/api/memories", response_model=MemoryOut, status_code=201)
async def add_memory(body: MemoryCreate, session: AsyncSession = Depends(get_db)) -> MemoryOut:
    try:
        memory = await memory_service.add_memory(session, body.content)
    except ToolError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _memory_out(memory)


@router.delete("/api/memories/{memory_id}", status_code=204)
async def delete_memory(memory_id: int, session: AsyncSession = Depends(get_db)) -> None:
    memory = await session.get(Memory, memory_id)
    if memory is None:
        raise HTTPException(status_code=404, detail="Memory not found")
    await session.delete(memory)
    await session.commit()
