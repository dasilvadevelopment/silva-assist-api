"""Personal memory: facts about the user that Silva keeps across chats.

Facts are only stored through the ``remember`` tool (after the user
confirmed it) or the API. Every chat's system prompt includes them — all
of them while there are few, otherwise the ones most similar to the
user's latest message.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.assistant import Memory
from app.services import embeddings
from app.services.tools import Tool, ToolContext, ToolError, obj, register

logger = logging.getLogger(__name__)

MAX_MEMORY_CHARS = 500


async def _embed(text: str) -> list[float] | None:
    try:
        vectors = await asyncio.to_thread(embeddings.get_embedder().embed_passages, [text])
    except embeddings.EmbeddingError as exc:
        logger.warning("Memory not embedded (it is still used while there are few): %s", exc)
        return None
    return vectors[0]


async def add_memory(
    session: AsyncSession, content: str, source_chat_id: uuid.UUID | None = None
) -> Memory:
    content = " ".join(content.split())[:MAX_MEMORY_CHARS]
    if not content:
        raise ToolError("Nothing to remember")
    memory = Memory(
        content=content, source_chat_id=source_chat_id, embedding=await _embed(content)
    )
    session.add(memory)
    await session.commit()
    return memory


async def relevant(session: AsyncSession, text: str) -> list[Memory]:
    """The memories to put in the system prompt for a message ``text``."""
    settings = get_settings()
    total = (await session.execute(select(func.count(Memory.id)))).scalar_one()
    if total == 0:
        return []
    if total <= settings.memory_prompt_all or not text.strip():
        rows = await session.execute(
            select(Memory).order_by(Memory.created_at).limit(settings.memory_prompt_all)
        )
        return list(rows.scalars())
    try:
        vector = await asyncio.to_thread(embeddings.get_embedder().embed_query, text)
    except embeddings.EmbeddingError:
        rows = await session.execute(
            select(Memory).order_by(Memory.created_at.desc()).limit(settings.memory_prompt_top)
        )
        return list(rows.scalars())
    rows = await session.execute(
        select(Memory)
        .where(Memory.embedding.is_not(None))
        .order_by(Memory.embedding.cosine_distance(vector))
        .limit(settings.memory_prompt_top)
    )
    return list(rows.scalars())


def prompt_block(memories: list[Memory]) -> str | None:
    if not memories:
        return None
    lines = ["What you know about the user (from earlier; use it when relevant):"]
    lines.extend(f"- [{m.id}] {m.content}" for m in memories)
    return "\n".join(lines)


# --- tools --------------------------------------------------------------------


async def _remember(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        memory = await add_memory(session, str(args.get("fact") or ""), ctx.chat_id)
    return {"remembered": memory.content, "memory_id": memory.id}


async def _forget(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    try:
        memory_id = int(args.get("memory_id"))
    except (TypeError, ValueError) as exc:
        raise ToolError("memory_id must be the number shown in [brackets]") from exc
    async with ctx.session_factory() as session:
        memory = await session.get(Memory, memory_id)
        if memory is None:
            raise ToolError(f"There is no memory {memory_id}")
        content = memory.content
        await session.delete(memory)
        await session.commit()
    return {"forgotten": content}


async def _list(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        rows = await session.execute(select(Memory).order_by(Memory.created_at))
        return {"memories": [{"id": m.id, "fact": m.content} for m in rows.scalars()]}


register(
    Tool(
        name="remember",
        description=(
            "Store a lasting fact about the user for future chats (preferences, "
            "important dates, people, things they own). Use when the user asks you "
            "to remember something, or states a durable fact they will want you to "
            "know later. Write it as one short sentence in the user's language."
        ),
        parameters=obj({"fact": {"type": "string"}}, ["fact"]),
        run=_remember,
        confirm=True,
        summarize=lambda a: f"Remember: {a.get('fact', '')}",
        label="Remembering…",
    )
)

register(
    Tool(
        name="forget",
        description="Delete one stored memory by its id (the number in [brackets]).",
        parameters=obj({"memory_id": {"type": "integer"}}, ["memory_id"]),
        run=_forget,
        confirm=True,
        destructive=True,
        summarize=lambda a: f"Forget memory #{a.get('memory_id')}",
        label="Forgetting…",
    )
)

register(
    Tool(
        name="list_memories",
        description="List everything you remember about the user, with ids.",
        parameters=obj({}),
        run=_list,
        label="Checking what I remember…",
    )
)
