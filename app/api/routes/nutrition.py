"""Food log, foods, saved meals, water, weigh-ins and targets for the
app's Health → Food screen. The user's own taps: they run directly."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.services import body, nutrition

router = APIRouter(tags=["nutrition"])

MAX_LABEL_BYTES = 15 * 1024 * 1024


def _fail(exc: nutrition.NutritionError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


class FoodIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    brand: str | None = None
    store: str | None = None
    barcode: str | None = None
    unit: str = "g"
    serving_name: str | None = None
    serving_size: float | None = Field(None, gt=0)
    kcal: float = Field(ge=0)
    protein: float | None = Field(None, ge=0)
    carbs: float | None = Field(None, ge=0)
    sugar: float | None = Field(None, ge=0)
    fat: float | None = Field(None, ge=0)
    sat_fat: float | None = Field(None, ge=0)
    fiber: float | None = Field(None, ge=0)
    salt: float | None = Field(None, ge=0)
    source: str = "manual"
    source_url: str | None = None


class FoodPatch(BaseModel):
    name: str | None = None
    brand: str | None = None
    store: str | None = None
    barcode: str | None = None
    unit: str | None = None
    serving_name: str | None = None
    serving_size: float | None = None
    kcal: float | None = None
    protein: float | None = None
    carbs: float | None = None
    sugar: float | None = None
    fat: float | None = None
    sat_fat: float | None = None
    fiber: float | None = None
    salt: float | None = None


class EntryIn(BaseModel):
    food_id: int | None = None
    barcode: str | None = None
    amount: float = Field(gt=0)
    unit: str | None = None
    meal: str | None = None
    day: str | None = None
    note: str | None = None


class EntryPatch(BaseModel):
    amount: float | None = Field(None, gt=0)
    unit: str | None = None
    meal: str | None = None
    day: str | None = None
    note: str | None = None


class WaterIn(BaseModel):
    ml: int = Field(gt=0, le=5000)
    day: str | None = None


class WeightIn(BaseModel):
    weight_kg: float = Field(gt=20, lt=400)
    body_fat_pct: float | None = None
    day: str | None = None
    note: str | None = None


class TargetsIn(BaseModel):
    kcal: float | None = None
    protein: float | None = None
    carbs: float | None = None
    sugar: float | None = None
    fat: float | None = None
    sat_fat: float | None = None
    fiber: float | None = None
    salt: float | None = None
    water_ml: float | None = None


class MealItem(BaseModel):
    food_id: int
    amount: float = Field(gt=0)
    unit: str | None = None


class SavedMealIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    items: list[MealItem] = Field(min_length=1)


class LogMealIn(BaseModel):
    meal: str | None = None
    day: str | None = None
    scale: float | None = Field(None, gt=0)


@router.get("/api/nutrition/day")
async def day(
    date: str | None = None, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        return await nutrition.day_summary(session, date)
    except nutrition.NutritionError as exc:
        raise _fail(exc) from exc


@router.get("/api/nutrition/foods")
async def foods(
    q: str = "",
    store: str | None = None,
    online: bool = False,
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Own foods matching ``q`` (recently logged when empty); with
    ``online`` also Open Food Facts results (not saved yet)."""
    if q.strip():
        found = await nutrition.search_foods(session, q, store, limit=25)
    else:
        found = await nutrition.recent_foods(session)
    result: dict[str, Any] = {"saved": [nutrition.food_dict(f) for f in found]}
    if online and q.strip():
        result["openfoodfacts"] = await nutrition.off_search(q, store)
    return result


@router.post("/api/nutrition/foods", status_code=201)
async def create_food(
    body: FoodIn, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        return nutrition.food_dict(
            await nutrition.save_food(session, body.model_dump())
        )
    except nutrition.NutritionError as exc:
        raise _fail(exc) from exc


@router.get("/api/nutrition/foods/{food_id}")
async def get_food(
    food_id: int, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        return nutrition.food_dict(await nutrition.get_food(session, food_id))
    except nutrition.NutritionError as exc:
        raise _fail(exc) from exc


@router.patch("/api/nutrition/foods/{food_id}")
async def update_food(
    food_id: int, body: FoodPatch, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        food = await nutrition.update_food(
            session, food_id, body.model_dump(exclude_unset=True)
        )
        return nutrition.food_dict(food)
    except nutrition.NutritionError as exc:
        raise _fail(exc) from exc


@router.get("/api/nutrition/barcode/{code}")
async def barcode(code: str, session: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    """The food for a scanned barcode (Open Food Facts on first scan, then
    saved). 404 → take a photo of the label."""
    try:
        food = await nutrition.food_for_barcode(session, code)
    except nutrition.NutritionError as exc:
        raise _fail(exc) from exc
    if food is None:
        raise HTTPException(
            status_code=404, detail="Unknown product: take a photo of the label"
        )
    return nutrition.food_dict(food)


@router.post("/api/nutrition/label")
async def read_label(image: UploadFile = File(...)) -> dict[str, Any]:
    """Read a nutrition label photo → food values to check and save."""
    data = await image.read(MAX_LABEL_BYTES + 1)
    if len(data) > MAX_LABEL_BYTES:
        raise HTTPException(status_code=413, detail="Photo too large")
    if not data:
        raise HTTPException(status_code=422, detail="Empty photo")
    try:
        return await nutrition.read_label(data, image.content_type)
    except nutrition.NutritionError as exc:
        raise _fail(exc) from exc


@router.post("/api/nutrition/entries", status_code=201)
async def log_entry(
    body: EntryIn, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        if body.food_id is not None:
            food = await nutrition.get_food(session, body.food_id)
        elif body.barcode:
            food = await nutrition.food_for_barcode(session, body.barcode)
            if food is None:
                raise HTTPException(
                    status_code=404, detail="Unknown product: take a photo of the label"
                )
        else:
            raise HTTPException(
                status_code=422, detail="food_id or barcode is required"
            )
        entry = await nutrition.log_food(
            session, food, body.amount, body.unit, body.meal, body.day, body.note
        )
        return nutrition.entry_dict(entry)
    except nutrition.NutritionError as exc:
        raise _fail(exc) from exc


@router.patch("/api/nutrition/entries/{entry_id}")
async def update_entry(
    entry_id: int, body: EntryPatch, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        entry = await nutrition.update_entry(
            session, entry_id, body.model_dump(exclude_unset=True)
        )
        return nutrition.entry_dict(entry)
    except nutrition.NutritionError as exc:
        raise _fail(exc) from exc


@router.delete("/api/nutrition/entries/{entry_id}", status_code=204)
async def delete_entry(entry_id: int, session: AsyncSession = Depends(get_db)) -> None:
    try:
        await nutrition.delete_entry(session, entry_id)
    except nutrition.NutritionError as exc:
        raise _fail(exc) from exc


@router.post("/api/nutrition/water", status_code=201)
async def add_water(
    body: WaterIn, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        entry = await nutrition.log_water(session, body.ml, body.day)
        return {"id": entry.id, "ml": entry.ml, "day": entry.day.isoformat()}
    except nutrition.NutritionError as exc:
        raise _fail(exc) from exc


@router.delete("/api/nutrition/water/{entry_id}", status_code=204)
async def delete_water(entry_id: int, session: AsyncSession = Depends(get_db)) -> None:
    try:
        await nutrition.delete_water(session, entry_id)
    except nutrition.NutritionError as exc:
        raise _fail(exc) from exc


@router.get("/api/nutrition/targets")
async def get_targets(session: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    return await nutrition.get_targets(session)


@router.put("/api/nutrition/targets")
async def set_targets(
    body: TargetsIn, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        return await nutrition.set_targets(session, body.model_dump())
    except nutrition.NutritionError as exc:
        raise _fail(exc) from exc


@router.get("/api/nutrition/meals")
async def saved_meals(session: AsyncSession = Depends(get_db)) -> list[dict[str, Any]]:
    return await nutrition.list_meals(session)


@router.post("/api/nutrition/meals", status_code=201)
async def save_meal(
    body: SavedMealIn, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        meal = await nutrition.save_meal(
            session, body.name, [i.model_dump() for i in body.items]
        )
        return await nutrition.meal_dict(session, meal)
    except nutrition.NutritionError as exc:
        raise _fail(exc) from exc


@router.post("/api/nutrition/meals/{meal_id}/log", status_code=201)
async def log_meal(
    meal_id: int, body: LogMealIn, session: AsyncSession = Depends(get_db)
) -> list[dict[str, Any]]:
    try:
        entries = await nutrition.log_saved_meal(
            session, meal_id, body.meal, body.day, body.scale
        )
        return [nutrition.entry_dict(e) for e in entries]
    except nutrition.NutritionError as exc:
        raise _fail(exc) from exc


@router.delete("/api/nutrition/meals/{meal_id}", status_code=204)
async def delete_meal(meal_id: int, session: AsyncSession = Depends(get_db)) -> None:
    try:
        await nutrition.delete_meal(session, meal_id)
    except nutrition.NutritionError as exc:
        raise _fail(exc) from exc


@router.get("/api/body/weights")
async def weights(
    days: int = 90, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    return await nutrition.weight_history(session, max(1, min(days, 3650)))


@router.post("/api/body/weights", status_code=201)
async def add_weight(
    body: WeightIn, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        row = await nutrition.log_weight(
            session, body.weight_kg, body.body_fat_pct, body.day, body.note
        )
        return nutrition.weight_dict(row)
    except nutrition.NutritionError as exc:
        raise _fail(exc) from exc


class BodySyncIn(BaseModel):
    """What the app read from Health Connect."""

    days: list[dict[str, Any]] = []
    weights: list[dict[str, Any]] = []


@router.post("/api/body/sync")
async def body_sync(body_in: BodySyncIn, session: AsyncSession = Depends(get_db)) -> dict[str, int]:
    try:
        return {
            "days": await body.save_days(session, body_in.days),
            "weights": await body.save_weights(session, body_in.weights),
        }
    except body.BodyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/api/body/daily")
async def body_daily(days: int = 14, session: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    rows = await body.recent_days(session, max(1, min(days, 365)))
    return {"days": rows, "averages": body.averages(rows)}
