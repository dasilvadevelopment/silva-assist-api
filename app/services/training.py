"""Training: exercises, programs, workouts and their sets.

Logging is built for the gym floor: "rdl 40x6 rir 2", "squat 60x5 wu,
80x3 wu, 100x5x3 @2" — in chat, by voice or in the Training tab's quick
entry. Rules:

* Exercise names resolve through names and aliases ("rdl" → Romanian
  deadlift). Unknown names are never guessed: the user is asked whether
  to add the exercise (to the global list).
* Warmups: "wu"/"warmup" marks a set as warmup, a RIR marks it as a
  working set. Otherwise a set *before the first working set* of that
  exercise that is clearly lighter (< 90 %) than today's working weight
  (planned, or last time's) is a warmup. A working set without RIR is
  logged and the user is asked for the RIR.
* Every working set gets an estimated 1RM: Epley on reps + RIR
  (``weight × (1 + (reps + RIR) / 30)``), so PRs and e1RM trends work for
  every exercise, not just the big three.
* Progression is double progression: when every planned working set hit
  the top of the rep range at (or easier than) the planned RIR, the next
  session goes up by the increment; otherwise same weight, more reps.
"""

from __future__ import annotations

import difflib
import logging
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.assistant import KeyValue
from app.models.health import (
    BodyDaily,
    Exercise,
    Program,
    ProgramDay,
    ProgramExercise,
    WorkoutSession,
    WorkoutSet,
)
from app.services.nutrition import parse_day
from app.services.planner import today, tz
from app.services.tools import Tool, ToolContext, ToolError, obj, register

logger = logging.getLogger(__name__)

WEEKDAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
WEEKDAY_ALIASES = {
    "mon": 0,
    "ma": 0,
    "maandag": 0,
    "tue": 1,
    "tues": 1,
    "di": 1,
    "dinsdag": 1,
    "wed": 2,
    "wo": 2,
    "woensdag": 2,
    "thu": 3,
    "thurs": 3,
    "do": 3,
    "donderdag": 3,
    "fri": 4,
    "vr": 4,
    "vrijdag": 4,
    "sat": 5,
    "za": 5,
    "zaterdag": 5,
    "sun": 6,
    "zo": 6,
    "zondag": 6,
}
WARMUP_WORDS = ("wu", "warmup", "warm-up", "warm up", "opwarm", "opwarmset", "w/u")
#: A set lighter than this share of the working weight counts as warmup.
WARMUP_SHARE = 0.9
SEEDED_KEY = "training.seeded"

#: name, aliases, kind, muscle, equipment, increment
DEFAULT_EXERCISES: list[tuple[str, list[str], str, str, str, float]] = [
    (
        "Squat",
        ["back squat", "sq", "low bar squat", "high bar squat"],
        "main",
        "legs",
        "barbell",
        2.5,
    ),
    ("Bench press", ["bench", "bp", "flat bench"], "main", "chest", "barbell", 2.5),
    (
        "Deadlift",
        ["dl", "conventional deadlift", "deads"],
        "main",
        "back",
        "barbell",
        2.5,
    ),
    ("Sumo deadlift", ["sumo", "sumo dl"], "variation", "back", "barbell", 2.5),
    ("Pause squat", ["paused squat"], "variation", "legs", "barbell", 2.5),
    ("Front squat", ["fs"], "variation", "legs", "barbell", 2.5),
    ("Box squat", [], "variation", "legs", "barbell", 2.5),
    (
        "Pause bench press",
        ["pause bench", "paused bench", "comp bench"],
        "variation",
        "chest",
        "barbell",
        2.5,
    ),
    (
        "Close-grip bench press",
        ["close grip bench", "cgbp", "cg bench"],
        "variation",
        "triceps",
        "barbell",
        2.5,
    ),
    ("Larsen press", ["larsen"], "variation", "chest", "barbell", 2.5),
    ("Spoto press", ["spoto"], "variation", "chest", "barbell", 2.5),
    (
        "Incline bench press",
        ["incline bench", "incline bp"],
        "variation",
        "chest",
        "barbell",
        2.5,
    ),
    (
        "Romanian deadlift",
        ["rdl", "romanian dl", "roemeense deadlift"],
        "variation",
        "hamstrings",
        "barbell",
        2.5,
    ),
    (
        "Stiff-leg deadlift",
        ["sldl", "stiff leg deadlift"],
        "variation",
        "hamstrings",
        "barbell",
        2.5,
    ),
    ("Deficit deadlift", ["deficit dl"], "variation", "back", "barbell", 2.5),
    ("Block pull", ["rack pull", "block pulls"], "variation", "back", "barbell", 2.5),
    (
        "Good morning",
        ["gm", "good mornings"],
        "variation",
        "hamstrings",
        "barbell",
        2.5,
    ),
    (
        "Overhead press",
        ["ohp", "press", "military press", "strict press"],
        "accessory",
        "shoulders",
        "barbell",
        2.5,
    ),
    (
        "Barbell row",
        ["bb row", "row", "bent over row", "pendlay row"],
        "accessory",
        "back",
        "barbell",
        2.5,
    ),
    ("Dumbbell row", ["db row", "one arm row"], "accessory", "back", "dumbbell", 2),
    (
        "Dumbbell bench press",
        ["db bench", "db press"],
        "accessory",
        "chest",
        "dumbbell",
        2,
    ),
    (
        "Incline dumbbell press",
        ["incline db press", "incline db"],
        "accessory",
        "chest",
        "dumbbell",
        2,
    ),
    (
        "Dumbbell shoulder press",
        ["db shoulder press", "db ohp", "seated db press"],
        "accessory",
        "shoulders",
        "dumbbell",
        2,
    ),
    (
        "Dumbbell lateral raise",
        ["lat raise", "lateral raise", "db lat raise", "side raise"],
        "accessory",
        "shoulders",
        "dumbbell",
        1,
    ),
    (
        "Cable lateral raise",
        ["cable lat raise"],
        "accessory",
        "shoulders",
        "cable",
        1.25,
    ),
    ("Face pull", ["face pulls"], "accessory", "shoulders", "cable", 2.5),
    (
        "Rear delt fly",
        ["reverse fly", "rear delt"],
        "accessory",
        "shoulders",
        "dumbbell",
        1,
    ),
    (
        "Pull-up",
        ["pullup", "pull up", "pull-ups"],
        "accessory",
        "back",
        "bodyweight",
        2.5,
    ),
    (
        "Chin-up",
        ["chinup", "chin up", "chin-ups"],
        "accessory",
        "back",
        "bodyweight",
        2.5,
    ),
    ("Lat pulldown", ["pulldown", "lat pull"], "accessory", "back", "cable", 2.5),
    (
        "Seated cable row",
        ["cable row", "seated row"],
        "accessory",
        "back",
        "cable",
        2.5,
    ),
    ("Dips", ["dip"], "accessory", "triceps", "bodyweight", 2.5),
    (
        "Triceps pushdown",
        ["pushdown", "tricep pushdown", "rope pushdown"],
        "accessory",
        "triceps",
        "cable",
        2.5,
    ),
    (
        "Overhead triceps extension",
        ["oh tricep extension", "overhead extension"],
        "accessory",
        "triceps",
        "cable",
        2.5,
    ),
    (
        "Skull crusher",
        ["skullcrusher", "skull crushers"],
        "accessory",
        "triceps",
        "barbell",
        2.5,
    ),
    ("Barbell curl", ["bb curl", "curl"], "accessory", "biceps", "barbell", 2.5),
    ("Dumbbell curl", ["db curl"], "accessory", "biceps", "dumbbell", 1),
    ("Hammer curl", ["hammer curls"], "accessory", "biceps", "dumbbell", 1),
    ("Leg press", [], "accessory", "legs", "machine", 5),
    ("Hack squat", [], "accessory", "legs", "machine", 5),
    (
        "Bulgarian split squat",
        ["bss", "split squat"],
        "accessory",
        "legs",
        "dumbbell",
        2,
    ),
    ("Walking lunge", ["lunges", "lunge"], "accessory", "legs", "dumbbell", 2),
    ("Leg extension", ["leg ext"], "accessory", "quads", "machine", 2.5),
    (
        "Leg curl",
        ["hamstring curl", "lying leg curl", "seated leg curl"],
        "accessory",
        "hamstrings",
        "machine",
        2.5,
    ),
    (
        "Hip thrust",
        ["hip thrusts", "glute bridge"],
        "accessory",
        "glutes",
        "barbell",
        5,
    ),
    (
        "Back extension",
        ["hyperextension", "back ext", "45 degree back extension"],
        "accessory",
        "back",
        "bodyweight",
        2.5,
    ),
    (
        "Calf raise",
        ["calf raises", "standing calf raise"],
        "accessory",
        "calves",
        "machine",
        2.5,
    ),
    ("Hanging leg raise", ["leg raise", "hlr"], "accessory", "core", "bodyweight", 0),
    ("Cable crunch", ["crunch"], "accessory", "core", "cable", 2.5),
    ("Ab wheel", ["ab rollout", "rollout"], "accessory", "core", "bodyweight", 0),
    ("Plank", [], "accessory", "core", "bodyweight", 0),
    (
        "Pec deck",
        ["chest fly machine", "machine fly"],
        "accessory",
        "chest",
        "machine",
        2.5,
    ),
    (
        "Cable fly",
        ["cable flyes", "cable crossover"],
        "accessory",
        "chest",
        "cable",
        1.25,
    ),
    ("Shrug", ["shrugs"], "accessory", "traps", "barbell", 2.5),
]


class TrainingError(Exception):
    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def _err(message: str, status: int = 422) -> TrainingError:
    return TrainingError(message, status)


def _norm(text: str) -> str:
    text = text.lower().replace("’", "'")
    text = re.sub(r"[^a-z0-9+ ]", " ", text.replace("-", " "))
    return " ".join(text.split())


def _num(
    value: Any, name: str, *, required: bool = False, minimum: float = 0
) -> float | None:
    if value in (None, ""):
        if required:
            raise _err(f"{name} is required")
        return None
    try:
        number = float(str(value).replace(",", "."))
    except ValueError as exc:
        raise _err(f"{name} must be a number") from exc
    if number < minimum:
        raise _err(f"{name} can't be below {minimum:g}")
    return number


def e1rm(weight: float, reps: int, rir: float | None) -> float | None:
    """Estimated 1RM (Epley on reps + RIR); None for a 0-rep set."""
    if reps <= 0 or weight <= 0:
        return None
    total = reps + (rir or 0)
    if total <= 1:
        return round(weight, 1)
    return round(weight * (1 + total / 30), 1)


# --- exercises ------------------------------------------------------------------


async def ensure_seeded(session: AsyncSession) -> None:
    """Add the default exercise list once (later deletions stay deleted)."""
    if await session.get(KeyValue, SEEDED_KEY) is not None:
        return
    existing = {
        _norm(name) for name in (await session.execute(select(Exercise.name))).scalars()
    }
    for name, aliases, kind, muscle, equipment, increment in DEFAULT_EXERCISES:
        if _norm(name) not in existing:
            session.add(
                Exercise(
                    name=name,
                    aliases=aliases,
                    kind=kind,
                    muscle=muscle,
                    equipment=equipment,
                    increment_kg=increment,
                )
            )
    session.add(KeyValue(key=SEEDED_KEY, value={"count": len(DEFAULT_EXERCISES)}))
    await session.commit()


def exercise_dict(exercise: Exercise) -> dict[str, Any]:
    return {
        "id": exercise.id,
        "name": exercise.name,
        "aliases": exercise.aliases or [],
        "kind": exercise.kind,
        "muscle": exercise.muscle,
        "equipment": exercise.equipment,
        "increment_kg": exercise.increment_kg,
        "notes": exercise.notes,
    }


async def all_exercises(session: AsyncSession) -> list[Exercise]:
    return list(
        (await session.execute(select(Exercise).order_by(Exercise.name))).scalars()
    )


def _keys(exercise: Exercise) -> list[str]:
    keys = [_norm(exercise.name)] + [_norm(a) for a in exercise.aliases or []]
    # "Pull-up" also matches "pull ups"/"pullups".
    return keys + [k + "s" for k in keys if not k.endswith("s")]


async def resolve_exercise(session: AsyncSession, text: Any) -> Exercise:
    """An exercise by id, name or alias. Unknown → TrainingError with the
    closest names, so the user can be asked (never guessed)."""
    if isinstance(text, int) or (isinstance(text, str) and text.isdigit()):
        found = await session.get(Exercise, int(text))
        if found is not None:
            return found
    wanted = _norm(str(text or ""))
    if not wanted:
        raise _err("exercise is required")
    exercises = await all_exercises(session)
    for exercise in exercises:
        if wanted in _keys(exercise):
            return exercise
    names = {key: ex for ex in exercises for key in _keys(ex)}
    close = difflib.get_close_matches(wanted, list(names), n=5, cutoff=0.6)
    suggestions = list(dict.fromkeys(names[c].name for c in close))[:3]
    hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
    raise _err(
        f"Unknown exercise {str(text)!r}.{hint} If it's new, ask the user whether to "
        "add it (create_exercise) — then log again.",
        404,
    )


async def create_exercise(session: AsyncSession, args: dict[str, Any]) -> Exercise:
    name = " ".join(str(args.get("name") or "").split())[:100]
    if not name:
        raise _err("name is required")
    wanted = _norm(name)
    for exercise in await all_exercises(session):
        if wanted in _keys(exercise):
            raise _err(f"{exercise.name} already exists", 409)
    aliases = [
        " ".join(str(a).split()).lower()
        for a in args.get("aliases") or []
        if str(a).strip()
    ]
    kind = str(args.get("kind") or "accessory")
    if kind not in ("main", "variation", "accessory"):
        kind = "accessory"
    exercise = Exercise(
        name=name[:1].upper() + name[1:],
        aliases=aliases,
        kind=kind,
        muscle=(str(args.get("muscle") or "").strip().lower() or None),
        equipment=(str(args.get("equipment") or "").strip().lower() or None),
        increment_kg=_num(args.get("increment_kg"), "increment_kg")
        or (2.5 if kind != "accessory" else 2),
        notes=(str(args.get("notes") or "").strip() or None),
    )
    session.add(exercise)
    await session.commit()
    await session.refresh(exercise)
    return exercise


async def update_exercise(
    session: AsyncSession, ident: Any, args: dict[str, Any]
) -> Exercise:
    exercise = await resolve_exercise(session, ident)
    if args.get("name"):
        exercise.name = " ".join(str(args["name"]).split())[:100]
    if "aliases" in args and args["aliases"] is not None:
        exercise.aliases = [
            " ".join(str(a).split()).lower() for a in args["aliases"] if str(a).strip()
        ]
    if args.get("add_aliases"):
        current = list(exercise.aliases or [])
        for alias in args["add_aliases"]:
            alias = " ".join(str(alias).split()).lower()
            if alias and alias not in current:
                current.append(alias)
        exercise.aliases = current
    for key in ("kind", "muscle", "equipment", "notes"):
        if key in args and args[key] is not None:
            setattr(exercise, key, str(args[key]).strip() or None)
    if args.get("increment_kg") not in (None, ""):
        exercise.increment_kg = _num(args["increment_kg"], "increment_kg") or 0
    await session.commit()
    await session.refresh(exercise)
    return exercise


async def delete_exercise(session: AsyncSession, ident: Any) -> str:
    exercise = await resolve_exercise(session, ident)
    used = (
        await session.execute(
            select(func.count(WorkoutSet.id)).where(
                WorkoutSet.exercise_id == exercise.id
            )
        )
    ).scalar_one()
    if used:
        raise _err(
            f"{exercise.name} has {used} logged sets; it can't be deleted (rename it instead)",
            409,
        )
    name = exercise.name
    await session.delete(exercise)
    await session.commit()
    return name


# --- set notation -----------------------------------------------------------------

_SET_RE = re.compile(
    r"""^(?P<name>.*?)\s*
        (?P<weight>bw\s*(?:\+\s*\d+(?:[.,]\d+)?)?|\+?\d+(?:[.,]\d+)?)\s*(?:kg)?\s*
        [x×*]\s*(?P<reps>\d+)
        (?:\s*[x×*]\s*(?P<sets>\d+))?
        (?P<rest>.*)$""",
    re.VERBOSE | re.IGNORECASE,
)
_RIR_RE = re.compile(r"(?:@|\brir\b)\s*(\d+(?:[.,]\d+)?)", re.IGNORECASE)


def _weight(text: str) -> float:
    text = text.lower().replace(" ", "").replace(",", ".")
    if text.startswith("bw"):
        return float(text[3:]) if text.startswith("bw+") else 0.0
    return float(text.lstrip("+"))


def parse_sets(text: str) -> list[dict[str, Any]]:
    """'squat 60x5 wu, 80x3 wu, 100x5x3 @2' → one dict per set.

    A part without a name continues the previous exercise. Weight in kg
    ('bw' = bodyweight, 'bw+10' = 10 kg added); 'x3' at the end = 3 sets;
    '@2' or 'rir 2' = RIR; 'wu'/'warmup' = warmup.
    """
    parts = [p.strip() for p in re.split(r",\s+|;|\n", text) if p and p.strip()]
    sets: list[dict[str, Any]] = []
    current: str | None = None
    for part in parts:
        match = _SET_RE.match(part)
        if not match:
            raise _err(
                f"Can't read {part!r}: write it like 'rdl 40x6 rir 2' or 'bench 80x5x3 @2'"
            )
        name = match["name"].strip(" :-")
        if name:
            current = name
        if not current:
            raise _err(f"Which exercise is {part!r} for?")
        rest = match["rest"].lower()
        rir_match = _RIR_RE.search(rest)
        warmup = any(
            re.search(rf"(?<![a-z]){re.escape(w)}(?![a-z])", rest) for w in WARMUP_WORDS
        )
        count = int(match["sets"] or 1)
        if count > 20:
            raise _err(f"{count} sets in one go? Check {part!r}")
        for _ in range(count):
            sets.append(
                {
                    "exercise": current,
                    "weight_kg": _weight(match["weight"]),
                    "reps": int(match["reps"]),
                    "rir": float(rir_match[1].replace(",", ".")) if rir_match else None,
                    "warmup": True if warmup else (False if rir_match else None),
                }
            )
    if not sets:
        raise _err("Nothing to log")
    return sets


# --- programs ------------------------------------------------------------------------


def _range(value: Any, name: str, default: tuple[float, float]) -> tuple[float, float]:
    """'6-8' / '5' / 2 / [2, 3] → (low, high)."""
    if value in (None, ""):
        return default
    if isinstance(value, (list, tuple)) and value:
        low, high = float(value[0]), float(value[-1])
    else:
        text = str(value).replace(",", ".").replace("–", "-").strip()
        parts = [p for p in re.split(r"\s*-\s*|\s+to\s+", text) if p]
        try:
            low, high = float(parts[0]), float(parts[-1])
        except (ValueError, IndexError) as exc:
            raise _err(f"{name} must look like '5' or '6-8'") from exc
    return (min(low, high), max(low, high))


def parse_weekday(value: Any) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, int) or str(value).isdigit():
        number = int(value)
        if 0 <= number <= 6:
            return number
        raise _err("weekday must be 0 (Monday) – 6 (Sunday)")
    text = str(value).strip().lower()
    if text in WEEKDAYS:
        return WEEKDAYS.index(text)
    if text in WEEKDAY_ALIASES:
        return WEEKDAY_ALIASES[text]
    raise _err(f"Unknown weekday {value!r}")


async def _program_days(session: AsyncSession, days: Any) -> list[ProgramDay]:
    if not isinstance(days, list) or not days:
        raise _err("days must be a list of {name, weekday, exercises}")
    unknown: list[str] = []
    built: list[ProgramDay] = []
    for position, day in enumerate(days):
        if not isinstance(day, dict):
            raise _err("days must be a list of {name, weekday, exercises}")
        program_day = ProgramDay(
            name=" ".join(str(day.get("name") or f"Day {position + 1}").split())[:100],
            weekday=parse_weekday(day.get("weekday")),
            position=position,
        )
        for slot_index, slot in enumerate(day.get("exercises") or []):
            if isinstance(slot, str):
                slot = {"exercise": slot}
            try:
                exercise = await resolve_exercise(
                    session, slot.get("exercise") or slot.get("name")
                )
            except TrainingError:
                unknown.append(str(slot.get("exercise") or slot.get("name")))
                continue
            reps = _range(slot.get("reps"), "reps", (5, 5))
            rir = _range(slot.get("rir"), "rir", (2, 3))
            sets = int(_num(slot.get("sets"), "sets") or 3)
            program_day.exercises.append(
                ProgramExercise(
                    exercise_id=exercise.id,
                    exercise=exercise,
                    position=slot_index,
                    sets=max(1, min(sets, 20)),
                    reps_min=int(reps[0]),
                    reps_max=int(reps[1]),
                    rir_min=rir[0],
                    rir_max=rir[1],
                    increment_kg=_num(slot.get("increment_kg"), "increment_kg"),
                    start_weight_kg=_num(
                        slot.get("start_weight_kg"), "start_weight_kg"
                    ),
                    notes=(str(slot.get("notes") or "").strip() or None),
                )
            )
        built.append(program_day)
    if unknown:
        raise _err(
            "Unknown exercises: "
            + ", ".join(dict.fromkeys(unknown))
            + ". Ask the user whether to add them (create_exercise), then try again.",
            404,
        )
    return built


async def get_program(session: AsyncSession, ident: Any) -> Program:
    program = None
    if isinstance(ident, int) or str(ident).isdigit():
        program = await session.get(Program, int(ident))
    if program is None:
        program = (
            await session.execute(
                select(Program).where(
                    func.lower(Program.name) == str(ident or "").strip().lower()
                )
            )
        ).scalar_one_or_none()
    if program is None:
        names = (
            ", ".join((await session.execute(select(Program.name))).scalars())
            or "none yet"
        )
        raise _err(f"No program {ident!r} (programs: {names})", 404)
    return program


async def active_program(session: AsyncSession) -> Program | None:
    return (
        await session.execute(select(Program).where(Program.active.is_(True)).limit(1))
    ).scalar_one_or_none()


async def save_program(
    session: AsyncSession,
    name: Any,
    days: Any,
    activate: bool = True,
    notes: Any = None,
) -> Program:
    """Create a program, or replace the days of the one with this name."""
    title = " ".join(str(name or "").split())[:100]
    if not title:
        raise _err("name is required")
    built = await _program_days(session, days)
    program = (
        await session.execute(
            select(Program).where(func.lower(Program.name) == title.lower())
        )
    ).scalar_one_or_none()
    if program is None:
        program = Program(name=title)
        session.add(program)
    else:
        program.days.clear()
        await session.flush()
    program.days.extend(built)
    if notes is not None:
        program.notes = str(notes).strip() or None
    if activate:
        await session.execute(Program.__table__.update().values(active=False))
        program.active = True
    await session.commit()
    return await get_program(session, program.id)


async def activate_program(session: AsyncSession, ident: Any) -> Program:
    program = await get_program(session, ident)
    await session.execute(Program.__table__.update().values(active=False))
    program.active = True
    await session.commit()
    await session.refresh(program)
    return program


async def delete_program(session: AsyncSession, ident: Any) -> str:
    program = await get_program(session, ident)
    name = program.name
    await session.delete(program)
    await session.commit()
    return name


def slot_dict(slot: ProgramExercise) -> dict[str, Any]:
    reps = (
        f"{slot.reps_min}"
        if slot.reps_min == slot.reps_max
        else f"{slot.reps_min}-{slot.reps_max}"
    )
    rir = (
        f"{slot.rir_min:g}"
        if slot.rir_min == slot.rir_max
        else f"{slot.rir_min:g}-{slot.rir_max:g}"
    )
    return {
        "id": slot.id,
        "exercise_id": slot.exercise_id,
        "exercise": slot.exercise.name,
        "sets": slot.sets,
        "reps": reps,
        "reps_min": slot.reps_min,
        "reps_max": slot.reps_max,
        "rir": rir,
        "rir_min": slot.rir_min,
        "rir_max": slot.rir_max,
        "increment_kg": slot.increment_kg
        if slot.increment_kg is not None
        else slot.exercise.increment_kg,
        "start_weight_kg": slot.start_weight_kg,
        "notes": slot.notes,
    }


def program_dict(program: Program) -> dict[str, Any]:
    return {
        "id": program.id,
        "name": program.name,
        "active": program.active,
        "notes": program.notes,
        "days": [
            {
                "id": day.id,
                "name": day.name,
                "weekday": day.weekday,
                "weekday_name": WEEKDAYS[day.weekday].capitalize()
                if day.weekday is not None
                else None,
                "exercises": [slot_dict(s) for s in day.exercises],
            }
            for day in program.days
        ],
    }


async def list_programs(session: AsyncSession) -> list[Program]:
    return list(
        (
            await session.execute(
                select(Program).order_by(Program.active.desc(), Program.name)
            )
        ).scalars()
    )


async def find_program_day(
    session: AsyncSession, ident: Any, program: Program | None = None
) -> ProgramDay:
    if isinstance(ident, int) or str(ident).isdigit():
        day = await session.get(ProgramDay, int(ident))
        if day is not None:
            return day
    program = program or await active_program(session)
    if program is None:
        raise _err("There is no active program", 404)
    wanted = _norm(str(ident or ""))
    try:
        weekday = parse_weekday(ident)
    except TrainingError:
        weekday = None
    for day in program.days:
        if _norm(day.name) == wanted or (
            weekday is not None and day.weekday == weekday
        ):
            return day
    names = ", ".join(d.name for d in program.days)
    raise _err(f"No day {ident!r} in {program.name} (days: {names})", 404)


# --- sessions ------------------------------------------------------------------------------


async def get_session(session: AsyncSession, session_id: Any) -> WorkoutSession:
    try:
        wanted = int(session_id)
    except (TypeError, ValueError):
        wanted = None
    workout = None
    if wanted is not None:
        workout = (
            await session.execute(
                select(WorkoutSession)
                .where(WorkoutSession.id == wanted)
                .options(selectinload(WorkoutSession.sets))
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
    if workout is None:
        raise _err(f"No workout with id {session_id}", 404)
    return workout


async def open_session(session: AsyncSession) -> WorkoutSession | None:
    """Today's workout that hasn't been finished (most recent)."""
    return (
        await session.execute(
            select(WorkoutSession)
            .where(WorkoutSession.day == today(), WorkoutSession.ended_at.is_(None))
            .order_by(WorkoutSession.started_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def next_program_day(session: AsyncSession) -> ProgramDay | None:
    """Today's day of the active program, else the day after the last one done."""
    program = await active_program(session)
    if program is None or not program.days:
        return None
    weekday = today().weekday()
    for day in program.days:
        if day.weekday == weekday:
            return day
    day_ids = [d.id for d in program.days]
    last = (
        await session.execute(
            select(WorkoutSession.program_day_id)
            .where(WorkoutSession.program_day_id.in_(day_ids))
            .order_by(WorkoutSession.started_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if last is None:
        return program.days[0]
    index = day_ids.index(last)
    return program.days[(index + 1) % len(program.days)]


async def start_session(
    session: AsyncSession,
    program_day: Any = None,
    energy: Any = None,
    day: Any = None,
    notes: Any = None,
) -> WorkoutSession:
    """Start a workout (or return today's unfinished one, updated)."""
    when = parse_day(day)
    workout = await open_session(session) if when == today() else None
    plan_day: ProgramDay | None = None
    if program_day not in (None, ""):
        plan_day = await find_program_day(session, program_day)
    elif workout is None:
        plan_day = await next_program_day(session) if when == today() else None
    if workout is None:
        workout = WorkoutSession(day=when)
        session.add(workout)
    if plan_day is not None:
        workout.program_day_id = plan_day.id
        workout.name = plan_day.name
    if energy not in (None, ""):
        workout.energy = _energy(energy)
    if notes is not None:
        workout.notes = str(notes).strip() or None
    await session.commit()
    return await get_session(session, workout.id)


def _energy(value: Any) -> int:
    number = int(round(_num(value, "energy") or 0))
    if not 1 <= number <= 5:
        raise _err("energy is 1 (drained) – 5 (great)")
    return number


async def update_session(
    session: AsyncSession, session_id: Any, args: dict[str, Any]
) -> WorkoutSession:
    workout = await get_session(session, session_id)
    if args.get("energy") not in (None, ""):
        workout.energy = _energy(args["energy"])
    if "notes" in args:
        workout.notes = str(args.get("notes") or "").strip() or None
    if args.get("program_day") not in (None, ""):
        plan_day = await find_program_day(session, args["program_day"])
        workout.program_day_id, workout.name = plan_day.id, plan_day.name
    if args.get("finish"):
        workout.ended_at = datetime.now(tz())
    if args.get("reopen"):
        workout.ended_at = None
    await session.commit()
    return await get_session(session, workout.id)


async def delete_session(session: AsyncSession, session_id: Any) -> dict[str, Any]:
    workout = await get_session(session, session_id)
    data = {
        "id": workout.id,
        "day": workout.day.isoformat(),
        "name": workout.name,
        "sets": len(workout.sets),
    }
    await session.delete(workout)
    await session.commit()
    return data


# --- history, suggestions, PRs ---------------------------------------------------------------


async def working_sets_before(
    session: AsyncSession, exercise_id: int, before_session_id: int | None = None
) -> tuple[WorkoutSession | None, list[WorkoutSet]]:
    """The most recent other workout with working sets of this exercise."""
    stmt = (
        select(WorkoutSession)
        .join(WorkoutSet, WorkoutSet.session_id == WorkoutSession.id)
        .where(WorkoutSet.exercise_id == exercise_id, WorkoutSet.is_warmup.is_(False))
        .order_by(WorkoutSession.day.desc(), WorkoutSession.started_at.desc())
        .limit(1)
    )
    if before_session_id is not None:
        stmt = stmt.where(WorkoutSession.id != before_session_id)
    workout = (await session.execute(stmt)).scalars().first()
    if workout is None:
        return None, []
    sets = [s for s in workout.sets if s.exercise_id == exercise_id and not s.is_warmup]
    return workout, sets


def _round_to(value: float, step: float) -> float:
    if step <= 0:
        return round(value, 2)
    return round(round(value / step) * step, 2)


async def suggestion(
    session: AsyncSession, slot: ProgramExercise, current_session_id: int | None = None
) -> dict[str, Any]:
    """Double progression for one planned exercise."""
    increment = (
        slot.increment_kg
        if slot.increment_kg is not None
        else slot.exercise.increment_kg
    )
    last_workout, last_sets = await working_sets_before(
        session, slot.exercise_id, current_session_id
    )
    if not last_sets:
        return {
            "weight_kg": slot.start_weight_kg,
            "reps": slot.reps_min,
            "reason": "first time: pick a weight you can do at the planned RIR"
            if slot.start_weight_kg is None
            else "starting weight from the program",
            "last": None,
        }
    top = max(s.weight_kg for s in last_sets)
    top_sets = [s for s in last_sets if s.weight_kg == top]
    last = {
        "day": last_workout.day.isoformat() if last_workout else None,
        "sets": [
            {"weight_kg": s.weight_kg, "reps": s.reps, "rir": s.rir} for s in last_sets
        ],
    }
    enough_sets = len(top_sets) >= slot.sets
    all_top = all(s.reps >= slot.reps_max for s in top_sets)
    rir_known = [s.rir for s in top_sets if s.rir is not None]
    easy_enough = all(r >= slot.rir_min for r in rir_known)
    too_hard = any(r < slot.rir_min for r in rir_known) or any(
        s.reps < slot.reps_min for s in top_sets
    )
    if enough_sets and all_top and easy_enough:
        return {
            "weight_kg": _round_to(top + increment, 0.25),
            "reps": slot.reps_min,
            "reason": f"all {len(top_sets)} sets hit {slot.reps_max} reps at RIR ≥ {slot.rir_min:g}: +{increment:g} kg",
            "last": last,
        }
    if too_hard:
        return {
            "weight_kg": top,
            "reps": slot.reps_min,
            "reason": "last time was harder than planned (low RIR or missed reps): same weight",
            "last": last,
        }
    best_reps = min(s.reps for s in top_sets)
    return {
        "weight_kg": top,
        "reps": min(best_reps + 1, slot.reps_max),
        "reason": f"same weight, aim for {min(best_reps + 1, slot.reps_max)} reps (up to {slot.reps_max})",
        "last": last,
    }


async def best_e1rm(
    session: AsyncSession, exercise_id: int, exclude_set_id: int | None = None
) -> float | None:
    stmt = select(func.max(WorkoutSet.e1rm)).where(
        WorkoutSet.exercise_id == exercise_id, WorkoutSet.is_warmup.is_(False)
    )
    if exclude_set_id is not None:
        stmt = stmt.where(WorkoutSet.id != exclude_set_id)
    return (await session.execute(stmt)).scalar_one_or_none()


async def rep_best(
    session: AsyncSession, exercise_id: int, reps: int, exclude_set_id: int
) -> float | None:
    return (
        await session.execute(
            select(func.max(WorkoutSet.weight_kg)).where(
                WorkoutSet.exercise_id == exercise_id,
                WorkoutSet.is_warmup.is_(False),
                WorkoutSet.reps >= reps,
                WorkoutSet.id != exclude_set_id,
            )
        )
    ).scalar_one_or_none()


async def _planned_weight(
    session: AsyncSession, workout: WorkoutSession, exercise: Exercise
) -> float | None:
    """Today's working weight for warmup detection: the plan's suggestion,
    else last time's top working weight."""
    if workout.program_day_id:
        day = await session.get(ProgramDay, workout.program_day_id)
        for slot in day.exercises if day else []:
            if slot.exercise_id == exercise.id:
                suggested = await suggestion(session, slot, workout.id)
                if suggested["weight_kg"]:
                    return suggested["weight_kg"]
    _, last_sets = await working_sets_before(session, exercise.id, workout.id)
    return max((s.weight_kg for s in last_sets), default=None)


def set_dict(item: WorkoutSet) -> dict[str, Any]:
    return {
        "id": item.id,
        "session_id": item.session_id,
        "exercise_id": item.exercise_id,
        "exercise": item.exercise.name if item.exercise else None,
        "weight_kg": item.weight_kg,
        "reps": item.reps,
        "rir": item.rir,
        "warmup": item.is_warmup,
        "e1rm": item.e1rm,
        "note": item.note,
    }


async def log_sets(
    session: AsyncSession, sets: list[dict[str, Any]], session_id: Any = None
) -> dict[str, Any]:
    """Log sets into a workout (today's open one, started if needed)."""
    # Resolve every exercise first: an unknown one logs (and starts) nothing.
    resolved: list[tuple[dict[str, Any], Exercise]] = []
    for item in sets:
        resolved.append((item, await resolve_exercise(session, item.get("exercise"))))
    if session_id not in (None, ""):
        workout = await get_session(session, session_id)
    else:
        workout = await open_session(session) or await start_session(session)
    started_now = not workout.sets
    logged: list[WorkoutSet] = []
    prs: list[dict[str, Any]] = []
    needs_rir: list[int] = []
    for item, exercise in resolved:
        weight = _num(item.get("weight_kg"), "weight_kg", required=True) or 0.0
        reps = int(_num(item.get("reps"), "reps", required=True, minimum=0) or 0)
        rir = _num(item.get("rir"), "rir")
        warmup = item.get("warmup")
        if warmup is None:
            if rir is not None:
                warmup = False
            else:
                done = [
                    s
                    for s in workout.sets
                    if s.exercise_id == exercise.id and not s.is_warmup
                ]
                planned = (
                    None if done else await _planned_weight(session, workout, exercise)
                )
                warmup = bool(planned and weight < planned * WARMUP_SHARE)
        warmup = bool(warmup)
        row = WorkoutSet(
            session_id=workout.id,
            exercise_id=exercise.id,
            exercise=exercise,
            weight_kg=weight,
            reps=reps,
            rir=None if warmup else rir,
            is_warmup=warmup,
            e1rm=None if warmup else e1rm(weight, reps, rir),
            note=(str(item.get("note") or "").strip() or None),
        )
        workout.sets.append(row)
        await session.flush()
        logged.append(row)
        if not warmup and rir is None:
            needs_rir.append(row.id)
        if not warmup and row.e1rm:
            previous = await best_e1rm(session, exercise.id, row.id)
            if previous is not None and row.e1rm > previous:
                prs.append(
                    {
                        "exercise": exercise.name,
                        "type": "e1RM",
                        "value": row.e1rm,
                        "previous": previous,
                    }
                )
            heaviest = await rep_best(session, exercise.id, reps, row.id)
            if heaviest is not None and weight > heaviest:
                prs.append(
                    {
                        "exercise": exercise.name,
                        "type": f"{reps}-rep",
                        "value": weight,
                        "previous": heaviest,
                    }
                )
    await session.commit()
    result: dict[str, Any] = {
        "session_id": workout.id,
        "logged": [set_dict(s) for s in logged],
    }
    if prs:
        result["prs"] = prs
    if needs_rir:
        result["needs_rir"] = needs_rir
        result["note"] = (
            "Working set(s) without RIR: ask the user for the RIR (or whether it was a "
            "warmup) and update_set them."
        )
    if started_now and workout.energy is None:
        result["ask_energy"] = "New workout: ask how energized the user feels (1–5)."
    return result


async def update_set(
    session: AsyncSession, set_id: Any, args: dict[str, Any]
) -> WorkoutSet:
    try:
        item = await session.get(WorkoutSet, int(set_id))
    except (TypeError, ValueError):
        item = None
    if item is None:
        raise _err(f"No set with id {set_id}", 404)
    if args.get("exercise"):
        item.exercise = await resolve_exercise(session, args["exercise"])
        item.exercise_id = item.exercise.id
    if args.get("weight_kg") not in (None, ""):
        item.weight_kg = _num(args["weight_kg"], "weight_kg") or 0.0
    if args.get("reps") not in (None, ""):
        item.reps = int(_num(args["reps"], "reps") or 0)
    if "rir" in args and args["rir"] not in (None, ""):
        item.rir = _num(args["rir"], "rir")
        item.is_warmup = False
    if "warmup" in args and args["warmup"] is not None:
        item.is_warmup = bool(args["warmup"])
        if item.is_warmup:
            item.rir = None
    if "note" in args:
        item.note = str(args.get("note") or "").strip() or None
    item.e1rm = None if item.is_warmup else e1rm(item.weight_kg, item.reps, item.rir)
    await session.commit()
    await session.refresh(item)
    return item


async def delete_set(session: AsyncSession, set_id: Any) -> dict[str, Any]:
    item = await session.get(WorkoutSet, int(set_id)) if str(set_id).isdigit() else None
    if item is None:
        raise _err(f"No set with id {set_id}", 404)
    data = set_dict(item)
    await session.delete(item)
    await session.commit()
    return data


def _group_sets(sets: list[WorkoutSet]) -> list[dict[str, Any]]:
    groups: dict[int, dict[str, Any]] = {}
    for item in sets:
        group = groups.setdefault(
            item.exercise_id,
            {
                "exercise_id": item.exercise_id,
                "exercise": item.exercise.name,
                "sets": [],
            },
        )
        group["sets"].append(set_dict(item))
    for group in groups.values():
        working = [s for s in group["sets"] if not s["warmup"]]
        group["working_sets"] = len(working)
        group["best_e1rm"] = (
            max((s["e1rm"] or 0 for s in working), default=None) or None
        )
    return list(groups.values())


async def session_view(
    session: AsyncSession, workout: WorkoutSession
) -> dict[str, Any]:
    """A workout with its plan (per exercise: target and suggestion) and sets."""
    plan: list[dict[str, Any]] = []
    if workout.program_day_id:
        day = await session.get(ProgramDay, workout.program_day_id)
        for slot in day.exercises if day else []:
            done = [
                s
                for s in workout.sets
                if s.exercise_id == slot.exercise_id and not s.is_warmup
            ]
            plan.append(
                {
                    **slot_dict(slot),
                    "suggested": await suggestion(session, slot, workout.id),
                    "done_sets": len(done),
                }
            )
    return {
        "id": workout.id,
        "day": workout.day.isoformat(),
        "name": workout.name,
        "program_day_id": workout.program_day_id,
        "energy": workout.energy,
        "notes": workout.notes,
        "started_at": workout.started_at.isoformat() if workout.started_at else None,
        "ended_at": workout.ended_at.isoformat() if workout.ended_at else None,
        "plan": plan,
        "exercises": _group_sets(list(workout.sets)),
    }


async def plan_preview(session: AsyncSession, day: ProgramDay) -> dict[str, Any]:
    return {
        "program_day_id": day.id,
        "name": day.name,
        "weekday": day.weekday,
        "exercises": [
            {**slot_dict(slot), "suggested": await suggestion(session, slot)}
            for slot in day.exercises
        ],
    }


async def history(
    session: AsyncSession, limit: int = 20, before: Any = None
) -> list[dict[str, Any]]:
    stmt = (
        select(WorkoutSession)
        .order_by(WorkoutSession.day.desc(), WorkoutSession.started_at.desc())
        .limit(limit)
    )
    if before not in (None, ""):
        stmt = stmt.where(WorkoutSession.day < parse_day(before))
    workouts = list((await session.execute(stmt)).scalars())
    result = []
    for workout in workouts:
        groups = _group_sets(list(workout.sets))
        result.append(
            {
                "id": workout.id,
                "day": workout.day.isoformat(),
                "name": workout.name,
                "energy": workout.energy,
                "finished": workout.ended_at is not None,
                "exercises": [
                    {
                        "exercise": g["exercise"],
                        "working_sets": g["working_sets"],
                        "top": max(
                            (
                                (s["weight_kg"], s["reps"])
                                for s in g["sets"]
                                if not s["warmup"]
                            ),
                            default=None,
                        ),
                        "best_e1rm": g["best_e1rm"],
                    }
                    for g in groups
                ],
            }
        )
    return result


async def exercise_stats(session: AsyncSession, ident: Any) -> dict[str, Any]:
    """PRs and e1RM history of one exercise."""
    exercise = await resolve_exercise(session, ident)
    rows = (
        await session.execute(
            select(WorkoutSet, WorkoutSession.day)
            .join(WorkoutSession, WorkoutSession.id == WorkoutSet.session_id)
            .where(
                WorkoutSet.exercise_id == exercise.id, WorkoutSet.is_warmup.is_(False)
            )
            .order_by(WorkoutSession.day, WorkoutSet.id)
        )
    ).all()
    per_day: dict[date, dict[str, Any]] = {}
    rep_prs: dict[int, dict[str, Any]] = {}
    best: dict[str, Any] | None = None
    for item, day in rows:
        entry = per_day.setdefault(
            day,
            {
                "day": day.isoformat(),
                "best_e1rm": None,
                "top_weight": 0.0,
                "working_sets": 0,
                "volume_kg": 0.0,
            },
        )
        entry["working_sets"] += 1
        entry["volume_kg"] = round(entry["volume_kg"] + item.weight_kg * item.reps, 1)
        entry["top_weight"] = max(entry["top_weight"], item.weight_kg)
        if item.e1rm and (entry["best_e1rm"] is None or item.e1rm > entry["best_e1rm"]):
            entry["best_e1rm"] = item.e1rm
        if item.e1rm and (best is None or item.e1rm > best["e1rm"]):
            best = {
                "e1rm": item.e1rm,
                "weight_kg": item.weight_kg,
                "reps": item.reps,
                "rir": item.rir,
                "day": day.isoformat(),
            }
        for reps in range(1, min(item.reps, 15) + 1):
            current = rep_prs.get(reps)
            if current is None or item.weight_kg > current["weight_kg"]:
                rep_prs[reps] = {
                    "reps": reps,
                    "weight_kg": item.weight_kg,
                    "day": day.isoformat(),
                }
    return {
        "exercise": exercise_dict(exercise),
        "best_e1rm": best,
        "rep_prs": [rep_prs[r] for r in sorted(rep_prs)],
        "history": list(per_day.values()),
    }


async def records(session: AsyncSession) -> list[dict[str, Any]]:
    """Best e1RM per exercise (every exercise with working sets)."""
    rows = (
        await session.execute(
            select(WorkoutSet, WorkoutSession.day)
            .join(WorkoutSession, WorkoutSession.id == WorkoutSet.session_id)
            .where(WorkoutSet.is_warmup.is_(False), WorkoutSet.e1rm.is_not(None))
        )
    ).all()
    best: dict[int, dict[str, Any]] = {}
    last: dict[int, date] = defaultdict(lambda: date.min)
    for item, day in rows:
        last[item.exercise_id] = max(last[item.exercise_id], day)
        current = best.get(item.exercise_id)
        if current is None or item.e1rm > current["e1rm"]:
            best[item.exercise_id] = {
                "exercise_id": item.exercise_id,
                "exercise": item.exercise.name,
                "kind": item.exercise.kind,
                "e1rm": item.e1rm,
                "weight_kg": item.weight_kg,
                "reps": item.reps,
                "rir": item.rir,
                "day": day.isoformat(),
            }
    order = {"main": 0, "variation": 1, "accessory": 2}
    for exercise_id, record in best.items():
        record["last_trained"] = last[exercise_id].isoformat()
    return sorted(best.values(), key=lambda r: (order.get(r["kind"], 3), r["exercise"]))


async def energy_overview(
    session: AsyncSession, days: int = 60
) -> list[dict[str, Any]]:
    """Energy rating next to how the workout went (for spotting patterns)."""
    since = today() - timedelta(days=days)
    workouts = (
        await session.execute(
            select(WorkoutSession)
            .options(selectinload(WorkoutSession.sets))
            .where(WorkoutSession.day >= since, WorkoutSession.energy.is_not(None))
            .order_by(WorkoutSession.day)
        )
    ).scalars()
    workouts = list(workouts)
    sleep = {
        row.day: row.sleep_minutes
        for row in (
            await session.execute(select(BodyDaily).where(BodyDaily.day >= since))
        ).scalars()
    }
    return [
        {
            "day": w.day.isoformat(),
            "name": w.name,
            "energy": w.energy,
            "sleep_minutes": sleep.get(w.day),
            "working_sets": sum(1 for s in w.sets if not s.is_warmup),
        }
        for w in workouts
    ]


# --- tools --------------------------------------------------------------------------------------


def _wrap(exc: TrainingError) -> ToolError:
    return ToolError(str(exc))


async def _list_exercises(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    query = _norm(str(args.get("query") or ""))
    async with ctx.session_factory() as session:
        exercises = await all_exercises(session)
    if query:
        exercises = [
            e
            for e in exercises
            if any(query in k for k in _keys(e)) or query in (e.muscle or "")
        ]
    return {"exercises": [exercise_dict(e) for e in exercises]}


async def _create_exercise(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            return {"created": exercise_dict(await create_exercise(session, args))}
        except TrainingError as exc:
            raise _wrap(exc) from exc


async def _update_exercise(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            return {
                "updated": exercise_dict(
                    await update_exercise(session, args.get("exercise"), args)
                )
            }
        except TrainingError as exc:
            raise _wrap(exc) from exc


async def _log_sets(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            if args.get("text"):
                sets = parse_sets(str(args["text"]))
            else:
                sets = list(args.get("sets") or [])
                for item in sets:
                    item.setdefault("exercise", args.get("exercise"))
            if not sets:
                raise _err("Give text like 'rdl 40x6 rir 2' or exercise + sets")
            return await log_sets(session, sets, args.get("session_id"))
        except TrainingError as exc:
            raise _wrap(exc) from exc


async def _update_set(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            ids = args.get("set_ids") or [args.get("set_id")]
            return {
                "updated": [
                    set_dict(await update_set(session, i, args))
                    for i in ids
                    if i is not None
                ]
            }
        except TrainingError as exc:
            raise _wrap(exc) from exc


async def _prepare_delete_set(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        item = await session.get(WorkoutSet, int(args.get("set_id") or 0))
        if item is None:
            raise ToolError(f"No set with id {args.get('set_id')}")
        kind = (
            "warmup"
            if item.is_warmup
            else f"RIR {item.rir:g}"
            if item.rir is not None
            else "no RIR"
        )
        return {
            **args,
            "_set": f"{item.exercise.name} {item.weight_kg:g}×{item.reps} ({kind})",
        }


async def _delete_set(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            return {"deleted": await delete_set(session, args.get("set_id"))}
        except TrainingError as exc:
            raise _wrap(exc) from exc


async def _start_workout(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            workout = await start_session(
                session, args.get("program_day"), args.get("energy"), args.get("day")
            )
            view = await session_view(session, workout)
        except TrainingError as exc:
            raise _wrap(exc) from exc
    if view["energy"] is None:
        view["ask_energy"] = "Ask how energized the user feels (1–5)."
    return view


async def _update_workout(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            workout_id = args.get("session_id") or (
                w.id if (w := await open_session(session)) else None
            )
            if workout_id is None:
                raise _err("No workout today; give session_id")
            workout = await update_session(session, workout_id, args)
            return await session_view(session, workout)
        except TrainingError as exc:
            raise _wrap(exc) from exc


async def _workout_today(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            if args.get("session_id"):
                return await session_view(
                    session, await get_session(session, args["session_id"])
                )
            workout = await open_session(session)
            if workout is not None:
                return await session_view(session, workout)
            day = (
                await find_program_day(session, args["program_day"])
                if args.get("program_day")
                else await next_program_day(session)
            )
        except TrainingError as exc:
            raise _wrap(exc) from exc
        if day is None:
            return {"note": "No workout started and no active program."}
        return {"not_started": True, "next": await plan_preview(session, day)}


async def _prepare_delete_workout(
    ctx: ToolContext, args: dict[str, Any]
) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            workout = await get_session(session, args.get("session_id"))
        except TrainingError as exc:
            raise _wrap(exc) from exc
        return {
            **args,
            "_workout": f"{workout.name or 'Workout'} on {workout.day:%a %d %b} ({len(workout.sets)} sets)",
        }


async def _delete_workout(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            return {"deleted": await delete_session(session, args.get("session_id"))}
        except TrainingError as exc:
            raise _wrap(exc) from exc


async def _workout_history(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        return {
            "workouts": await history(
                session, int(args.get("limit") or 10), args.get("before")
            )
        }


async def _exercise_stats(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            return await exercise_stats(session, args.get("exercise"))
        except TrainingError as exc:
            raise _wrap(exc) from exc


async def _personal_records(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        return {"records": await records(session)}


async def _save_program(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            program = await save_program(
                session,
                args.get("name"),
                args.get("days"),
                args.get("activate", True),
                args.get("notes"),
            )
            return {"saved": program_dict(program)}
        except TrainingError as exc:
            raise _wrap(exc) from exc


async def _list_programs(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        return {"programs": [program_dict(p) for p in await list_programs(session)]}


async def _activate_program(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            return {
                "active": program_dict(
                    await activate_program(session, args.get("name"))
                )
            }
        except TrainingError as exc:
            raise _wrap(exc) from exc


async def _delete_program(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            return {"deleted": await delete_program(session, args.get("name"))}
        except TrainingError as exc:
            raise _wrap(exc) from exc


SET_ITEM = obj(
    {
        "exercise": {"type": "string"},
        "weight_kg": {
            "type": "number",
            "description": "0 for bodyweight; added kg for weighted pull-ups/dips",
        },
        "reps": {"type": "integer"},
        "rir": {"type": "number", "description": "Reps in reserve (not for warmups)"},
        "warmup": {
            "type": "boolean",
            "description": "Leave out to detect automatically",
        },
        "note": {"type": "string"},
    },
    ["weight_kg", "reps"],
)

PROGRAM_SLOT = obj(
    {
        "exercise": {"type": "string"},
        "sets": {"type": "integer", "description": "Planned working sets"},
        "reps": {"type": "string", "description": "'5' or a range '6-8'"},
        "rir": {"type": "string", "description": "'2' or a range '2-3'"},
        "increment_kg": {
            "type": "number",
            "description": "Weight jump; default from the exercise",
        },
        "start_weight_kg": {"type": "number"},
        "notes": {"type": "string"},
    },
    ["exercise"],
)


register(
    Tool(
        name="log_sets",
        description=(
            "Log gym sets. Easiest: text in gym notation, e.g. 'rdl 40x6 rir 2', "
            "'squat 60x5 wu, 80x3 wu, 100x5x3 @2' (x3 at the end = 3 sets, @2 = RIR 2, "
            "wu = warmup, bw = bodyweight, bw+10 = 10 kg added). Pass the user's words "
            "as they said them. Uses today's workout (starts one if needed). Unknown "
            "exercise → ask the user whether to add it (create_exercise), never pick "
            "another one yourself."
        ),
        parameters=obj(
            {
                "text": {"type": "string"},
                "exercise": {"type": "string"},
                "sets": {"type": "array", "items": SET_ITEM},
                "session_id": {"type": "integer"},
            }
        ),
        run=_log_sets,
        confirm=True,
        summarize=lambda a: f"Log sets: {a.get('text') or a.get('exercise')}",
        label="Logging sets…",
    )
)

register(
    Tool(
        name="update_set",
        description=(
            "Change logged set(s): RIR (the user tells it afterwards), weight, reps, "
            "exercise, or warmup true/false. set_id or set_ids from log_sets/workout_today."
        ),
        parameters=obj(
            {
                "set_id": {"type": "integer"},
                "set_ids": {"type": "array", "items": {"type": "integer"}},
                "rir": {"type": "number"},
                "weight_kg": {"type": "number"},
                "reps": {"type": "integer"},
                "exercise": {"type": "string"},
                "warmup": {"type": "boolean"},
                "note": {"type": "string"},
            }
        ),
        run=_update_set,
        confirm=True,
        summarize=lambda a: f"Change set {a.get('set_id') or a.get('set_ids')}",
        label="Updating the set…",
    )
)

register(
    Tool(
        name="delete_set",
        description="Remove a logged set.",
        parameters=obj({"set_id": {"type": "integer"}}, ["set_id"]),
        run=_delete_set,
        confirm=True,
        destructive=True,
        prepare=_prepare_delete_set,
        summarize=lambda a: f"Delete set: {a.get('_set') or a.get('set_id')}",
        label="Deleting the set…",
    )
)

register(
    Tool(
        name="start_workout",
        description=(
            "Start today's workout: program_day = a day name or weekday of the active "
            "program (default: today's). energy = how energized the user feels, "
            "1 (drained) – 5 (great). Returns the plan with suggested weights."
        ),
        parameters=obj(
            {
                "program_day": {"type": "string"},
                "energy": {"type": "integer", "minimum": 1, "maximum": 5},
                "day": {
                    "type": "string",
                    "description": "Only for logging a past workout",
                },
            }
        ),
        run=_start_workout,
        confirm=True,
        summarize=lambda a: f"Start workout {a.get('program_day') or ''}".strip(),
        label="Starting the workout…",
    )
)

register(
    Tool(
        name="update_workout",
        description=(
            "Change today's (or session_id's) workout: energy 1–5, notes, program_day, "
            "finish=true when the user is done."
        ),
        parameters=obj(
            {
                "session_id": {"type": "integer"},
                "energy": {"type": "integer", "minimum": 1, "maximum": 5},
                "notes": {"type": "string"},
                "program_day": {"type": "string"},
                "finish": {"type": "boolean"},
            }
        ),
        run=_update_workout,
        confirm=True,
        summarize=lambda a: "Finish workout" if a.get("finish") else "Update workout",
        label="Updating the workout…",
    )
)

register(
    Tool(
        name="delete_workout",
        description="Delete a whole workout with its sets.",
        parameters=obj({"session_id": {"type": "integer"}}, ["session_id"]),
        run=_delete_workout,
        confirm=True,
        destructive=True,
        prepare=_prepare_delete_workout,
        summarize=lambda a: (
            f"Delete workout: {a.get('_workout') or a.get('session_id')}"
        ),
        label="Deleting the workout…",
    )
)

register(
    Tool(
        name="workout_today",
        description=(
            "Today's workout: planned exercises with sets/reps/RIR and the suggested "
            "weight (double progression, with last time's sets), and what's logged "
            "(set ids). If none started: the next program day as a preview."
        ),
        parameters=obj(
            {"session_id": {"type": "integer"}, "program_day": {"type": "string"}}
        ),
        run=_workout_today,
        label="Reading the workout…",
    )
)

register(
    Tool(
        name="workout_history",
        description="Recent workouts: per exercise working sets, top set and best e1RM.",
        parameters=obj({"limit": {"type": "integer"}, "before": {"type": "string"}}),
        run=_workout_history,
        label="Reading workouts…",
    )
)

register(
    Tool(
        name="exercise_stats",
        description="One exercise's best e1RM, rep PRs (heaviest weight per rep count) and e1RM per workout.",
        parameters=obj({"exercise": {"type": "string"}}, ["exercise"]),
        run=_exercise_stats,
        label="Reading stats…",
    )
)

register(
    Tool(
        name="personal_records",
        description="Best estimated 1RM of every exercise (big three first).",
        parameters=obj({}),
        run=_personal_records,
        label="Reading PRs…",
    )
)

register(
    Tool(
        name="list_exercises",
        description="The exercise list (names, aliases, kind, muscle). query filters it.",
        parameters=obj({"query": {"type": "string"}}),
        run=_list_exercises,
        label="Reading exercises…",
    )
)

register(
    Tool(
        name="create_exercise",
        description=(
            "Add an exercise to the global list (only after the user agreed). "
            "aliases = short names the user types ('db press'); kind main/variation/"
            "accessory; increment_kg = usual weight jump."
        ),
        parameters=obj(
            {
                "name": {"type": "string"},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "kind": {"type": "string", "enum": ["main", "variation", "accessory"]},
                "muscle": {"type": "string"},
                "equipment": {
                    "type": "string",
                    "enum": [
                        "barbell",
                        "dumbbell",
                        "machine",
                        "cable",
                        "bodyweight",
                        "other",
                    ],
                },
                "increment_kg": {"type": "number"},
            },
            ["name"],
        ),
        run=_create_exercise,
        confirm=True,
        summarize=lambda a: f"Add exercise: {a.get('name')}",
        label="Adding the exercise…",
    )
)

register(
    Tool(
        name="update_exercise",
        description="Rename an exercise, add aliases (add_aliases), or change kind/muscle/increment.",
        parameters=obj(
            {
                "exercise": {"type": "string"},
                "name": {"type": "string"},
                "add_aliases": {"type": "array", "items": {"type": "string"}},
                "kind": {"type": "string", "enum": ["main", "variation", "accessory"]},
                "muscle": {"type": "string"},
                "increment_kg": {"type": "number"},
            },
            ["exercise"],
        ),
        run=_update_exercise,
        confirm=True,
        summarize=lambda a: f"Change exercise: {a.get('exercise')}",
        label="Updating the exercise…",
    )
)

register(
    Tool(
        name="save_program",
        description=(
            "Create a training program, or replace the days of the program with this "
            "name. days: [{name, weekday ('monday'…), exercises: [{exercise, sets, "
            "reps '5' or '6-8', rir '2-3', increment_kg, start_weight_kg}]}]. Planned "
            "sets are a guide; the user can always log more or fewer. activate "
            "(default true) makes it the active program."
        ),
        parameters=obj(
            {
                "name": {"type": "string"},
                "days": {
                    "type": "array",
                    "items": obj(
                        {
                            "name": {"type": "string"},
                            "weekday": {"type": "string"},
                            "exercises": {"type": "array", "items": PROGRAM_SLOT},
                        },
                        ["name", "exercises"],
                    ),
                },
                "activate": {"type": "boolean"},
                "notes": {"type": "string"},
            },
            ["name", "days"],
        ),
        run=_save_program,
        confirm=True,
        summarize=lambda a: (
            f"Save program: {a.get('name')} ({len(a.get('days') or [])} days)"
        ),
        label="Saving the program…",
    )
)

register(
    Tool(
        name="list_programs",
        description="The training programs with their days and planned exercises.",
        parameters=obj({}),
        run=_list_programs,
        label="Reading programs…",
    )
)

register(
    Tool(
        name="activate_program",
        description="Make a program the active one.",
        parameters=obj({"name": {"type": "string"}}, ["name"]),
        run=_activate_program,
        confirm=True,
        summarize=lambda a: f"Activate program: {a.get('name')}",
        label="Activating the program…",
    )
)

register(
    Tool(
        name="delete_program",
        description="Delete a program (logged workouts stay).",
        parameters=obj({"name": {"type": "string"}}, ["name"]),
        run=_delete_program,
        confirm=True,
        destructive=True,
        summarize=lambda a: f"Delete program: {a.get('name')}",
        label="Deleting the program…",
    )
)


async def _workout_energy(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        return {"workouts": await energy_overview(session, int(args.get("days") or 60))}


register(
    Tool(
        name="workout_energy",
        description=(
            "Per workout: the energy rating (1–5), that night's sleep from the watch "
            "and the number of working sets — to spot how sleep affects training."
        ),
        parameters=obj({"days": {"type": "integer", "description": "How far back (default 60)"}}),
        run=_workout_energy,
        label="Comparing energy and sleep…",
    )
)
