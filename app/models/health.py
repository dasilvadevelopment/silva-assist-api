"""Health tracking: food and calories, body weight, and training.

Nutrition
    ``foods`` is Silva's own food database: one row per product, store
    specific when it matters ("magere kwark" from Albert Heijn and from
    Jumbo are two rows). Values are per 100 g (or 100 ml). Rows come from
    Open Food Facts (barcode / search), a photo of the label, a web page
    (store site) or manual entry. ``food_entries`` is what was eaten: a
    snapshot of the values at logging time, so editing a food later never
    changes old days.

Training
    ``exercises`` is the global exercise list (with aliases such as "rdl").
    A ``workout_template`` ("Squat day") has numbered ``template_versions``,
    each a frozen list of planned exercises (sets, rep range, RIR range,
    increment); templates rotate in order. A ``workout_session`` is one gym visit; its
    ``workout_sets`` hold weight × reps, RIR and whether it was a warmup.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.files import Base

#: Nutrient columns, all per 100 g/ml on a food and absolute on an entry.
NUTRIENTS = ("kcal", "protein", "carbs", "sugar", "fat", "sat_fat", "fiber", "salt")


# ---------------------------------------------------------------------------
# Nutrition
# ---------------------------------------------------------------------------


class Food(Base):
    __tablename__ = "foods"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    brand: Mapped[str | None] = mapped_column(String(200))
    #: Where it is bought ("Albert Heijn", "Jumbo"); empty = generic.
    store: Mapped[str | None] = mapped_column(String(100), index=True)
    barcode: Mapped[str | None] = mapped_column(String(32), unique=True)
    #: "g" or "ml": what the per-100 values refer to.
    unit: Mapped[str] = mapped_column(String(4), default="g")
    #: One portion as printed on the pack ("1 slice" = 35 g).
    serving_name: Mapped[str | None] = mapped_column(String(100))
    serving_size: Mapped[float | None] = mapped_column(Float)

    kcal: Mapped[float] = mapped_column(Float)
    protein: Mapped[float | None] = mapped_column(Float)
    carbs: Mapped[float | None] = mapped_column(Float)
    sugar: Mapped[float | None] = mapped_column(Float)
    fat: Mapped[float | None] = mapped_column(Float)
    sat_fat: Mapped[float | None] = mapped_column(Float)
    fiber: Mapped[float | None] = mapped_column(Float)
    salt: Mapped[float | None] = mapped_column(Float)

    #: openfoodfacts | label | web | manual
    source: Mapped[str] = mapped_column(String(20), default="manual")
    source_url: Mapped[str | None] = mapped_column(Text)
    times_logged: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class FoodEntry(Base):
    __tablename__ = "food_entries"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    #: breakfast | lunch | dinner | snack
    meal: Mapped[str] = mapped_column(String(16))
    food_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("foods.id", ondelete="SET NULL"), index=True
    )
    #: Snapshot of the food's display name ("Magere kwark (Albert Heijn)").
    name: Mapped[str] = mapped_column(String(300))
    #: What the user said: 250 g, 2 servings, 330 ml.
    amount: Mapped[float] = mapped_column(Float)
    amount_unit: Mapped[str] = mapped_column(String(10))
    #: The amount in g/ml (what the nutrients below are for).
    quantity: Mapped[float] = mapped_column(Float)

    kcal: Mapped[float] = mapped_column(Float)
    protein: Mapped[float | None] = mapped_column(Float)
    carbs: Mapped[float | None] = mapped_column(Float)
    sugar: Mapped[float | None] = mapped_column(Float)
    fat: Mapped[float | None] = mapped_column(Float)
    sat_fat: Mapped[float | None] = mapped_column(Float)
    fiber: Mapped[float | None] = mapped_column(Float)
    salt: Mapped[float | None] = mapped_column(Float)

    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SavedMeal(Base):
    """A combination logged in one go ("my usual oats")."""

    __tablename__ = "saved_meals"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    #: [{"food_id": 3, "amount": 80, "unit": "g"}, ...]
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class WaterEntry(Base):
    __tablename__ = "water_entries"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    ml: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class BodyWeight(Base):
    """One weigh-in per day (a later one that day replaces it)."""

    __tablename__ = "body_weights"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    weight_kg: Mapped[float] = mapped_column(Float)
    body_fat_pct: Mapped[float | None] = mapped_column(Float)
    note: Mapped[str | None] = mapped_column(Text)
    #: manual | health_connect — a synced weigh-in never replaces a manual one.
    source: Mapped[str] = mapped_column(String(20), default="manual", server_default="manual")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class BodyDaily(Base):
    """One day of watch data (Garmin → Health Connect → the app → here)."""

    __tablename__ = "body_daily"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    steps: Mapped[int | None] = mapped_column(Integer)
    distance_m: Mapped[float | None] = mapped_column(Float)
    active_kcal: Mapped[float | None] = mapped_column(Float)
    total_kcal: Mapped[float | None] = mapped_column(Float)
    resting_hr: Mapped[int | None] = mapped_column(SmallInteger)
    avg_hr: Mapped[int | None] = mapped_column(SmallInteger)
    max_hr: Mapped[int | None] = mapped_column(SmallInteger)
    #: The night that ended on this day.
    sleep_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sleep_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sleep_minutes: Mapped[int | None] = mapped_column(Integer)
    sleep_deep: Mapped[int | None] = mapped_column(Integer)
    sleep_light: Mapped[int | None] = mapped_column(Integer)
    sleep_rem: Mapped[int | None] = mapped_column(Integer)
    sleep_awake: Mapped[int | None] = mapped_column(Integer)
    #: Workouts recorded on the watch: [{"type", "start", "minutes", "kcal"}].
    exercises: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    source: Mapped[str] = mapped_column(String(20), default="health_connect")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


# ---------------------------------------------------------------------------
# Training
# ---------------------------------------------------------------------------


class Exercise(Base):
    __tablename__ = "exercises"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    #: Short names the user may type ("rdl", "bp").
    aliases: Mapped[list[str]] = mapped_column(JSONB, default=list)
    #: main (squat/bench/deadlift) | variation | accessory
    kind: Mapped[str] = mapped_column(String(16), default="accessory")
    muscle: Mapped[str | None] = mapped_column(String(50))
    #: barbell | dumbbell | machine | cable | bodyweight | other
    equipment: Mapped[str | None] = mapped_column(String(20))
    #: Default weight jump for progression (kg).
    increment_kg: Mapped[float] = mapped_column(Float, default=2.5)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class WorkoutTemplate(Base):
    """A reusable workout ("Squat day"). Templates rotate in ``position``
    order; archived ones are out of the rotation but keep their history."""

    __tablename__ = "workout_templates"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    versions: Mapped[list[TemplateVersion]] = relationship(
        back_populates="template",
        cascade="all, delete-orphan",
        order_by="TemplateVersion.number",
        lazy="selectin",
    )


class TemplateVersion(Base):
    """A frozen exercise list of a template. A structural change (an
    exercise added, removed, swapped or moved, or other set/rep/RIR
    targets) makes a new version; old versions never change."""

    __tablename__ = "template_versions"
    __table_args__ = (UniqueConstraint("template_id", "number"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    template_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("workout_templates.id", ondelete="CASCADE"), index=True
    )
    number: Mapped[int] = mapped_column(Integer, default=1)
    #: Why this version was made ("swapped leg press for hack squat").
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    template: Mapped[WorkoutTemplate] = relationship(back_populates="versions")
    exercises: Mapped[list[TemplateExercise]] = relationship(
        back_populates="version",
        cascade="all, delete-orphan",
        order_by="TemplateExercise.position",
        lazy="selectin",
    )


class TemplateExercise(Base):
    __tablename__ = "template_exercises"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    version_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("template_versions.id", ondelete="CASCADE"), index=True
    )
    exercise_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("exercises.id", ondelete="CASCADE"), index=True
    )
    position: Mapped[int] = mapped_column(Integer, default=0)
    sets: Mapped[int] = mapped_column(SmallInteger, default=3)
    reps_min: Mapped[int] = mapped_column(SmallInteger, default=5)
    reps_max: Mapped[int] = mapped_column(SmallInteger, default=5)
    rir_min: Mapped[float] = mapped_column(Float, default=2)
    rir_max: Mapped[float] = mapped_column(Float, default=3)
    #: Overrides the exercise's increment for this slot.
    increment_kg: Mapped[float | None] = mapped_column(Float)
    #: Starting weight when there is no history yet.
    start_weight_kg: Mapped[float | None] = mapped_column(Float)
    notes: Mapped[str | None] = mapped_column(Text)

    version: Mapped[TemplateVersion] = relationship(back_populates="exercises")
    exercise: Mapped[Exercise] = relationship(lazy="joined")


class WorkoutSession(Base):
    __tablename__ = "workout_sessions"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    #: The exact template version this workout was done from.
    template_version_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("template_versions.id", ondelete="SET NULL"), index=True
    )
    #: Display name kept even if the template is renamed or deleted.
    name: Mapped[str | None] = mapped_column(String(200))
    #: How energized before the workout, 1 (drained) – 5 (great).
    energy: Mapped[int | None] = mapped_column(SmallInteger)
    notes: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    sets: Mapped[list[WorkoutSet]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        order_by="WorkoutSet.id",
        lazy="selectin",
    )


class WorkoutSet(Base):
    __tablename__ = "workout_sets"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    session_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("workout_sessions.id", ondelete="CASCADE"), index=True
    )
    exercise_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("exercises.id", ondelete="CASCADE"), index=True
    )
    weight_kg: Mapped[float] = mapped_column(Float)
    reps: Mapped[int] = mapped_column(SmallInteger)
    #: Reps in reserve; None for warmups (and until the user gives it).
    rir: Mapped[float | None] = mapped_column(Float)
    is_warmup: Mapped[bool] = mapped_column(Boolean, default=False)
    #: Estimated 1RM of a working set (Epley on reps + RIR).
    e1rm: Mapped[float | None] = mapped_column(Float)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    session: Mapped[WorkoutSession] = relationship(back_populates="sets")
    exercise: Mapped[Exercise] = relationship(lazy="joined")


__all__ = [
    "NUTRIENTS",
    "BodyDaily",
    "BodyWeight",
    "Exercise",
    "Food",
    "FoodEntry",
    "SavedMeal",
    "TemplateExercise",
    "TemplateVersion",
    "WaterEntry",
    "WorkoutSession",
    "WorkoutSet",
    "WorkoutTemplate",
]
