"""Running or cancelling a pending action after the user's answer."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.assistant import ActionStatus, PendingAction
from app.models.chats import ChatMessage
from app.services import tools as tool_registry
from app.services.tools import ToolContext, ToolError

logger = logging.getLogger(__name__)

STATUS_LABEL = {
    ActionStatus.PENDING.value: "waiting for confirmation",
    ActionStatus.DONE.value: "confirmed and done",
    ActionStatus.CANCELLED.value: "cancelled by the user",
    ActionStatus.FAILED.value: "failed",
}


class ActionNotPending(Exception):
    """The action was already answered (or does not exist)."""


def message_content(action: PendingAction) -> str:
    """How an action shows up in the chat history the model reads."""
    return f"[Proposed change — {STATUS_LABEL.get(action.status, action.status)}] {action.summary}"


def action_meta(action: PendingAction) -> dict[str, Any]:
    return {
        "action": {
            "id": str(action.id),
            "tool": action.tool,
            "summary": action.summary,
            "status": action.status,
            "args": action.args,
            "error": (action.result or {}).get("error") if action.result else None,
        }
    }


async def _sync_message(session: AsyncSession, action: PendingAction) -> None:
    if action.message_id is None:
        return
    message = await session.get(ChatMessage, action.message_id)
    if message is not None:
        message.content = message_content(action)
        message.meta = {**(message.meta or {}), **action_meta(action)}


async def confirm(
    session_factory: async_sessionmaker[AsyncSession],
    action_id: uuid.UUID,
    edited_args: dict[str, Any] | None = None,
) -> PendingAction:
    """Run the action's tool (with the user's edits) and record the outcome."""
    async with session_factory() as session:
        action = await session.get(PendingAction, action_id, with_for_update=True)
        if action is None or action.status != ActionStatus.PENDING.value:
            raise ActionNotPending(str(action_id))
        args = {**action.args, **(edited_args or {})}
        tool = tool_registry.get(action.tool)
        if tool is None:
            result: dict[str, Any] = {"error": f"Unknown tool {action.tool!r}"}
            status = ActionStatus.FAILED.value
        else:
            ctx = ToolContext(session_factory=session_factory, chat_id=action.chat_id)
            try:
                value = await tool.run(ctx, args)
                result = value if isinstance(value, dict) else {"result": value}
                status = ActionStatus.DONE.value
            except ToolError as exc:
                result, status = {"error": str(exc)}, ActionStatus.FAILED.value
            except Exception as exc:  # noqa: BLE001
                logger.exception("Action %s (%s) failed", action.id, action.tool)
                result = {"error": f"The action failed ({type(exc).__name__}: {exc})"}
                status = ActionStatus.FAILED.value
        if edited_args:
            action.args = args
            action.summary = tool.describe(args) if tool else action.summary
        action.result = result
        action.status = status
        action.resolved_at = datetime.now(timezone.utc)
        await _sync_message(session, action)
        await session.commit()
        logger.info("Action %s (%s) → %s", action.id, action.tool, status)
        return action


async def cancel(
    session_factory: async_sessionmaker[AsyncSession], action_id: uuid.UUID
) -> PendingAction:
    async with session_factory() as session:
        action = await session.get(PendingAction, action_id, with_for_update=True)
        if action is None or action.status != ActionStatus.PENDING.value:
            raise ActionNotPending(str(action_id))
        action.status = ActionStatus.CANCELLED.value
        action.resolved_at = datetime.now(timezone.utc)
        await _sync_message(session, action)
        await session.commit()
        return action


def result_message(action: PendingAction) -> dict[str, Any]:
    """The tool result the model gets when its answer continues."""
    import json

    if action.status == ActionStatus.CANCELLED.value:
        content = "The user cancelled this; nothing was changed."
    elif action.status == ActionStatus.FAILED.value:
        content = f"Error: {(action.result or {}).get('error', 'failed')}"
    else:
        content = json.dumps(action.result or {"ok": True}, default=str, ensure_ascii=False)
    return {
        "role": "tool",
        "tool_call_id": action.tool_call_id or "",
        "name": action.tool,
        "content": content,
    }
