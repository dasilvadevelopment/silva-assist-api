"""Training: exercises, workout templates, workouts and their sets.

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
    TemplateExercise,
    TemplateVersion,
    WorkoutSession,
    WorkoutSet,
    WorkoutTemplate,
)
from app.services.nutrition import parse_day
from app.services.planner import today, tz
from app.services.tools import Tool, ToolContext, ToolError, obj, register

logger = logging.getLogger(__name__)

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


# --- templates ------------------------------------------------------------------------
#
# A template ("Squat day") is a reusable workout. Its exercise list lives in
# numbered versions: a structural change (exercise added, removed, swapped or
# moved; other sets, reps, RIR or increment) makes a new version and old
# versions never change, so every logged workout keeps pointing at exactly
# what was planned. Slot notes and starting weights, and the template's own
# name/notes/archived flag, are edited in place. Templates in the rotation
# (not archived) are done in ``position`` order: the next workout is the
# template after the one done last.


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


def _title(value: Any) -> str:
    title = " ".join(str(value or "").split())[:100]
    if not title:
        raise _err("name is required")
    return title


def _text(value: Any) -> str | None:
    return str(value or "").strip() or None


async def _build_slots(session: AsyncSession, exercises: Any) -> list[TemplateExercise]:
    if not isinstance(exercises, list) or not exercises:
        raise _err("exercises must be a non-empty list of {exercise, sets, reps, rir}")
    unknown: list[str] = []
    built: list[TemplateExercise] = []
    for position, slot in enumerate(exercises):
        if isinstance(slot, (str, int)):
            slot = {"exercise": slot}
        if not isinstance(slot, dict):
            raise _err("exercises must be a list of {exercise, sets, reps, rir}")
        ident = slot.get("exercise") or slot.get("exercise_id") or slot.get("name")
        try:
            exercise = await resolve_exercise(session, ident)
        except TrainingError:
            unknown.append(str(ident))
            continue
        reps = _range(slot.get("reps"), "reps", (5, 5))
        rir = _range(slot.get("rir"), "rir", (2, 3))
        sets = int(_num(slot.get("sets"), "sets") or 3)
        increment = _num(slot.get("increment_kg"), "increment_kg")
        # Reading a template shows the exercise's own increment; passing that
        # back unchanged must not count as a change.
        if increment == exercise.increment_kg:
            increment = None
        built.append(
            TemplateExercise(
                exercise_id=exercise.id,
                exercise=exercise,
                position=position,
                sets=max(1, min(sets, 20)),
                reps_min=int(reps[0]),
                reps_max=int(reps[1]),
                rir_min=rir[0],
                rir_max=rir[1],
                increment_kg=increment,
                start_weight_kg=_num(slot.get("start_weight_kg"), "start_weight_kg"),
                notes=_text(slot.get("notes")),
            )
        )
    if unknown:
        raise _err(
            "Unknown exercises: "
            + ", ".join(dict.fromkeys(unknown))
            + ". Ask the user whether to add them (create_exercise), then try again.",
            404,
        )
    return built


def _structure(slot: TemplateExercise) -> tuple[Any, ...]:
    """What makes two slots the same plan (notes and start weight don't)."""
    return (
        slot.exercise_id,
        slot.sets,
        slot.reps_min,
        slot.reps_max,
        slot.rir_min,
        slot.rir_max,
        slot.increment_kg,
    )


def latest(template: WorkoutTemplate) -> TemplateVersion | None:
    return template.versions[-1] if template.versions else None


async def _find_by_name(session: AsyncSession, name: str) -> WorkoutTemplate | None:
    wanted = _norm(name)
    for template in await list_templates(session):
        if _norm(template.name) == wanted:
            return template
    return None


async def get_template(session: AsyncSession, ident: Any) -> WorkoutTemplate:
    """A template by id, name, or a part of the name that fits only one
    ("squat" → "Squat day")."""
    if isinstance(ident, int) or str(ident).strip().isdigit():
        found = await session.get(WorkoutTemplate, int(ident))
        if found is not None:
            return found
    wanted = _norm(str(ident or ""))
    templates = await list_templates(session)
    if wanted:
        for template in templates:
            if _norm(template.name) == wanted:
                return template
        partial = [t for t in templates if wanted in _norm(t.name)]
        active = [t for t in partial if not t.archived]
        for options in (active, partial):
            if len(options) == 1:
                return options[0]
    names = ", ".join(t.name for t in templates) or "none yet"
    raise _err(f"No template {ident!r} (templates: {names})", 404)


async def list_templates(
    session: AsyncSession, include_archived: bool = True
) -> list[WorkoutTemplate]:
    stmt = select(WorkoutTemplate).order_by(
        WorkoutTemplate.archived, WorkoutTemplate.position, WorkoutTemplate.id
    )
    if not include_archived:
        stmt = stmt.where(WorkoutTemplate.archived.is_(False))
    return list((await session.execute(stmt)).scalars())


def _apply_slots(
    template: WorkoutTemplate, slots: list[TemplateExercise], note: Any
) -> str:
    """New version when the plan changed; notes/start weights in place.
    Returns created | new_version | updated | unchanged."""
    current = latest(template)
    if current is not None and [_structure(s) for s in current.exercises] == [
        _structure(s) for s in slots
    ]:
        changed = False
        for old, new in zip(current.exercises, slots, strict=True):
            if (old.notes, old.start_weight_kg) != (new.notes, new.start_weight_kg):
                old.notes, old.start_weight_kg = new.notes, new.start_weight_kg
                changed = True
        return "updated" if changed else "unchanged"
    template.versions.append(
        TemplateVersion(
            number=current.number + 1 if current else 1,
            note=_text(note),
            exercises=slots,
        )
    )
    return "new_version" if current else "created"


async def save_template(
    session: AsyncSession,
    name: Any,
    exercises: Any,
    change_note: Any = None,
    notes: Any = None,
) -> tuple[WorkoutTemplate, str]:
    """Create a template, or give the one with this name its new exercise
    list (a new version when the plan changed)."""
    title = _title(name)
    slots = await _build_slots(session, exercises)
    template = await _find_by_name(session, title)
    if template is None:
        last = (
            await session.execute(select(func.max(WorkoutTemplate.position)))
        ).scalar_one_or_none()
        template = WorkoutTemplate(
            name=title, position=(last + 1) if last is not None else 0, versions=[]
        )
        session.add(template)
    status = _apply_slots(template, slots, change_note)
    if notes is not None:
        template.notes = _text(notes)
    await session.commit()
    return await _reload(session, template.id), status


async def _reload(session: AsyncSession, template_id: int) -> WorkoutTemplate:
    return (
        await session.execute(
            select(WorkoutTemplate)
            .where(WorkoutTemplate.id == template_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def update_template(
    session: AsyncSession, ident: Any, args: dict[str, Any]
) -> tuple[WorkoutTemplate, str]:
    """Rename, notes, archive/unarchive (in place); exercises → maybe a new
    version."""
    template = await get_template(session, ident)
    slots = (
        await _build_slots(session, args["exercises"])
        if args.get("exercises") is not None
        else None
    )
    status = "unchanged"
    if args.get("name") not in (None, ""):
        title = _title(args["name"])
        other = await _find_by_name(session, title)
        if other is not None and other.id != template.id:
            raise _err(f"There is already a template called {other.name!r}", 409)
        if title != template.name:
            template.name, status = title, "updated"
    if "notes" in args and _text(args.get("notes")) != template.notes:
        template.notes, status = _text(args.get("notes")), "updated"
    if args.get("archived") is not None and bool(args["archived"]) != template.archived:
        template.archived, status = bool(args["archived"]), "updated"
        if not template.archived:
            last = (
                await session.execute(
                    select(func.max(WorkoutTemplate.position)).where(
                        WorkoutTemplate.archived.is_(False),
                        WorkoutTemplate.id != template.id,
                    )
                )
            ).scalar_one_or_none()
            template.position = (last + 1) if last is not None else 0
    if slots is not None:
        changed = _apply_slots(template, slots, args.get("change_note"))
        if changed != "unchanged":
            status = changed
    await session.commit()
    return await _reload(session, template.id), status


async def reorder_templates(
    session: AsyncSession, order: Any
) -> list[WorkoutTemplate]:
    """Put the rotation in this order (names or ids); unnamed templates
    keep their order after them."""
    if not isinstance(order, list) or not order:
        raise _err("order must be a list of template names or ids")
    wanted = [await get_template(session, ident) for ident in order]
    rest = [
        t
        for t in await list_templates(session, include_archived=False)
        if t.id not in {w.id for w in wanted}
    ]
    for position, template in enumerate([*dict.fromkeys(wanted), *rest]):
        template.position = position
    await session.commit()
    return await list_templates(session)


async def delete_template(session: AsyncSession, ident: Any) -> str:
    template = await get_template(session, ident)
    name = template.name
    await session.delete(template)
    await session.commit()
    return name


async def template_from_workout(
    session: AsyncSession,
    session_id: Any = None,
    name: Any = None,
    change_note: Any = None,
) -> tuple[WorkoutTemplate, str]:
    """Turn what was logged in a workout into a template (or a new version
    of the template it was done from): per exercise, in the order done, the
    number of working sets, the rep and RIR range and the top weight as the
    starting weight."""
    if session_id not in (None, ""):
        workout = await get_session(session, session_id)
    else:
        workout = await open_session(session)
        if workout is None:
            last = (
                await session.execute(
                    select(WorkoutSession.id)
                    .order_by(
                        WorkoutSession.day.desc(), WorkoutSession.started_at.desc()
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if last is None:
                raise _err("No workout logged yet", 404)
            workout = await get_session(session, last)
    per_exercise: dict[int, list[WorkoutSet]] = {}
    for item in workout.sets:
        if not item.is_warmup:
            per_exercise.setdefault(item.exercise_id, []).append(item)
    if not per_exercise:
        raise _err("That workout has no working sets to make a template from")
    exercises: list[dict[str, Any]] = []
    for exercise_id, sets in per_exercise.items():
        reps = [s.reps for s in sets]
        rirs = [s.rir for s in sets if s.rir is not None]
        exercises.append(
            {
                "exercise": exercise_id,
                "sets": len(sets),
                "reps": f"{min(reps)}-{max(reps)}",
                "rir": f"{min(rirs):g}-{max(rirs):g}" if rirs else None,
                "start_weight_kg": max(s.weight_kg for s in sets),
            }
        )
    if name in (None, ""):
        version = (
            await session.get(TemplateVersion, workout.template_version_id)
            if workout.template_version_id
            else None
        )
        if version is not None:
            name = (await session.get(WorkoutTemplate, version.template_id)).name
        elif workout.name:
            name = workout.name
        else:
            raise _err("Give the template a name (e.g. 'Squat day')")
    template, status = await save_template(
        session,
        name,
        exercises,
        change_note or f"From the workout on {workout.day:%a %d %b %Y}",
    )
    if workout.template_version_id is None and template.versions:
        workout.template_version_id = latest(template).id
        workout.name = template.name
        await session.commit()
    return template, status


def slot_dict(slot: TemplateExercise) -> dict[str, Any]:
    return {
        "id": slot.id,
        "exercise_id": slot.exercise_id,
        "exercise": slot.exercise.name,
        "sets": slot.sets,
        "reps": _span(slot.reps_min, slot.reps_max),
        "reps_min": slot.reps_min,
        "reps_max": slot.reps_max,
        "rir": _span(slot.rir_min, slot.rir_max),
        "rir_min": slot.rir_min,
        "rir_max": slot.rir_max,
        "increment_kg": slot.increment_kg
        if slot.increment_kg is not None
        else slot.exercise.increment_kg,
        "start_weight_kg": slot.start_weight_kg,
        "notes": slot.notes,
    }


def _span(low: float, high: float) -> str:
    return f"{low:g}" if low == high else f"{low:g}-{high:g}"


def _plan_text(slot: TemplateExercise) -> str:
    return (
        f"{slot.sets}×{_span(slot.reps_min, slot.reps_max)} "
        f"@{_span(slot.rir_min, slot.rir_max)}"
    )


def version_changes(
    old: TemplateVersion | None, new: TemplateVersion
) -> list[str]:
    """What changed from one version to the next, in words."""
    if old is None:
        return []

    def keyed(version: TemplateVersion) -> dict[tuple[int, int], TemplateExercise]:
        seen: dict[int, int] = defaultdict(int)
        result = {}
        for slot in version.exercises:
            result[(slot.exercise_id, seen[slot.exercise_id])] = slot
            seen[slot.exercise_id] += 1
        return result

    before, after = keyed(old), keyed(new)
    changes: list[str] = []
    for key, slot in after.items():
        if key not in before:
            changes.append(f"added {slot.exercise.name} ({_plan_text(slot)})")
    for key, slot in before.items():
        if key not in after:
            changes.append(f"removed {slot.exercise.name}")
    for key in before.keys() & after.keys():
        a, b = before[key], after[key]
        parts = []
        if a.sets != b.sets:
            parts.append(f"sets {a.sets} → {b.sets}")
        if (a.reps_min, a.reps_max) != (b.reps_min, b.reps_max):
            parts.append(
                f"reps {_span(a.reps_min, a.reps_max)} → {_span(b.reps_min, b.reps_max)}"
            )
        if (a.rir_min, a.rir_max) != (b.rir_min, b.rir_max):
            parts.append(
                f"RIR {_span(a.rir_min, a.rir_max)} → {_span(b.rir_min, b.rir_max)}"
            )
        if a.increment_kg != b.increment_kg:
            parts.append(
                f"increment {a.increment_kg if a.increment_kg is not None else 'default'}"
                f" → {b.increment_kg if b.increment_kg is not None else 'default'} kg"
            )
        if parts:
            changes.append(f"{b.exercise.name}: {', '.join(parts)}")
    kept_before = [k for k in before if k in after]
    kept_after = [k for k in after if k in before]
    if kept_before != kept_after:
        changes.append(
            "new order: " + ", ".join(after[k].exercise.name for k in kept_after)
        )
    return changes


def version_dict(
    version: TemplateVersion, previous: TemplateVersion | None = None
) -> dict[str, Any]:
    return {
        "id": version.id,
        "number": version.number,
        "note": version.note,
        "created_at": version.created_at.isoformat() if version.created_at else None,
        "exercises": [slot_dict(s) for s in version.exercises],
        "changes": version_changes(previous, version),
    }


def template_dict(template: WorkoutTemplate, history: bool = False) -> dict[str, Any]:
    current = latest(template)
    data: dict[str, Any] = {
        "id": template.id,
        "name": template.name,
        "position": template.position,
        "archived": template.archived,
        "notes": template.notes,
        "version": current.number if current else None,
        "version_id": current.id if current else None,
        "updated_at": current.created_at.isoformat()
        if current and current.created_at
        else None,
        "exercises": [slot_dict(s) for s in current.exercises] if current else [],
    }
    if history:
        versions = template.versions
        data["versions"] = [
            version_dict(v, versions[i - 1] if i else None)
            for i, v in reversed(list(enumerate(versions)))
        ]
    return data


async def next_template(session: AsyncSession) -> WorkoutTemplate | None:
    """The template after the one done last, in rotation order."""
    rotation = await list_templates(session, include_archived=False)
    rotation = [t for t in rotation if t.versions]
    if not rotation:
        return None
    ids = [t.id for t in rotation]
    last = (
        await session.execute(
            select(TemplateVersion.template_id)
            .join(
                WorkoutSession, WorkoutSession.template_version_id == TemplateVersion.id
            )
            .where(TemplateVersion.template_id.in_(ids))
            .order_by(WorkoutSession.day.desc(), WorkoutSession.started_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if last is None:
        return rotation[0]
    return rotation[(ids.index(last) + 1) % len(rotation)]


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


async def start_session(
    session: AsyncSession,
    template: Any = None,
    energy: Any = None,
    day: Any = None,
    notes: Any = None,
) -> WorkoutSession:
    """Start a workout (or return today's unfinished one, updated). Without
    a template, today's new workout follows the rotation."""
    when = parse_day(day)
    workout = await open_session(session) if when == today() else None
    plan: WorkoutTemplate | None = None
    if template not in (None, ""):
        plan = await get_template(session, template)
    elif workout is None and when == today():
        plan = await next_template(session)
    if workout is None:
        workout = WorkoutSession(day=when)
        session.add(workout)
    if plan is not None:
        _use_template(workout, plan)
    if energy not in (None, ""):
        workout.energy = _energy(energy)
    if notes is not None:
        workout.notes = str(notes).strip() or None
    await session.commit()
    return await get_session(session, workout.id)


def _use_template(workout: WorkoutSession, template: WorkoutTemplate) -> None:
    version = latest(template)
    if version is None:
        raise _err(f"Template {template.name!r} has no exercises yet")
    workout.template_version_id = version.id
    workout.name = template.name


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
    if args.get("template") not in (None, ""):
        _use_template(workout, await get_template(session, args["template"]))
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
    session: AsyncSession, slot: TemplateExercise, current_session_id: int | None = None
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
            else "starting weight from the template",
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
    if workout.template_version_id:
        version = await session.get(TemplateVersion, workout.template_version_id)
        for slot in version.exercises if version else []:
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
    version = (
        await session.get(TemplateVersion, workout.template_version_id)
        if workout.template_version_id
        else None
    )
    if version is not None:
        for slot in version.exercises:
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
        "template_id": version.template_id if version else None,
        "template_version_id": workout.template_version_id,
        "template_version": version.number if version else None,
        "energy": workout.energy,
        "notes": workout.notes,
        "started_at": workout.started_at.isoformat() if workout.started_at else None,
        "ended_at": workout.ended_at.isoformat() if workout.ended_at else None,
        "plan": plan,
        "exercises": _group_sets(list(workout.sets)),
    }


async def plan_preview(
    session: AsyncSession, template: WorkoutTemplate
) -> dict[str, Any]:
    version = latest(template)
    return {
        "template_id": template.id,
        "name": template.name,
        "version": version.number if version else None,
        "exercises": [
            {**slot_dict(slot), "suggested": await suggestion(session, slot)}
            for slot in (version.exercises if version else [])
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
    version_ids = {w.template_version_id for w in workouts if w.template_version_id}
    versions = {
        row.id: row
        for row in (
            await session.execute(
                select(
                    TemplateVersion.id,
                    TemplateVersion.number,
                    TemplateVersion.template_id,
                ).where(TemplateVersion.id.in_(version_ids))
            )
        ).all()
    } if version_ids else {}
    result = []
    for workout in workouts:
        groups = _group_sets(list(workout.sets))
        version = versions.get(workout.template_version_id)
        result.append(
            {
                "id": workout.id,
                "day": workout.day.isoformat(),
                "name": workout.name,
                "template_id": version.template_id if version else None,
                "template_version": version.number if version else None,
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
                session, args.get("template"), args.get("energy"), args.get("day")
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
            template = (
                await get_template(session, args["template"])
                if args.get("template")
                else await next_template(session)
            )
        except TrainingError as exc:
            raise _wrap(exc) from exc
        if template is None:
            return {"note": "No workout started and no workout templates yet."}
        return {"not_started": True, "next": await plan_preview(session, template)}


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


async def _save_template(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            template, status = await save_template(
                session,
                args.get("name"),
                args.get("exercises"),
                args.get("change_note"),
                args.get("notes"),
            )
            return {"status": status, "template": template_dict(template)}
        except TrainingError as exc:
            raise _wrap(exc) from exc


async def _list_templates(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        templates = await list_templates(session, bool(args.get("include_archived")))
        upcoming = await next_template(session)
        return {
            "templates": [template_dict(t) for t in templates],
            "next": upcoming.name if upcoming else None,
        }


async def _template_history(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            template = await get_template(session, args.get("template"))
        except TrainingError as exc:
            raise _wrap(exc) from exc
        return template_dict(template, history=True)


async def _update_template(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            changes = {k: args[k] for k in ("name", "notes", "archived") if k in args}
            template, status = await update_template(
                session, args.get("template"), changes
            )
            return {"status": status, "template": template_dict(template)}
        except TrainingError as exc:
            raise _wrap(exc) from exc


async def _reorder_templates(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            templates = await reorder_templates(session, args.get("order"))
        except TrainingError as exc:
            raise _wrap(exc) from exc
        return {"rotation": [t.name for t in templates if not t.archived]}


async def _delete_template(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            return {"deleted": await delete_template(session, args.get("template"))}
        except TrainingError as exc:
            raise _wrap(exc) from exc


async def _save_workout_as_template(
    ctx: ToolContext, args: dict[str, Any]
) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            template, status = await template_from_workout(
                session, args.get("session_id"), args.get("name"), args.get("change_note")
            )
            return {"status": status, "template": template_dict(template)}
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

TEMPLATE_SLOT = obj(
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
            "Start today's workout: template = a workout template name (default: the "
            "next one in the rotation). energy = how energized the user feels, "
            "1 (drained) – 5 (great). Returns the plan with suggested weights."
        ),
        parameters=obj(
            {
                "template": {"type": "string"},
                "energy": {"type": "integer", "minimum": 1, "maximum": 5},
                "day": {
                    "type": "string",
                    "description": "Only for logging a past workout",
                },
            }
        ),
        run=_start_workout,
        confirm=True,
        summarize=lambda a: f"Start workout {a.get('template') or ''}".strip(),
        label="Starting the workout…",
    )
)

register(
    Tool(
        name="update_workout",
        description=(
            "Change today's (or session_id's) workout: energy 1–5, notes, template, "
            "finish=true when the user is done."
        ),
        parameters=obj(
            {
                "session_id": {"type": "integer"},
                "energy": {"type": "integer", "minimum": 1, "maximum": 5},
                "notes": {"type": "string"},
                "template": {"type": "string"},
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
            "(set ids). If none started: the next template in the rotation as a preview."
        ),
        parameters=obj(
            {"session_id": {"type": "integer"}, "template": {"type": "string"}}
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
        name="save_template",
        description=(
            "Create a workout template ('Squat day'), or give an existing one (same "
            "name) its new full exercise list. Before calling: if the user only named "
            "exercises, fill in sensible sets/reps/RIR yourself (e.g. main lifts 3×3-6 "
            "@1-3, variations 3×6-8 @1-2, accessories 3×8-15 @1-2), show the plan as "
            "a short list and save only after the user agrees. To change one exercise "
            "of an existing template, read it (list_templates) and pass the whole list "
            "with the change. A changed plan becomes a new version (old ones are kept); "
            "change_note = why, in the user's words. exercises: [{exercise, sets, reps "
            "'5' or '6-8', rir '2-3', increment_kg, start_weight_kg, notes}]."
        ),
        parameters=obj(
            {
                "name": {"type": "string"},
                "exercises": {"type": "array", "items": TEMPLATE_SLOT},
                "change_note": {"type": "string"},
                "notes": {"type": "string", "description": "Notes on the template"},
            },
            ["name", "exercises"],
        ),
        run=_save_template,
        confirm=True,
        summarize=lambda a: (
            f"Save template: {a.get('name')} ({len(a.get('exercises') or [])} exercises)"
        ),
        label="Saving the template…",
    )
)

register(
    Tool(
        name="list_templates",
        description=(
            "The workout templates in rotation order, each with its current version "
            "and planned exercises, and which one is next. include_archived adds the "
            "archived ones."
        ),
        parameters=obj({"include_archived": {"type": "boolean"}}),
        run=_list_templates,
        label="Reading templates…",
    )
)

register(
    Tool(
        name="template_history",
        description=(
            "All versions of one template, newest first, with what changed in each "
            "(added/removed exercises, sets, reps, RIR) and why."
        ),
        parameters=obj({"template": {"type": "string"}}, ["template"]),
        run=_template_history,
        label="Reading the template history…",
    )
)

register(
    Tool(
        name="update_template",
        description=(
            "Rename a template, change its notes, or archive it (out of the rotation, "
            "history kept) / unarchive it. Exercise changes go through save_template."
        ),
        parameters=obj(
            {
                "template": {"type": "string"},
                "name": {"type": "string"},
                "notes": {"type": "string"},
                "archived": {"type": "boolean"},
            },
            ["template"],
        ),
        run=_update_template,
        confirm=True,
        summarize=lambda a: f"Change template: {a.get('template')}",
        label="Updating the template…",
    )
)

register(
    Tool(
        name="reorder_templates",
        description=(
            "Set the rotation order: order = template names, first is done first. "
            "Templates left out keep their order after these."
        ),
        parameters=obj(
            {"order": {"type": "array", "items": {"type": "string"}}}, ["order"]
        ),
        run=_reorder_templates,
        confirm=True,
        summarize=lambda a: f"Rotation: {', '.join(a.get('order') or [])}",
        label="Reordering templates…",
    )
)

register(
    Tool(
        name="delete_template",
        description=(
            "Delete a template with all its versions (logged workouts stay). To only "
            "take it out of the rotation, archive it with update_template."
        ),
        parameters=obj({"template": {"type": "string"}}, ["template"]),
        run=_delete_template,
        confirm=True,
        destructive=True,
        summarize=lambda a: f"Delete template: {a.get('template')}",
        label="Deleting the template…",
    )
)

register(
    Tool(
        name="save_workout_as_template",
        description=(
            "Make a template from a logged workout (default: today's, else the last "
            "one): per exercise the working sets, rep/RIR range and top weight. With "
            "a name of an existing template, or when the workout was done from one, "
            "it becomes a new version of it."
        ),
        parameters=obj(
            {
                "session_id": {"type": "integer"},
                "name": {"type": "string"},
                "change_note": {"type": "string"},
            }
        ),
        run=_save_workout_as_template,
        confirm=True,
        summarize=lambda a: f"Save workout as template {a.get('name') or ''}".strip(),
        label="Saving the template…",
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
