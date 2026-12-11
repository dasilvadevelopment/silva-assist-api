"""Exercises, programs, workouts, sets and stats for the app's Health →
Training screen. The user's own taps: they run directly."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.services import training

router = APIRouter(tags=["training"])


def _fail(exc: training.TrainingError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


class ExerciseIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    aliases: list[str] = []
    kind: str = "accessory"
    muscle: str | None = None
    equipment: str | None = None
    increment_kg: float | None = Field(None, ge=0)
    notes: str | None = None


class ExercisePatch(BaseModel):
    name: str | None = None
    aliases: list[str] | None = None
    kind: str | None = None
    muscle: str | None = None
    equipment: str | None = None
    increment_kg: float | None = Field(None, ge=0)
    notes: str | None = None


class SlotIn(BaseModel):
    exercise: str | int
    sets: int = Field(3, ge=1, le=20)
    reps: str = "5"
    rir: str = "2-3"
    increment_kg: float | None = None
    start_weight_kg: float | None = None
    notes: str | None = None


class DayIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    weekday: str | int | None = None
    exercises: list[SlotIn] = []


class ProgramIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    days: list[DayIn] = Field(min_length=1)
    activate: bool = True
    notes: str | None = None


class SessionIn(BaseModel):
    program_day: str | int | None = None
    energy: int | None = Field(None, ge=1, le=5)
    day: str | None = None
    notes: str | None = None


class SessionPatch(BaseModel):
    energy: int | None = Field(None, ge=1, le=5)
    notes: str | None = None
    program_day: str | int | None = None
    finish: bool = False
    reopen: bool = False


class SetIn(BaseModel):
    exercise: str | int
    weight_kg: float = Field(ge=0)
    reps: int = Field(ge=0, le=100)
    rir: float | None = Field(None, ge=0, le=10)
    warmup: bool | None = None
    note: str | None = None


class QuickIn(BaseModel):
    text: str = Field(min_length=1, max_length=500)


class SetPatch(BaseModel):
    exercise: str | int | None = None
    weight_kg: float | None = Field(None, ge=0)
    reps: int | None = Field(None, ge=0, le=100)
    rir: float | None = Field(None, ge=0, le=10)
    warmup: bool | None = None
    note: str | None = None


@router.get("/api/training/exercises")
async def exercises(session: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    return [training.exercise_dict(e) for e in await training.all_exercises(session)]


@router.post("/api/training/exercises", status_code=201)
async def create_exercise(
    body: ExerciseIn, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        return training.exercise_dict(
            await training.create_exercise(session, body.model_dump())
        )
    except training.TrainingError as exc:
        raise _fail(exc) from exc


@router.patch("/api/training/exercises/{exercise_id}")
async def update_exercise(
    exercise_id: int, body: ExercisePatch, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        exercise = await training.update_exercise(
            session, exercise_id, body.model_dump(exclude_unset=True)
        )
        return training.exercise_dict(exercise)
    except training.TrainingError as exc:
        raise _fail(exc) from exc


@router.delete("/api/training/exercises/{exercise_id}", status_code=204)
async def delete_exercise(
    exercise_id: int, session: AsyncSession = Depends(get_db)
) -> None:
    try:
        await training.delete_exercise(session, exercise_id)
    except training.TrainingError as exc:
        raise _fail(exc) from exc


@router.get("/api/training/exercises/{exercise_id}/stats")
async def exercise_stats(
    exercise_id: int, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        return await training.exercise_stats(session, exercise_id)
    except training.TrainingError as exc:
        raise _fail(exc) from exc


@router.get("/api/training/records")
async def records(session: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    return await training.records(session)


@router.get("/api/training/energy")
async def energy(
    days: int = 60, session: AsyncSession = Depends(get_db)
) -> list[dict[str, Any]]:
    return await training.energy_overview(session, max(1, min(days, 3650)))


@router.get("/api/training/programs")
async def programs(session: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    return [training.program_dict(p) for p in await training.list_programs(session)]


@router.post("/api/training/programs", status_code=201)
async def save_program(
    body: ProgramIn, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        program = await training.save_program(
            session,
            body.name,
            [d.model_dump() for d in body.days],
            body.activate,
            body.notes,
        )
        return training.program_dict(program)
    except training.TrainingError as exc:
        raise _fail(exc) from exc


@router.post("/api/training/programs/{program_id}/activate")
async def activate_program(
    program_id: int, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        return training.program_dict(
            await training.activate_program(session, program_id)
        )
    except training.TrainingError as exc:
        raise _fail(exc) from exc


@router.delete("/api/training/programs/{program_id}", status_code=204)
async def delete_program(
    program_id: int, session: AsyncSession = Depends(get_db)
) -> None:
    try:
        await training.delete_program(session, program_id)
    except training.TrainingError as exc:
        raise _fail(exc) from exc


@router.get("/api/training/today")
async def today(session: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """Today's open workout, or a preview of the next program day."""
    workout = await training.open_session(session)
    if workout is not None:
        return {"session": await training.session_view(session, workout), "next": None}
    day = await training.next_program_day(session)
    return {
        "session": None,
        "next": await training.plan_preview(session, day) if day else None,
    }


@router.get("/api/training/sessions")
async def sessions(
    limit: int = 20, before: str | None = None, session: AsyncSession = Depends(get_db)
) -> list[dict[str, Any]]:
    return await training.history(session, max(1, min(limit, 100)), before)


@router.post("/api/training/sessions", status_code=201)
async def start_session(
    body: SessionIn, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        workout = await training.start_session(
            session, body.program_day, body.energy, body.day, body.notes
        )
        return await training.session_view(session, workout)
    except training.TrainingError as exc:
        raise _fail(exc) from exc


@router.get("/api/training/sessions/{session_id}")
async def get_session(
    session_id: int, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        return await training.session_view(
            session, await training.get_session(session, session_id)
        )
    except training.TrainingError as exc:
        raise _fail(exc) from exc


@router.patch("/api/training/sessions/{session_id}")
async def update_session(
    session_id: int, body: SessionPatch, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        workout = await training.update_session(
            session, session_id, body.model_dump(exclude_unset=True)
        )
        return await training.session_view(session, workout)
    except training.TrainingError as exc:
        raise _fail(exc) from exc


@router.delete("/api/training/sessions/{session_id}", status_code=204)
async def delete_session(
    session_id: int, session: AsyncSession = Depends(get_db)
) -> None:
    try:
        await training.delete_session(session, session_id)
    except training.TrainingError as exc:
        raise _fail(exc) from exc


@router.post("/api/training/sessions/{session_id}/sets", status_code=201)
async def add_sets(
    session_id: int, body: list[SetIn], session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        return await training.log_sets(
            session, [s.model_dump() for s in body], session_id
        )
    except training.TrainingError as exc:
        raise _fail(exc) from exc


@router.post("/api/training/sessions/{session_id}/quick", status_code=201)
async def quick(
    session_id: int, body: QuickIn, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    """Log sets typed in gym notation: 'rdl 40x6 rir 2'."""
    try:
        return await training.log_sets(
            session, training.parse_sets(body.text), session_id
        )
    except training.TrainingError as exc:
        raise _fail(exc) from exc


@router.patch("/api/training/sets/{set_id}")
async def update_set(
    set_id: int, body: SetPatch, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        return training.set_dict(
            await training.update_set(
                session, set_id, body.model_dump(exclude_unset=True)
            )
        )
    except training.TrainingError as exc:
        raise _fail(exc) from exc


@router.delete("/api/training/sets/{set_id}", status_code=204)
async def delete_set(set_id: int, session: AsyncSession = Depends(get_db)) -> None:
    try:
        await training.delete_set(session, set_id)
    except training.TrainingError as exc:
        raise _fail(exc) from exc
