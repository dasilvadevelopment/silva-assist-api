"""Background scheduler: todo/event reminders and the daily briefing.

One asyncio task, started in the app's lifespan, wakes every minute:

- **Reminders**: a todo with a due time is reminded at that time; a
  date-only todo at ``REMINDER_DATE_ONLY_TIME`` on its day; a timed event
  ``EVENT_REMINDER_MINUTES`` before it starts. A reminder missed by more
  than ``REMINDER_GRACE_MINUTES`` (the API was down) is skipped. Each
  reminder has a key including its time, so moving a todo reminds again.
- **Briefing**: at ``BRIEFING_TIME`` the day's briefing is written and
  sent (up to three hours late, e.g. after a restart).

The timing rules are pure functions (:func:`reminders_due`,
:func:`briefing_due`) so they can be tested without a clock.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.models.assistant import PushDevice
from app.services import insights, planner, push
from app.services.push import Notification

logger = logging.getLogger(__name__)

TICK_SECONDS = 60
#: CalDAV is asked again after this long (todos added in the app are seen sooner).
REFRESH_SECONDS = 120
BRIEFING_GRACE = timedelta(hours=3)


def _clock(value: str, default: time) -> time:
    try:
        hours, minutes = (int(part) for part in value.split(":"))
        return time(hours, minutes)
    except (ValueError, AttributeError):
        return default


def _as_local(value: date | datetime, zone: ZoneInfo) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(zone)
    return datetime.combine(value, time(0, 0), tzinfo=zone)


def reminders_due(
    todos: list[planner.TodoItem],
    events: list[planner.EventItem],
    now: datetime,
    settings: Settings,
) -> list[Notification]:
    """The reminders whose moment is now (within the grace period)."""
    zone = ZoneInfo(settings.timezone)
    now = now.astimezone(zone)
    grace = timedelta(minutes=settings.reminder_grace_minutes)
    date_only_at = _clock(settings.reminder_date_only_time, time(9, 0))
    due: list[Notification] = []

    for todo in todos:
        if todo.completed or todo.due is None:
            continue
        if isinstance(todo.due, datetime):
            fire_at = todo.due.astimezone(zone)
            when = f"due {fire_at:%H:%M}"
        else:
            fire_at = datetime.combine(todo.due, date_only_at, tzinfo=zone)
            when = "due today"
        if fire_at <= now < fire_at + grace:
            due.append(
                Notification(
                    key=f"todo:{todo.uid}:{planner.iso(todo.due)}",
                    title=todo.title,
                    body=f"Todo {when}" + (f" — {todo.notes}" if todo.notes else ""),
                    channel="Reminders",
                    url=f"silva://plan?todo={todo.uid}",
                    todo=todo.uid,
                )
            )

    lead = timedelta(minutes=settings.event_reminder_minutes)
    for event in events:
        if event.all_day:
            continue
        start = _as_local(event.start, zone)
        fire_at = start - lead
        if fire_at <= now < fire_at + grace and now < start + grace:
            minutes = max(0, round((start - now).total_seconds() / 60))
            soon = "now" if minutes == 0 else f"in {minutes} min"
            details = " · ".join(
                part for part in (f"{start:%H:%M}", event.location) if part
            )
            due.append(
                Notification(
                    key=f"event:{event.uid}:{start.isoformat()}",
                    title=event.title,
                    body=f"Starts {soon} ({details})",
                    channel="Reminders",
                    url=f"silva://plan?event={event.uid}",
                )
            )
    return due


def briefing_due(now: datetime, settings: Settings) -> date | None:
    """Today's date when the briefing should go out now, else None."""
    if not settings.briefing_time.strip():
        return None
    zone = ZoneInfo(settings.timezone)
    now = now.astimezone(zone)
    at = datetime.combine(now.date(), _clock(settings.briefing_time, time(7, 30)), tzinfo=zone)
    return now.date() if at <= now < at + BRIEFING_GRACE else None


class Scheduler:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory
        self._task: asyncio.Task | None = None
        self._cache: tuple[datetime, list[planner.TodoItem], list[planner.EventItem]] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="silva-scheduler")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        logger.info("Scheduler started (reminders + daily briefing)")
        while True:
            try:
                await self.tick(datetime.now(ZoneInfo(get_settings().timezone)))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Scheduler tick failed")
            await asyncio.sleep(TICK_SECONDS)

    async def _has_targets(self) -> bool:
        async with self.session_factory() as session:
            devices = (await session.execute(select(func.count(PushDevice.id)))).scalar_one()
        return push.configured_targets(devices)

    async def _planner_items(self, now: datetime):
        if self._cache is not None and (now - self._cache[0]).total_seconds() < REFRESH_SECONDS:
            return self._cache[1], self._cache[2]
        todos = await planner.list_todos(due_before=now.date() + timedelta(days=1))
        events = await planner.list_events(now.date(), now.date() + timedelta(days=1))
        self._cache = (now, todos, events)
        return todos, events

    async def tick(self, now: datetime) -> int:
        """One round of checks; returns the number of notifications sent."""
        settings = get_settings()
        if not await self._has_targets():
            return 0
        sent = 0
        if settings.caldav_configured:
            try:
                todos, events = await self._planner_items(now)
            except planner.PlannerError as exc:
                logger.warning("Reminders skipped: %s", exc)
                todos, events = [], []
            for notification in reminders_due(todos, events, now, settings):
                sent += 1 if await push.notify(self.session_factory, notification) else 0

        day = briefing_due(now, settings)
        if day is not None:
            key = f"briefing:{day.isoformat()}"
            async with self.session_factory() as session:
                done = await push.already_sent(session, key)
            if not done:
                briefing = await insights.build_briefing(self.session_factory, day)
                sent += 1 if await push.notify(
                    self.session_factory,
                    Notification(
                        key=key,
                        title=f"Good morning — {day:%A} {day.day} {day:%B}",
                        body=briefing["text"],
                        channel="Briefing",
                        url="silva://",
                    ),
                ) else 0
        return sent

    def invalidate(self) -> None:
        """Forget the cached todos/events (after a change in the app)."""
        self._cache = None


_scheduler: Scheduler | None = None


def get_scheduler(session_factory: async_sessionmaker[AsyncSession]) -> Scheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = Scheduler(session_factory)
    return _scheduler
