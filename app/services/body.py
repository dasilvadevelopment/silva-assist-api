"""Watch data (Garmin → Health Connect → the app → here): one row per day
with sleep, steps, heart rate, calories and watch workouts, plus synced
weigh-ins (a manual weigh-in of the same day always wins)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.health import BodyDaily, BodyWeight
from app.services.planner import today
from app.services.tools import Tool, ToolContext, ToolError, obj, register

DAILY_FIELDS = (
    "steps",
    "distance_m",
    "active_kcal",
    "total_kcal",
    "resting_hr",
    "avg_hr",
    "max_hr",
    "sleep_minutes",
    "sleep_deep",
    "sleep_light",
    "sleep_rem",
    "sleep_awake",
)
INT_FIELDS = {"steps", "resting_hr", "avg_hr", "max_hr", "sleep_minutes", "sleep_deep", "sleep_light", "sleep_rem", "sleep_awake"}


class BodyError(Exception):
    pass


def _day(value: Any) -> date:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        raise BodyError(f"day must look like 2026-12-01, got {value!r}") from exc


def _when(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _number(key: str, value: Any) -> float | int | None:
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return int(round(number)) if key in INT_FIELDS else round(number, 1)


async def save_days(session: AsyncSession, days: list[dict[str, Any]]) -> int:
    """Upsert days; a field the phone didn't send keeps its old value."""
    saved = 0
    for item in days:
        when = _day(item.get("day"))
        row = await session.get(BodyDaily, when)
        if row is None:
            row = BodyDaily(day=when, exercises=[])
            session.add(row)
        for key in DAILY_FIELDS:
            if key in item:
                value = _number(key, item.get(key))
                if value is not None:
                    setattr(row, key, value)
        for key in ("sleep_start", "sleep_end"):
            if item.get(key):
                setattr(row, key, _when(item[key]))
        if isinstance(item.get("exercises"), list):
            row.exercises = [
                {
                    "type": str(e.get("type") or "workout")[:50],
                    "start": str(e.get("start") or "")[:40],
                    "minutes": _number("minutes", e.get("minutes")),
                    "kcal": _number("kcal", e.get("kcal")),
                }
                for e in item["exercises"][:20]
                if isinstance(e, dict)
            ]
        saved += 1
    await session.commit()
    return saved


async def save_weights(session: AsyncSession, weights: list[dict[str, Any]]) -> int:
    saved = 0
    for item in weights:
        when = _day(item.get("day"))
        kg = _number("weight", item.get("weight_kg"))
        if kg is None or not 20 <= kg <= 400:
            continue
        row = await session.get(BodyWeight, when)
        if row is not None and row.source != "health_connect":
            continue  # the user's own weigh-in wins
        if row is None:
            row = BodyWeight(day=when, weight_kg=kg, source="health_connect")
            session.add(row)
        row.weight_kg = kg
        fat = _number("fat", item.get("body_fat_pct"))
        if fat is not None and 2 <= fat <= 70:
            row.body_fat_pct = fat
        saved += 1
    await session.commit()
    return saved


def day_dict(row: BodyDaily) -> dict[str, Any]:
    return {
        "day": row.day.isoformat(),
        **{key: getattr(row, key) for key in DAILY_FIELDS},
        "sleep_start": row.sleep_start.isoformat() if row.sleep_start else None,
        "sleep_end": row.sleep_end.isoformat() if row.sleep_end else None,
        "exercises": row.exercises or [],
    }


async def recent_days(session: AsyncSession, days: int = 14) -> list[dict[str, Any]]:
    since = today() - timedelta(days=days - 1)
    rows = (
        await session.execute(select(BodyDaily).where(BodyDaily.day >= since).order_by(BodyDaily.day))
    ).scalars()
    return [day_dict(r) for r in rows]


def averages(days: list[dict[str, Any]]) -> dict[str, float | None]:
    result: dict[str, float | None] = {}
    for key in ("steps", "sleep_minutes", "resting_hr", "active_kcal"):
        values = [d[key] for d in days if d.get(key) is not None]
        result[key] = round(sum(values) / len(values), 1) if values else None
    return result


async def _body_days(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    days = max(1, min(int(args.get("days") or 7), 90))
    async with ctx.session_factory() as session:
        rows = await recent_days(session, days)
    if not rows:
        raise ToolError(
            "No watch data yet: the app syncs it from Health Connect (Garmin Connect "
            "→ Health Connect) when Silva is opened."
        )
    return {"days": rows, "averages": averages(rows)}


register(
    Tool(
        name="body_days",
        description=(
            "Watch data per day from Garmin (via Health Connect): sleep (minutes, deep/"
            "light/REM/awake, start/end), steps, distance, resting/avg heart rate, "
            "active/total kcal and watch workouts, with averages. days = how many (default 7)."
        ),
        parameters=obj({"days": {"type": "integer"}}),
        run=_body_days,
        label="Reading watch data…",
    )
)
