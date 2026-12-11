"""The daily briefing and the spending overview."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.llm import LLMUpstreamError, chat_completion
from app.models.assistant import ActionStatus, KeyValue, PendingAction
from app.models.files import File, FileStatus
from app.services import planner
from app.services.tools import Tool, ToolContext, ToolError, obj, register

logger = logging.getLogger(__name__)

COUNTED = (FileStatus.DONE.value, FileStatus.NEEDS_REVIEW.value)


def today_local() -> date:
    return datetime.now(ZoneInfo(get_settings().timezone)).date()


def _month_start(day: date) -> date:
    return day.replace(day=1)


def _add_months(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _money(value: Decimal | None) -> float:
    return float(value or 0)


# --- spending -------------------------------------------------------------------


def _category_condition(category: str | None):
    if not category:
        return None
    category = category.strip().strip("/")
    return or_(File.category == category, File.category.startswith(f"{category}/", autoescape=True))


async def spending(
    session: AsyncSession, months: int = 6, category: str | None = None, end: date | None = None
) -> dict[str, Any]:
    """Totals per month (oldest first) and per category for the last two months.

    Based on each file's document date and total; amounts in different
    currencies are added up as they are.
    """
    end_month = _month_start(end or today_local())
    first = _add_months(end_month, -(months - 1))
    stop = _add_months(end_month, 1)
    conditions = [
        File.status.in_(COUNTED),
        File.total_amount.is_not(None),
        File.document_date >= first,
        File.document_date < stop,
    ]
    by_category = _category_condition(category)
    if by_category is not None:
        conditions.append(by_category)

    month = func.to_char(File.document_date, "YYYY-MM")
    rows = (
        await session.execute(
            select(month, func.sum(File.total_amount), func.count(File.id))
            .where(*conditions)
            .group_by(month)
        )
    ).all()
    found = {value: (total, count) for value, total, count in rows}
    month_list = []
    cursor = first
    while cursor < stop:
        key = cursor.strftime("%Y-%m")
        total, count = found.get(key, (None, 0))
        month_list.append({"month": key, "total": round(_money(total), 2), "count": count})
        cursor = _add_months(cursor, 1)

    async def categories_for(start: date) -> list[dict[str, Any]]:
        top = func.split_part(File.category, "/", 1) if not category else File.category
        result = (
            await session.execute(
                select(top, func.sum(File.total_amount), func.count(File.id))
                .where(
                    *conditions[:2],
                    *([by_category] if by_category is not None else []),
                    File.document_date >= start,
                    File.document_date < _add_months(start, 1),
                )
                .group_by(top)
                .order_by(func.sum(File.total_amount).desc())
            )
        ).all()
        return [
            {"category": value or "unsorted", "total": round(_money(total), 2), "count": count}
            for value, total, count in result
        ]

    currencies = (
        await session.execute(
            select(File.currency).where(*conditions, File.currency.is_not(None)).distinct()
        )
    ).scalars().all()
    previous = _add_months(end_month, -1)
    return {
        "category": category,
        "currencies": sorted({c.upper() for c in currencies}),
        "months": month_list,
        "current": {
            "month": end_month.strftime("%Y-%m"),
            "total": month_list[-1]["total"],
            "by_category": await categories_for(end_month),
        },
        "previous": {
            "month": previous.strftime("%Y-%m"),
            "total": month_list[-2]["total"] if len(month_list) > 1 else 0.0,
            "by_category": await categories_for(previous),
        },
    }


async def spent_on(session: AsyncSession, day: date) -> dict[str, Any]:
    total, count = (
        await session.execute(
            select(func.sum(File.total_amount), func.count(File.id)).where(
                File.status.in_(COUNTED), File.total_amount.is_not(None), File.document_date == day
            )
        )
    ).one()
    return {"date": day.isoformat(), "total": round(_money(total), 2), "count": count}


# --- briefing -------------------------------------------------------------------

BRIEFING_PROMPT = """\
You are Silva, the user's personal assistant. Write their morning \
briefing from the facts below: a short, friendly paragraph (at most ~90 \
words, no lists, no headings), in {language}. Mention the day's \
appointments with their times, what is due or overdue, and anything \
waiting for them in the app. If there is little going on, say so \
briefly. Do not invent anything that is not in the facts.\
"""


async def briefing_facts(session: AsyncSession, day: date | None = None) -> dict[str, Any]:
    day = day or today_local()
    facts: dict[str, Any] = {"date": day.isoformat(), "weekday": day.strftime("%A")}
    if get_settings().caldav_configured:
        try:
            events = await planner.list_events(day, day)
            facts["events_today"] = [
                {
                    "title": e.title,
                    "time": "all day" if e.all_day else planner.local(e.start).strftime("%H:%M"),  # type: ignore[union-attr]
                    "location": e.location,
                }
                for e in events
            ]
            todos = await planner.list_todos(due_before=day)
            facts["todos_due_today"] = [t.title for t in todos if not t.overdue]
            facts["todos_overdue"] = [t.title for t in todos if t.overdue]
        except planner.PlannerError as exc:
            facts["calendar_error"] = str(exc)
    facts["files_waiting_for_input"] = (
        await session.execute(
            select(func.count(File.id)).where(File.status == FileStatus.NEEDS_REVIEW.value)
        )
    ).scalar_one()
    facts["suggestions_waiting"] = [
        summary
        for summary in (
            await session.execute(
                select(PendingAction.summary).where(
                    PendingAction.status == ActionStatus.PENDING.value,
                    PendingAction.chat_id.is_(None),
                )
            )
        ).scalars()
    ]
    yesterday = await spent_on(session, day - timedelta(days=1))
    if yesterday["count"]:
        facts["spent_yesterday"] = yesterday
    if get_settings().mail_accounts:
        from app.services import mail

        mail_facts = await mail.briefing_facts(session)
        if mail_facts["important_mail_last_24h"]:
            facts.update(mail_facts)
    return facts


def fallback_text(facts: dict[str, Any]) -> str:
    parts = [f"Good morning! Today is {facts['weekday']}."]
    events = facts.get("events_today") or []
    if events:
        parts.append(
            "On the calendar: "
            + ", ".join(f"{e['title']} ({e['time']})" for e in events)
            + "."
        )
    if facts.get("todos_overdue"):
        parts.append(f"Overdue: {', '.join(facts['todos_overdue'])}.")
    if facts.get("todos_due_today"):
        parts.append(f"Due today: {', '.join(facts['todos_due_today'])}.")
    waiting = facts.get("files_waiting_for_input") or 0
    if waiting:
        parts.append(f"{waiting} file(s) need your input.")
    if facts.get("suggestions_waiting"):
        parts.append(f"{len(facts['suggestions_waiting'])} suggestion(s) from your files to confirm.")
    if len(parts) == 1:
        parts.append("Nothing on the agenda — enjoy your day.")
    return " ".join(parts)


async def build_briefing(
    session_factory: async_sessionmaker[AsyncSession],
    day: date | None = None,
    *,
    refresh: bool = False,
) -> dict[str, Any]:
    """Today's briefing, written by the LLM and kept for the rest of the day."""
    day = day or today_local()
    cache_key = f"briefing:{day.isoformat()}"
    async with session_factory() as session:
        if not refresh:
            cached = await session.get(KeyValue, cache_key)
            if cached is not None:
                return cached.value
        facts = await briefing_facts(session, day)

    settings = get_settings()
    text: str
    try:
        text = (
            await chat_completion(
                [
                    {
                        "role": "system",
                        "content": BRIEFING_PROMPT.format(language=settings.briefing_language),
                    },
                    {"role": "user", "content": str(facts)},
                ],
                model=settings.llm_default_model,
            )
        ).strip()
    except LLMUpstreamError as exc:
        logger.warning("Briefing written without the LLM: %s", exc)
        text = ""
    text = text or fallback_text(facts)
    value = {"date": day.isoformat(), "text": text, "facts": facts}
    async with session_factory() as session:
        stored = await session.get(KeyValue, cache_key)
        if stored is None:
            session.add(KeyValue(key=cache_key, value=value))
        else:
            stored.value = value
        await session.commit()
    return value


# --- tools ------------------------------------------------------------------------


async def _get_briefing(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        return await briefing_facts(session)


async def _get_spending(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    end = None
    if args.get("month"):
        try:
            end = date.fromisoformat(f"{str(args['month'])[:7]}-01")
        except ValueError as exc:
            raise ToolError("month must look like 2026-11") from exc
    months = max(1, min(int(args.get("months") or 3), 24))
    async with ctx.session_factory() as session:
        return await spending(session, months, args.get("category") or None, end)


register(
    Tool(
        name="get_briefing",
        description=(
            "Today's overview: appointments, todos due or overdue, files waiting for the "
            "user's input and suggestions to confirm. Use for 'what's on today?' or "
            "'give me my briefing'."
        ),
        parameters=obj({}),
        run=_get_briefing,
        label="Putting your day together…",
    )
)

register(
    Tool(
        name="get_spending",
        description=(
            "Spending from the user's bills/receipts/invoices: totals per month and per "
            "category for the chosen month and the one before. Use for 'how much did I "
            "spend on restaurants this month?'."
        ),
        parameters=obj(
            {
                "category": {
                    "type": "string",
                    "description": "Category path, e.g. 'bills' or 'bills/restaurant'.",
                },
                "month": {"type": "string", "description": "YYYY-MM; default this month."},
                "months": {"type": "integer", "description": "How many months back (default 3)."},
            }
        ),
        run=_get_spending,
        label="Adding up your spending…",
    )
)
