"""Todos and calendar via CalDAV (Nextcloud).

Todos are VTODOs in one task list (``CALDAV_TODO_LIST``, created when
missing), so they sync to the phone through DAVx5 like any other task.
Events are VEVENTs, read from every calendar and added to
``CALDAV_DEFAULT_CALENDAR``. All times are in ``TIMEZONE``.

The ``caldav`` library is synchronous: every call runs in a worker
thread, one at a time.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import caldav
from icalendar import Calendar as ICalendar
from icalendar import Event as IEvent
from icalendar import Todo as ITodo

from app.core.config import get_settings
from app.services.tools import Tool, ToolContext, ToolError, obj, register

logger = logging.getLogger(__name__)

_lock = threading.Lock()


class PlannerError(ToolError):
    """CalDAV is not set up, unreachable, or the item does not exist.

    ``status`` is the HTTP status the API answers with.
    """

    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def tz() -> ZoneInfo:
    return ZoneInfo(get_settings().timezone)


def today() -> date:
    return datetime.now(tz()).date()


# --- dates --------------------------------------------------------------------


def parse_when(value: Any, name: str = "date") -> date | datetime | None:
    """``YYYY-MM-DD`` → date; ``YYYY-MM-DDTHH:MM[:SS][offset]`` → aware datetime."""
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=tz())
    if isinstance(value, date):
        return value
    text = str(value).strip().replace(" ", "T", 1)
    try:
        if "T" not in text:
            return date.fromisoformat(text)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PlannerError(
            f"{name} must look like 2026-12-12 or 2026-12-12T14:30, got {value!r}"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz())
    return parsed.astimezone(tz())


def local(value: date | datetime | None) -> date | datetime | None:
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(tz())
    return value


def human(value: date | datetime | None) -> str:
    """'Fri 12 Dec' / 'Fri 12 Dec 14:30' (with the year when not this year)."""
    value = local(value)
    if value is None:
        return ""
    year = "" if value.year == today().year else f" {value.year}"
    day = f"{value:%a} {value.day} {value:%b}{year}"
    if isinstance(value, datetime):
        return f"{day} {value:%H:%M}"
    return day


def iso(value: date | datetime | None) -> str | None:
    value = local(value)
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(second=0, microsecond=0).isoformat()
    return value.isoformat()


def as_datetime(value: date | datetime) -> datetime:
    if isinstance(value, datetime):
        return value
    return datetime.combine(value, time(0, 0), tzinfo=tz())


# --- items --------------------------------------------------------------------


@dataclass
class TodoItem:
    uid: str
    title: str
    due: date | datetime | None
    priority: int | None
    notes: str | None
    completed: bool
    completed_at: datetime | None
    #: The task list it is in ("Silva", "Work", …).
    list: str = ""

    @property
    def overdue(self) -> bool:
        if self.completed or self.due is None:
            return False
        if isinstance(self.due, datetime):
            return self.due < datetime.now(tz())
        return self.due < today()

    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "title": self.title,
            "due": iso(self.due),
            "due_has_time": isinstance(self.due, datetime),
            "priority": self.priority,
            "notes": self.notes,
            "completed": self.completed,
            "completed_at": iso(self.completed_at),
            "overdue": self.overdue,
            "list": self.list,
        }


@dataclass
class EventItem:
    uid: str
    title: str
    start: date | datetime
    end: date | datetime | None
    location: str | None
    notes: str | None
    calendar: str

    @property
    def all_day(self) -> bool:
        return not isinstance(self.start, datetime)

    def to_dict(self) -> dict[str, Any]:
        return {
            "uid": self.uid,
            "title": self.title,
            "start": iso(self.start),
            "end": iso(self.end),
            "all_day": self.all_day,
            "location": self.location,
            "notes": self.notes,
            "calendar": self.calendar,
        }


def _text(component: Any, key: str) -> str | None:
    value = component.get(key)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _when(component: Any, key: str) -> date | datetime | None:
    value = component.get(key)
    return local(value.dt) if value is not None else None


def _todo_item(component: Any) -> TodoItem:
    priority = component.get("priority")
    status = str(component.get("status") or "").upper()
    completed_at = _when(component, "completed")
    return TodoItem(
        uid=str(component.get("uid")),
        title=_text(component, "summary") or "(untitled)",
        due=_when(component, "due"),
        priority=int(priority) if priority not in (None, "", 0) else None,
        notes=_text(component, "description"),
        completed=status == "COMPLETED" or completed_at is not None,
        completed_at=completed_at if isinstance(completed_at, datetime) else None,
    )


def _event_item(component: Any, calendar_name: str) -> EventItem:
    start = _when(component, "dtstart")
    end = _when(component, "dtend")
    if end is None and component.get("duration") is not None and start is not None:
        end = start + component.get("duration").dt
    return EventItem(
        uid=str(component.get("uid")),
        title=_text(component, "summary") or "(untitled)",
        start=start,  # type: ignore[arg-type]
        end=end,
        location=_text(component, "location"),
        notes=_text(component, "description"),
        calendar=calendar_name,
    )


def _wrap(component: Any) -> str:
    calendar = ICalendar()
    calendar.add("prodid", "-//Silva//assistant//EN")
    calendar.add("version", "2.0")
    calendar.add_component(component)
    try:
        calendar.add_missing_timezones()
    except Exception:  # noqa: BLE001 — servers accept TZID without VTIMEZONE too
        pass
    return calendar.to_ical().decode()


def _set(component: Any, key: str, value: Any) -> None:
    if key in component:
        del component[key]
    if value not in (None, ""):
        component.add(key, value)


# --- CalDAV access ----------------------------------------------------------------


class CalDavPlanner:
    """Synchronous CalDAV access; use through the async functions below."""

    def __init__(self) -> None:
        settings = get_settings()
        if not settings.caldav_configured:
            raise PlannerError(
                "Todos and calendar are not set up: set CALDAV_URL, CALDAV_USERNAME and "
                "CALDAV_APP_PASSWORD in the API's .env",
                503,
            )
        self.settings = settings
        self.client = caldav.DAVClient(
            url=settings.caldav_url,
            username=settings.caldav_username,
            password=settings.caldav_app_password,
            timeout=int(settings.caldav_timeout),
        )
        self._calendars: list[Any] | None = None

    def calendars(self) -> list[Any]:
        if self._calendars is None:
            self._calendars = list(self.client.principal().calendars())
        return self._calendars

    @staticmethod
    def name(calendar: Any) -> str:
        try:
            return calendar.get_display_name() or str(calendar.url).rstrip("/").rsplit("/", 1)[-1]
        except Exception:  # noqa: BLE001
            return str(calendar.url).rstrip("/").rsplit("/", 1)[-1]

    @staticmethod
    def supports(calendar: Any, component: str) -> bool:
        try:
            return component in calendar.get_supported_components()
        except Exception:  # noqa: BLE001 — servers that do not report it support both
            return True

    # todos

    def todo_lists(self) -> list[Any]:
        """Every calendar that can hold todos: the default list, lists
        created by Silva and lists shared with this account."""
        return [c for c in self.calendars() if self.supports(c, "VTODO")]

    def todo_list_names(self) -> list[str]:
        self.todo_list()  # make sure the default list exists
        return [self.name(c) for c in self.todo_lists()]

    def todo_list(self, name: str | None = None) -> Any:
        """The list called ``name`` (default: CALDAV_TODO_LIST, created
        when missing). An unknown ``name`` is an error that lists the
        existing ones, so the user can be asked whether to create it."""
        default = self.settings.caldav_todo_list.strip()
        wanted = (name or "").strip() or default
        for calendar in self.todo_lists():
            if self.name(calendar).lower() == wanted.lower():
                return calendar
        if wanted.lower() != default.lower():
            options = ", ".join(self.name(c) for c in self.todo_lists()) or default
            raise PlannerError(
                f"There is no todo list {wanted!r} (there are: {options}). "
                "It can be created with create_todo_list.",
                404,
            )
        logger.info("Creating the CalDAV task list %r", wanted)
        calendar = self.client.principal().make_calendar(
            name=wanted, supported_calendar_component_set=["VTODO"]
        )
        self._calendars = None
        return calendar

    def create_todo_list(self, name: str) -> str:
        name = name.strip()
        if not name:
            raise PlannerError("A todo list needs a name")
        existing = {self.name(c).lower() for c in self.calendars()}
        if name.lower() in existing:
            raise PlannerError(f"There already is a list or calendar called {name!r}", 409)
        logger.info("Creating the CalDAV task list %r", name)
        self.client.principal().make_calendar(
            name=name, supported_calendar_component_set=["VTODO"]
        )
        self._calendars = None
        return name

    def list_todos(
        self, include_completed: bool = False, list_name: str | None = None
    ) -> list[TodoItem]:
        lists = [self.todo_list(list_name)] if list_name else self._all_todo_lists()
        items: list[TodoItem] = []
        for calendar in lists:
            objects = calendar.search(todo=True, include_completed=include_completed)
            for obj_ in objects:
                item = _todo_item(obj_.icalendar_component)
                item.list = self.name(calendar)
                items.append(item)
        return [i for i in items if include_completed or not i.completed]

    def _all_todo_lists(self) -> list[Any]:
        self.todo_list()  # the default list always exists
        return self.todo_lists()

    def _todo(self, uid: str) -> tuple[Any, Any]:
        """(todo object, its list), searched in every list."""
        for calendar in self._all_todo_lists():
            try:
                return calendar.todo_by_uid(uid), calendar
            except caldav.lib.error.NotFoundError:
                continue
        raise PlannerError(f"There is no todo {uid!r}", 404)

    def add_todo(
        self,
        title: str,
        due: date | datetime | None = None,
        priority: int | None = None,
        notes: str | None = None,
        list_name: str | None = None,
    ) -> TodoItem:
        target = self.todo_list(list_name)
        todo = ITodo()
        todo.add("uid", f"silva-{uuid.uuid4()}")
        todo.add("dtstamp", datetime.now(timezone.utc))
        todo.add("created", datetime.now(timezone.utc))
        todo.add("summary", title)
        todo.add("status", "NEEDS-ACTION")
        _set(todo, "due", due)
        _set(todo, "priority", priority)
        _set(todo, "description", notes)
        target.save_todo(_wrap(todo))
        item = _todo_item(todo)
        item.list = self.name(target)
        return item

    def update_todo(self, uid: str, **fields: Any) -> TodoItem:
        obj_, calendar = self._todo(uid)
        component = obj_.icalendar_component
        if "title" in fields and fields["title"]:
            _set(component, "summary", fields["title"])
        if "due" in fields:
            _set(component, "due", fields["due"])
        if "priority" in fields:
            _set(component, "priority", fields["priority"])
        if "notes" in fields:
            _set(component, "description", fields["notes"])
        _set(component, "last-modified", datetime.now(timezone.utc))
        obj_.save()
        item = _todo_item(component)
        item.list = self.name(calendar)
        return item

    def complete_todo(self, uid: str) -> TodoItem:
        obj_, calendar = self._todo(uid)
        component = obj_.icalendar_component
        _set(component, "status", "COMPLETED")
        _set(component, "completed", datetime.now(timezone.utc))
        _set(component, "percent-complete", 100)
        obj_.save()
        item = _todo_item(component)
        item.list = self.name(calendar)
        return item

    def delete_todo(self, uid: str) -> TodoItem:
        obj_, calendar = self._todo(uid)
        item = _todo_item(obj_.icalendar_component)
        item.list = self.name(calendar)
        obj_.delete()
        return item

    # events

    def event_calendars(self) -> list[Any]:
        todo_name = self.settings.caldav_todo_list.lower()
        return [
            c
            for c in self.calendars()
            if self.supports(c, "VEVENT") and self.name(c).lower() != todo_name
            and not self._todo_only(c)
        ]

    def _todo_only(self, calendar: Any) -> bool:
        try:
            components = calendar.get_supported_components()
        except Exception:  # noqa: BLE001
            return False
        return "VTODO" in components and "VEVENT" not in components

    def default_calendar(self, name: str | None = None) -> Any:
        calendars = self.event_calendars()
        wanted = (name or self.settings.caldav_default_calendar or "").strip().lower()
        if wanted:
            for calendar in calendars:
                if self.name(calendar).lower() == wanted:
                    return calendar
            if name:
                options = ", ".join(self.name(c) for c in calendars)
                raise PlannerError(f"There is no calendar {name!r} (there are: {options})")
        if not calendars:
            raise PlannerError("There is no calendar that holds events")
        return calendars[0]

    def list_events(self, start: datetime, end: datetime) -> list[EventItem]:
        items: list[EventItem] = []
        for calendar in self.event_calendars():
            found = calendar.search(event=True, start=start, end=end, expand=True)
            for obj_ in found:
                for component in obj_.icalendar_instance.walk("VEVENT"):
                    items.append(_event_item(component, self.name(calendar)))
        items.sort(key=lambda e: as_datetime(e.start))
        return items

    def _event(self, uid: str) -> tuple[Any, Any]:
        for calendar in self.event_calendars():
            try:
                return calendar, calendar.event_by_uid(uid)
            except caldav.lib.error.NotFoundError:
                continue
        raise PlannerError(f"There is no event {uid!r}", 404)

    def add_event(
        self,
        title: str,
        start: date | datetime,
        end: date | datetime | None = None,
        location: str | None = None,
        notes: str | None = None,
        calendar: str | None = None,
    ) -> EventItem:
        target = self.default_calendar(calendar)
        if end is None:
            end = start + (timedelta(days=1) if not isinstance(start, datetime) else timedelta(hours=1))
        event = IEvent()
        event.add("uid", f"silva-{uuid.uuid4()}")
        event.add("dtstamp", datetime.now(timezone.utc))
        event.add("summary", title)
        event.add("dtstart", start)
        event.add("dtend", end)
        _set(event, "location", location)
        _set(event, "description", notes)
        target.save_event(_wrap(event))
        return _event_item(event, self.name(target))

    def update_event(self, uid: str, **fields: Any) -> EventItem:
        calendar, obj_ = self._event(uid)
        component = obj_.icalendar_component
        start = fields.get("start")
        if start is not None:
            old_start = _when(component, "dtstart")
            old_end = _when(component, "dtend")
            length = (
                as_datetime(old_end) - as_datetime(old_start)
                if old_start is not None and old_end is not None
                else timedelta(hours=1)
            )
            _set(component, "dtstart", start)
            if fields.get("end") is None:
                _set(component, "dtend", start + length if isinstance(start, datetime) else start + timedelta(days=max(1, length.days)))
        if fields.get("end") is not None:
            _set(component, "dtend", fields["end"])
        if fields.get("title"):
            _set(component, "summary", fields["title"])
        if "location" in fields:
            _set(component, "location", fields["location"])
        if "notes" in fields:
            _set(component, "description", fields["notes"])
        obj_.save()
        return _event_item(component, self.name(calendar))

    def delete_event(self, uid: str) -> EventItem:
        calendar, obj_ = self._event(uid)
        item = _event_item(obj_.icalendar_component, self.name(calendar))
        obj_.delete()
        return item


async def call(method: str, *args: Any, **kwargs: Any) -> Any:
    """Run a :class:`CalDavPlanner` method in a worker thread."""

    def run() -> Any:
        with _lock:
            planner = CalDavPlanner()
            try:
                return getattr(planner, method)(*args, **kwargs)
            except PlannerError:
                raise
            except caldav.lib.error.AuthorizationError as exc:
                raise PlannerError(
                    "CalDAV login failed — check CALDAV_USERNAME / CALDAV_APP_PASSWORD", 502
                ) from exc
            except caldav.lib.error.NotFoundError as exc:
                raise PlannerError(f"Not found on the CalDAV server: {exc}", 404) from exc
            except caldav.lib.error.DAVError as exc:
                raise PlannerError(f"CalDAV error: {exc}", 502) from exc
            except (OSError, ConnectionError) as exc:
                raise PlannerError(f"CalDAV server unreachable: {exc}", 502) from exc

    return await asyncio.to_thread(run)


# --- high-level operations (shared by tools and API) ------------------------------


def sort_todos(items: list[TodoItem]) -> list[TodoItem]:
    def key(item: TodoItem) -> tuple:
        due = as_datetime(item.due) if item.due is not None else None
        return (item.completed, due is None, due or datetime.max.replace(tzinfo=tz()), item.title.lower())

    return sorted(items, key=key)


async def list_todos(
    include_completed: bool = False,
    query: str | None = None,
    due_before: date | None = None,
    list_name: str | None = None,
) -> list[TodoItem]:
    items: list[TodoItem] = await call("list_todos", include_completed, list_name or None)
    if query:
        needle = query.lower()
        items = [i for i in items if needle in i.title.lower() or needle in (i.notes or "").lower()]
    if due_before is not None:
        items = [
            i
            for i in items
            if i.due is not None
            and (i.due.date() if isinstance(i.due, datetime) else i.due) <= due_before
        ]
    return sort_todos(items)


async def list_events(start: date, end: date) -> list[EventItem]:
    """Events overlapping ``start`` .. ``end`` (inclusive days)."""
    begin = datetime.combine(start, time(0, 0), tzinfo=tz())
    finish = datetime.combine(end + timedelta(days=1), time(0, 0), tzinfo=tz())
    return await call("list_events", begin, finish)


def _priority(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise PlannerError("priority must be a number from 1 (high) to 9 (low)") from exc
    return min(9, max(1, number))


def todo_fields(args: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if "title" in args and str(args["title"] or "").strip():
        fields["title"] = str(args["title"]).strip()
    if "due" in args:
        fields["due"] = parse_when(args["due"], "due")
    if "priority" in args:
        fields["priority"] = _priority(args["priority"])
    if "notes" in args:
        fields["notes"] = str(args["notes"] or "").strip() or None
    if str(args.get("list") or "").strip():
        fields["list_name"] = str(args["list"]).strip()
    return fields


def event_fields(args: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    if str(args.get("title") or "").strip():
        fields["title"] = str(args["title"]).strip()
    start = parse_when(args.get("start"), "start")
    end = parse_when(args.get("end"), "end")
    if start is not None:
        fields["start"] = start
    duration = args.get("duration_minutes")
    if end is None and duration not in (None, "") and start is not None:
        try:
            minutes = int(duration)
        except (TypeError, ValueError) as exc:
            raise PlannerError("duration_minutes must be a number") from exc
        end = as_datetime(start) + timedelta(minutes=minutes)
    if end is not None:
        if start is not None and as_datetime(end) <= as_datetime(start):
            raise PlannerError("end must be after start")
        fields["end"] = end
    for key in ("location", "notes"):
        if key in args:
            fields[key] = str(args[key] or "").strip() or None
    if str(args.get("calendar") or "").strip():
        fields["calendar"] = str(args["calendar"]).strip()
    return fields


async def add_todo(args: dict[str, Any]) -> TodoItem:
    fields = todo_fields(args)
    if "title" not in fields:
        raise PlannerError("title is required")
    return await call("add_todo", **fields)


async def add_event(args: dict[str, Any]) -> EventItem:
    fields = event_fields(args)
    if "title" not in fields or "start" not in fields:
        raise PlannerError("title and start are required")
    return await call("add_event", **fields)


# --- tools --------------------------------------------------------------------

WHEN_HELP = "Date YYYY-MM-DD, or date and local time YYYY-MM-DDTHH:MM."


def _todo_summary(prefix: str, args: dict[str, Any]) -> str:
    title = str(args.get("title") or "").strip() or "(this todo)"
    parts = [f"{prefix}: {title}"]
    due = parse_when(args.get("due"), "due") if args.get("due") else None
    if due is not None:
        parts.append(f"(due {human(due)})")
    if str(args.get("list") or "").strip():
        parts.append(f"in {str(args['list']).strip()}")
    return " ".join(parts)


def _event_summary(prefix: str, args: dict[str, Any]) -> str:
    title = str(args.get("title") or "").strip() or "(this event)"
    text = f"{prefix}: {title}"
    start = parse_when(args.get("start"), "start") if args.get("start") else None
    if start is not None:
        text += f" — {human(start)}"
        end = parse_when(args.get("end"), "end") if args.get("end") else None
        if isinstance(start, datetime) and isinstance(end, datetime) and end.date() == start.date():
            text += f"–{end:%H:%M}"
        elif args.get("duration_minutes"):
            text += f" ({args['duration_minutes']} min)"
    if args.get("location"):
        text += f" @ {args['location']}"
    return text


async def _list_todos(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    try:
        items = await list_todos(
            include_completed=bool(args.get("include_completed")),
            query=(args.get("query") or None),
            due_before=parse_when(args.get("due_before"), "due_before") if args.get("due_before") else None,  # type: ignore[arg-type]
            list_name=(str(args.get("list") or "").strip() or None),
        )
    except PlannerError as exc:
        raise ToolError(str(exc)) from exc
    return {"today": today().isoformat(), "todos": [i.to_dict() for i in items[:50]]}


async def _list_todo_lists(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    names = await call("todo_list_names")
    return {"lists": names, "default": get_settings().caldav_todo_list}


async def _prepare_create_list(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    name = str(args.get("name") or "").strip()
    if not name:
        raise ToolError("name is required")
    names = await call("todo_list_names")
    if name.lower() in {n.lower() for n in names}:
        raise ToolError(f"The list {name!r} already exists; use it directly.")
    return {"name": name}


async def _create_todo_list(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    try:
        return {"created": await call("create_todo_list", str(args.get("name") or ""))}
    except PlannerError as exc:
        raise ToolError(str(exc)) from exc


async def _prepare_add_todo(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """An unknown list goes back to the model (to ask the user) instead of a card."""
    wanted = str(args.get("list") or "").strip()
    if wanted:
        names = await call("todo_list_names")
        match = next((n for n in names if n.lower() == wanted.lower()), None)
        if match is None:
            raise ToolError(
                f"There is no todo list {wanted!r} (there are: {', '.join(names)}). Ask the "
                "user whether to create it (create_todo_list) or use one of these."
            )
        args = {**args, "list": match}
    return args


async def _add_todo(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    return {"added": (await add_todo(args)).to_dict()}


async def _update_todo(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    uid = str(args.get("uid") or "")
    fields = todo_fields({k: v for k, v in args.items() if k not in ("uid", "list")})
    return {"updated": (await call("update_todo", uid, **fields)).to_dict()}


async def _complete_todo(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    return {"completed": (await call("complete_todo", str(args.get("uid") or ""))).to_dict()}


async def _delete_todo(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    return {"deleted": (await call("delete_todo", str(args.get("uid") or ""))).to_dict()}


async def _list_events(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    start = parse_when(args.get("start_date"), "start_date") or today()
    end = parse_when(args.get("end_date"), "end_date") or (
        (start.date() if isinstance(start, datetime) else start) + timedelta(days=7)
    )
    start_day = start.date() if isinstance(start, datetime) else start
    end_day = end.date() if isinstance(end, datetime) else end
    events = await list_events(start_day, end_day)
    return {
        "today": today().isoformat(),
        "from": start_day.isoformat(),
        "to": end_day.isoformat(),
        "events": [e.to_dict() for e in events[:100]],
    }


async def _add_event(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    return {"added": (await add_event(args)).to_dict()}


async def _update_event(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    fields = event_fields({k: v for k, v in args.items() if k != "uid"})
    fields.pop("calendar", None)
    return {"updated": (await call("update_event", str(args.get("uid") or ""), **fields)).to_dict()}


async def _delete_event(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    return {"deleted": (await call("delete_event", str(args.get("uid") or ""))).to_dict()}


LIST_PROP = {
    "type": "string",
    "description": "Todo list name (see list_todo_lists); omit for the default list.",
}
TODO_PROPS: dict[str, Any] = {
    "title": {"type": "string", "description": "Short task in the user's words."},
    "due": {"type": "string", "description": WHEN_HELP + " Omit when there is no deadline."},
    "priority": {"type": "integer", "description": "1 (high) to 9 (low); omit when unknown."},
    "notes": {"type": "string"},
}
UID = {"type": "string", "description": "The uid from list_todos / list_events."}
TITLE_FOR_CARD = {
    "type": "string",
    "description": "The item's current title, shown on the confirmation card.",
}
EVENT_PROPS: dict[str, Any] = {
    "title": {"type": "string"},
    "start": {"type": "string", "description": WHEN_HELP + " A date alone = all-day event."},
    "end": {"type": "string", "description": WHEN_HELP + " Optional."},
    "duration_minutes": {"type": "integer", "description": "Instead of end; default 60."},
    "location": {"type": "string"},
    "notes": {"type": "string"},
    "calendar": {"type": "string", "description": "Calendar name; omit for the default."},
}

for tool in (
    Tool(
        name="list_todos",
        description=(
            "List the user's todos (open by default, sorted by due date; 'overdue' is "
            "marked). Use before changing or completing one, to get its uid."
        ),
        parameters=obj(
            {
                "query": {"type": "string", "description": "Only todos containing this text."},
                "due_before": {"type": "string", "description": "Only todos due on/before YYYY-MM-DD."},
                "include_completed": {"type": "boolean"},
                "list": {
                    "type": "string",
                    "description": "Only this todo list; omit for all lists.",
                },
            }
        ),
        run=_list_todos,
        label="Checking your todos…",
    ),
    Tool(
        name="list_todo_lists",
        description="The user's todo lists (their own, Silva's and shared ones) and the default.",
        parameters=obj({}),
        run=_list_todo_lists,
        label="Checking your todo lists…",
    ),
    Tool(
        name="create_todo_list",
        description=(
            "Create a new todo list (e.g. 'Work'). Only when the user wants a list that "
            "doesn't exist yet."
        ),
        parameters=obj({"name": {"type": "string"}}, ["name"]),
        run=_create_todo_list,
        prepare=_prepare_create_list,
        confirm=True,
        summarize=lambda a: f"Create todo list: {a.get('name', '')}",
        label="Creating the list…",
    ),
    Tool(
        name="add_todo",
        description=(
            "Add a todo when the user says they need/have to do something ('I need to "
            "cancel the insurance before Friday'). Work out the due date from today. "
            "Put it in the list the user names (e.g. 'work' → list 'Work'); omit list "
            "for the default."
        ),
        parameters=obj({**TODO_PROPS, "list": LIST_PROP}, ["title"]),
        run=_add_todo,
        prepare=_prepare_add_todo,
        confirm=True,
        summarize=lambda a: _todo_summary("Add todo", a),
        label="Adding the todo…",
    ),
    Tool(
        name="update_todo",
        description="Change a todo's title, due date, priority or notes.",
        parameters=obj({"uid": UID, **TODO_PROPS}, ["uid"]),
        run=_update_todo,
        confirm=True,
        summarize=lambda a: _todo_summary("Change todo", a),
        label="Changing the todo…",
    ),
    Tool(
        name="complete_todo",
        description="Mark a todo as done.",
        parameters=obj({"uid": UID, "title": TITLE_FOR_CARD}, ["uid", "title"]),
        run=_complete_todo,
        confirm=True,
        summarize=lambda a: f"Mark done: {a.get('title') or 'this todo'}",
        label="Completing the todo…",
    ),
    Tool(
        name="delete_todo",
        description="Delete a todo (only when the user asks to remove it, not when it is done).",
        parameters=obj({"uid": UID, "title": TITLE_FOR_CARD}, ["uid", "title"]),
        run=_delete_todo,
        confirm=True,
        destructive=True,
        summarize=lambda a: f"Delete todo: {a.get('title') or 'this todo'}",
        label="Deleting the todo…",
    ),
    Tool(
        name="list_events",
        description=(
            "List calendar events between two dates (default: today and the next 7 days), "
            "from all the user's calendars."
        ),
        parameters=obj(
            {
                "start_date": {"type": "string", "description": "YYYY-MM-DD, default today."},
                "end_date": {"type": "string", "description": "YYYY-MM-DD, inclusive."},
            }
        ),
        run=_list_events,
        label="Checking your calendar…",
    ),
    Tool(
        name="add_event",
        description="Put an appointment or event in the user's calendar.",
        parameters=obj(EVENT_PROPS, ["title", "start"]),
        run=_add_event,
        confirm=True,
        summarize=lambda a: _event_summary("Add to calendar", a),
        label="Adding the event…",
    ),
    Tool(
        name="update_event",
        description="Move or change a calendar event.",
        parameters=obj({"uid": UID, **EVENT_PROPS}, ["uid", "title"]),
        run=_update_event,
        confirm=True,
        summarize=lambda a: _event_summary("Change event", a),
        label="Changing the event…",
    ),
    Tool(
        name="delete_event",
        description="Delete a calendar event.",
        parameters=obj({"uid": UID, "title": TITLE_FOR_CARD}, ["uid", "title"]),
        run=_delete_event,
        confirm=True,
        destructive=True,
        summarize=lambda a: f"Delete event: {a.get('title') or 'this event'}",
        label="Deleting the event…",
    ),
):
    tool.available = lambda: get_settings().caldav_configured
    register(tool)
