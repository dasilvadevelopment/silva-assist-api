"""Suggestions from uploaded files: "Pay the Eneco invoice by 20 Dec?".

When the extractor finds a payment deadline, appointment or other due
date on a document, a pending ``add_todo`` (or ``add_event``) action is
created for it — linked to the file and not to a chat. The app shows it
as a card; nothing is added until the user confirms it.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, time
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.models.assistant import ActionStatus, PendingAction
from app.models.files import File
from app.schemas.files import ExtractionResult
from app.services import tools as tool_registry

logger = logging.getLogger(__name__)


def _amount(extraction: ExtractionResult) -> str:
    if extraction.total_amount is None:
        return ""
    currency = extraction.currency or ""
    symbol = "€" if currency.upper() == "EUR" else (f"{currency} " if currency else "")
    return f"{symbol}{extraction.total_amount:.2f}"


def build_suggestion(
    extraction: ExtractionResult, filename: str, today: date
) -> tuple[str, dict[str, Any]] | None:
    """``(tool, args)`` for a document's due date, or None when there is none."""
    if extraction.due_date is None or extraction.due_kind is None:
        return None
    if extraction.due_date < today:
        return None  # already past: nothing useful to suggest
    who = extraction.merchant or ""
    amount = _amount(extraction)
    notes = f"From the file {filename}" + (f" — {extraction.summary}" if extraction.summary else "")

    if extraction.due_kind == "appointment":
        title = extraction.due_title or who or (extraction.summary or "Appointment")[:80]
        start: str = extraction.due_date.isoformat()
        args: dict[str, Any] = {"title": title, "start": start, "notes": notes}
        if extraction.due_time:
            hour, minute = (int(part) for part in extraction.due_time.split(":"))
            args["start"] = datetime.combine(extraction.due_date, time(hour, minute)).strftime(
                "%Y-%m-%dT%H:%M"
            )
            args["duration_minutes"] = 60
        if extraction.address:
            args["location"] = extraction.address
        return "add_event", args

    if extraction.due_title:
        title = extraction.due_title
    elif extraction.due_kind == "payment":
        title = " ".join(part for part in ("Pay", who, amount) if part)
    else:
        title = f"Deadline: {who or (extraction.summary or filename)[:60]}"
    if extraction.due_kind == "payment" and amount and amount not in title:
        title = f"{title} ({amount})"
    return "add_todo", {"title": title, "due": extraction.due_date.isoformat(), "notes": notes}


async def suggest_from_extraction(
    session_factory: async_sessionmaker[AsyncSession],
    file_id: str | uuid.UUID,
    extraction: ExtractionResult,
) -> PendingAction | None:
    """Create the suggestion for a processed file (at most one per file)."""
    from zoneinfo import ZoneInfo

    if not get_settings().caldav_configured:
        return None
    today = datetime.now(ZoneInfo(get_settings().timezone)).date()
    async with session_factory() as session:
        record = await session.get(File, file_id)
        if record is None:
            return None
        suggestion = build_suggestion(extraction, record.original_filename, today)
        if suggestion is None:
            return None
        existing = (
            await session.execute(
                select(PendingAction.id).where(PendingAction.file_id == record.id).limit(1)
            )
        ).first()
        if existing is not None:
            return None  # suggested before (e.g. on a reprocess)
        tool_name, args = suggestion
        tool = tool_registry.get(tool_name)
        if tool is None:
            return None
        action = PendingAction(
            id=uuid.uuid4(),
            tool=tool_name,
            args=args,
            summary=tool.describe(args),
            status=ActionStatus.PENDING.value,
            file_id=record.id,
        )
        session.add(action)
        await session.commit()
        logger.info("Suggestion for file %s: %s", file_id, action.summary)
        return action
