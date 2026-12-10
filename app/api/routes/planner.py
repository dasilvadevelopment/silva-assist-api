"""Todos and calendar for the app's Todos and Agenda screens.

These are the user's own taps, so they run directly (no confirmation
card). The same operations are tools for the chat (see
``app.services.planner``), where changes do need confirmation.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.services import planner

router = APIRouter(tags=["planner"])


class PlannerStatus(BaseModel):
    configured: bool
    todo_list: str
    timezone: str


class TodoIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    list: str | None = Field(None, max_length=200, description="Todo list; default list if omitted")
    due: str | None = Field(None, description="YYYY-MM-DD or YYYY-MM-DDTHH:MM")
    priority: int | None = Field(None, ge=1, le=9)
    notes: str | None = Field(None, max_length=4000)


class TodoPatch(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=300)
    due: str | None = None
    priority: int | None = Field(None, ge=1, le=9)
    notes: str | None = Field(None, max_length=4000)


class EventIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    start: str
    end: str | None = None
    duration_minutes: int | None = Field(None, ge=1, le=60 * 24 * 14)
    location: str | None = Field(None, max_length=300)
    notes: str | None = Field(None, max_length=4000)
    calendar: str | None = None


class EventPatch(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=300)
    start: str | None = None
    end: str | None = None
    location: str | None = Field(None, max_length=300)
    notes: str | None = Field(None, max_length=4000)


def _fail(exc: planner.PlannerError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


@router.get("/api/planner/status", response_model=PlannerStatus)
async def status() -> PlannerStatus:
    settings = get_settings()
    return PlannerStatus(
        configured=settings.caldav_configured,
        todo_list=settings.caldav_todo_list,
        timezone=settings.timezone,
    )


@router.get("/api/todos")
async def list_todos(
    include_completed: bool = False, list: str | None = None
) -> list[dict[str, Any]]:
    try:
        items = await planner.list_todos(include_completed=include_completed, list_name=list)
        return [t.to_dict() for t in items]
    except planner.PlannerError as exc:
        raise _fail(exc) from exc


class TodoListIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)


@router.get("/api/todo-lists")
async def todo_lists() -> dict[str, Any]:
    try:
        names = await planner.call("todo_list_names")
    except planner.PlannerError as exc:
        raise _fail(exc) from exc
    return {"lists": names, "default": get_settings().caldav_todo_list}


@router.post("/api/todo-lists", status_code=201)
async def create_todo_list(body: TodoListIn) -> dict[str, Any]:
    try:
        return {"created": await planner.call("create_todo_list", body.name)}
    except planner.PlannerError as exc:
        raise _fail(exc) from exc


@router.post("/api/todos", status_code=201)
async def add_todo(body: TodoIn) -> dict[str, Any]:
    try:
        return (await planner.add_todo(body.model_dump(exclude_none=True))).to_dict()
    except planner.PlannerError as exc:
        raise _fail(exc) from exc


@router.patch("/api/todos/{uid}")
async def update_todo(uid: str, body: TodoPatch) -> dict[str, Any]:
    try:
        fields = planner.todo_fields(body.model_dump(exclude_unset=True))
        return (await planner.call("update_todo", uid, **fields)).to_dict()
    except planner.PlannerError as exc:
        raise _fail(exc) from exc


@router.post("/api/todos/{uid}/complete")
async def complete_todo(uid: str) -> dict[str, Any]:
    try:
        return (await planner.call("complete_todo", uid)).to_dict()
    except planner.PlannerError as exc:
        raise _fail(exc) from exc


@router.delete("/api/todos/{uid}", status_code=204)
async def delete_todo(uid: str) -> None:
    try:
        await planner.call("delete_todo", uid)
    except planner.PlannerError as exc:
        raise _fail(exc) from exc


@router.get("/api/events")
async def list_events(
    date_from: date | None = Query(None, alias="from"),
    date_to: date | None = Query(None, alias="to"),
) -> list[dict[str, Any]]:
    start = date_from or planner.today()
    end = date_to or start + timedelta(days=13)
    if end < start:
        raise HTTPException(status_code=422, detail="'to' must not be before 'from'")
    if (end - start).days > 366:
        raise HTTPException(status_code=422, detail="At most one year at a time")
    try:
        return [e.to_dict() for e in await planner.list_events(start, end)]
    except planner.PlannerError as exc:
        raise _fail(exc) from exc


@router.post("/api/events", status_code=201)
async def add_event(body: EventIn) -> dict[str, Any]:
    try:
        return (await planner.add_event(body.model_dump(exclude_none=True))).to_dict()
    except planner.PlannerError as exc:
        raise _fail(exc) from exc


@router.patch("/api/events/{uid}")
async def update_event(uid: str, body: EventPatch) -> dict[str, Any]:
    try:
        fields = planner.event_fields(body.model_dump(exclude_unset=True))
        return (await planner.call("update_event", uid, **fields)).to_dict()
    except planner.PlannerError as exc:
        raise _fail(exc) from exc


@router.delete("/api/events/{uid}", status_code=204)
async def delete_event(uid: str) -> None:
    try:
        await planner.call("delete_event", uid)
    except planner.PlannerError as exc:
        raise _fail(exc) from exc
