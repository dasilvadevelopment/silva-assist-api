"""Food and calories: Silva's own food database, the daily food log,
saved meals, water, weigh-ins and daily targets.

Finding a food, in order:

1. Silva's own ``foods`` (everything logged before, store specific).
2. Open Food Facts — by barcode, or a search filtered on the store.
3. The store's own website (through ``web_search`` / ``fetch_page``),
   saved with the page as source.
4. A photo of the label (``read_label``), when nothing else has it.

Every food is stored per 100 g (or 100 ml); a log entry keeps a snapshot
of what it added up to, so changing a food never changes old days.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from datetime import date, datetime, time, timedelta
from typing import Any

import httpx
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import llm
from app.core.config import get_settings
from app.models.assistant import KeyValue
from app.models.health import (
    NUTRIENTS,
    BodyWeight,
    Food,
    FoodEntry,
    SavedMeal,
    WaterEntry,
)
from app.services.planner import today, tz
from app.services.tools import Tool, ToolContext, ToolError, obj, register

logger = logging.getLogger(__name__)

MEALS = ("breakfast", "lunch", "dinner", "snack")
TARGET_KEYS = (*NUTRIENTS, "water_ml")
TARGETS_KEY = "health.targets"

OFF_URL = "https://world.openfoodfacts.org"
OFF_USER_AGENT = "Silva/1.0 (personal food log; self-hosted)"
OFF_FIELDS = (
    "code,product_name,product_name_nl,product_name_en,generic_name,brands,stores,"
    "quantity,serving_size,serving_quantity,nutriments,nutrition_data_per,url"
)

#: Store names as the user says them → how they are stored.
STORE_NAMES = {
    "ah": "Albert Heijn",
    "albert heijn": "Albert Heijn",
    "appie": "Albert Heijn",
    "jumbo": "Jumbo",
    "lidl": "Lidl",
    "aldi": "Aldi",
    "plus": "Plus",
    "dirk": "Dirk",
    "dirk van den broek": "Dirk",
    "coop": "Coop",
    "spar": "Spar",
    "vomar": "Vomar",
    "hoogvliet": "Hoogvliet",
    "ekoplaza": "Ekoplaza",
    "picnic": "Picnic",
    "kruidvat": "Kruidvat",
    "etos": "Etos",
}


class NutritionError(Exception):
    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def _err(message: str, status: int = 422) -> NutritionError:
    return NutritionError(message, status)


# --- small helpers ------------------------------------------------------------


def store_name(value: Any) -> str | None:
    text = " ".join(str(value or "").split())
    if not text:
        return None
    return STORE_NAMES.get(text.lower(), text)


def parse_day(value: Any) -> date:
    """``None``/today/yesterday/``YYYY-MM-DD`` → date (in the user's timezone)."""
    if value in (None, ""):
        return today()
    if isinstance(value, date):
        return value
    text = str(value).strip().lower()
    if text in ("today", "vandaag"):
        return today()
    if text in ("yesterday", "gisteren"):
        return today() - timedelta(days=1)
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise _err(f"day must look like 2026-12-12, got {value!r}") from exc


def meal_for(moment: datetime | None = None) -> str:
    """The meal slot for a time of day (when the user didn't say)."""
    now = (moment or datetime.now(tz())).astimezone(tz()).time()
    if now < time(10, 30):
        return "breakfast"
    if now < time(14, 30):
        return "lunch"
    if time(17, 0) <= now < time(21, 30):
        return "dinner"
    return "snack"


def parse_meal(value: Any) -> str:
    if value in (None, ""):
        return meal_for()
    text = str(value).strip().lower()
    aliases = {
        "ontbijt": "breakfast",
        "lunch": "lunch",
        "middageten": "lunch",
        "avondeten": "dinner",
        "diner": "dinner",
        "avond": "dinner",
        "tussendoor": "snack",
        "snacks": "snack",
    }
    text = aliases.get(text, text)
    if text not in MEALS:
        raise _err(f"meal must be one of {', '.join(MEALS)}")
    return text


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


def _round(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


def display_name(food: Food) -> str:
    extra = ", ".join(part for part in (food.brand, food.store) if part)
    return f"{food.name} ({extra})" if extra else food.name


def food_dict(food: Food) -> dict[str, Any]:
    return {
        "id": food.id,
        "name": food.name,
        "brand": food.brand,
        "store": food.store,
        "barcode": food.barcode,
        "unit": food.unit,
        "serving_name": food.serving_name,
        "serving_size": food.serving_size,
        "per_100": {key: getattr(food, key) for key in NUTRIENTS},
        "source": food.source,
        "source_url": food.source_url,
        "display_name": display_name(food),
    }


def entry_dict(entry: FoodEntry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "day": entry.day.isoformat(),
        "meal": entry.meal,
        "food_id": entry.food_id,
        "name": entry.name,
        "amount": entry.amount,
        "amount_unit": entry.amount_unit,
        "quantity": entry.quantity,
        "note": entry.note,
        **{key: _round(getattr(entry, key)) for key in NUTRIENTS},
    }


# --- foods --------------------------------------------------------------------


def food_fields(args: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
    """Validate food values from the model, the app or a label."""
    fields: dict[str, Any] = {}
    if not partial or "name" in args:
        name = " ".join(str(args.get("name") or "").split())
        if not name:
            raise _err("name is required")
        fields["name"] = name[:200]
    for key in ("brand", "serving_name"):
        if key in args:
            fields[key] = " ".join(str(args.get(key) or "").split())[:200] or None
    if "store" in args:
        fields["store"] = store_name(args.get("store"))
    if "barcode" in args:
        code = re.sub(r"\D", "", str(args.get("barcode") or ""))
        fields["barcode"] = code or None
    if not partial or "unit" in args:
        unit = str(args.get("unit") or "g").lower()
        if unit not in ("g", "ml"):
            raise _err("unit must be g or ml")
        fields["unit"] = unit
    if "serving_size" in args:
        fields["serving_size"] = _num(args.get("serving_size"), "serving_size")
    if not partial or "kcal" in args:
        fields["kcal"] = _num(args.get("kcal"), "kcal", required=True)
    for key in NUTRIENTS[1:]:
        if key in args:
            fields[key] = _num(args.get(key), key)
    if "source" in args:
        source = str(args.get("source") or "manual")
        if source not in ("openfoodfacts", "label", "web", "manual"):
            source = "manual"
        fields["source"] = source
    if "source_url" in args:
        fields["source_url"] = str(args.get("source_url") or "").strip() or None
    return fields


async def get_food(session: AsyncSession, food_id: Any) -> Food:
    try:
        food = await session.get(Food, int(food_id))
    except (TypeError, ValueError):
        food = None
    if food is None:
        raise _err(f"No food with id {food_id}", 404)
    return food


async def food_by_barcode(session: AsyncSession, barcode: str) -> Food | None:
    code = re.sub(r"\D", "", barcode or "")
    if not code:
        return None
    return (
        await session.execute(select(Food).where(Food.barcode == code))
    ).scalar_one_or_none()


async def save_food(session: AsyncSession, args: dict[str, Any]) -> Food:
    """Create a food (or update the one with the same barcode)."""
    fields = food_fields(args)
    existing = await food_by_barcode(session, fields.get("barcode") or "")
    if existing is None and not fields.get("barcode"):
        # Same name + brand + store = the same product: update it.
        existing = (
            await session.execute(
                select(Food).where(
                    func.lower(Food.name) == fields["name"].lower(),
                    func.coalesce(func.lower(Food.brand), "")
                    == (fields.get("brand") or "").lower(),
                    func.coalesce(Food.store, "") == (fields.get("store") or ""),
                )
            )
        ).scalar_one_or_none()
    if existing is not None:
        for key, value in fields.items():
            setattr(existing, key, value)
        food = existing
    else:
        food = Food(**fields)
        session.add(food)
    await session.commit()
    await session.refresh(food)
    return food


async def update_food(
    session: AsyncSession, food_id: Any, args: dict[str, Any]
) -> Food:
    food = await get_food(session, food_id)
    for key, value in food_fields(args, partial=True).items():
        setattr(food, key, value)
    await session.commit()
    await session.refresh(food)
    return food


async def search_foods(
    session: AsyncSession, query: str, store: Any = None, limit: int = 10
) -> list[Food]:
    """Silva's own foods matching every word of ``query`` (name/brand/store)."""
    words = [w for w in re.split(r"\s+", query.strip().lower()) if w]
    stmt = select(Food)
    haystack = func.lower(
        func.concat_ws(" ", Food.name, Food.brand, Food.store, Food.serving_name)
    )
    for word in words:
        stmt = stmt.where(haystack.contains(word))
    wanted_store = store_name(store)
    if wanted_store:
        stmt = stmt.where(or_(Food.store == wanted_store, Food.store.is_(None)))
    stmt = stmt.order_by(
        (Food.store == wanted_store).desc() if wanted_store else Food.id.is_(None),
        Food.times_logged.desc(),
        Food.name,
    ).limit(limit)
    return list((await session.execute(stmt)).scalars())


async def recent_foods(session: AsyncSession, limit: int = 20) -> list[Food]:
    stmt = (
        select(Food)
        .where(Food.times_logged > 0)
        .order_by(Food.updated_at.desc())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars())


# --- Open Food Facts ----------------------------------------------------------


def _first(*values: Any) -> str | None:
    for value in values:
        text = " ".join(str(value or "").split())
        if text:
            return text
    return None


def _nutriment(nutriments: dict[str, Any], key: str) -> float | None:
    value = nutriments.get(f"{key}_100g")
    try:
        return None if value in (None, "") else round(float(value), 2)
    except (TypeError, ValueError):
        return None


def off_draft(
    product: dict[str, Any], store: str | None = None
) -> dict[str, Any] | None:
    """An Open Food Facts product as Silva food fields (None without kcal)."""
    nutr = product.get("nutriments") or {}
    kcal = _nutriment(nutr, "energy-kcal")
    if kcal is None:
        kj = _nutriment(nutr, "energy")
        kcal = round(kj / 4.184, 1) if kj is not None else None
    name = _first(
        product.get("product_name_nl"),
        product.get("product_name"),
        product.get("product_name_en"),
        product.get("generic_name"),
    )
    if kcal is None or not name:
        return None
    quantity = str(product.get("quantity") or "").lower()
    per = str(product.get("nutrition_data_per") or "").lower()
    unit = "ml" if "ml" in per or re.search(r"\d\s*(ml|cl|l)\b", quantity) else "g"
    stores = [
        s.strip() for s in str(product.get("stores") or "").split(",") if s.strip()
    ]
    wanted = store_name(store)
    if wanted and any(wanted.lower() in s.lower() for s in stores):
        chosen_store = wanted
    else:
        chosen_store = store_name(stores[0]) if len(stores) == 1 else None
    serving_size = product.get("serving_quantity")
    try:
        serving_size = float(serving_size) if serving_size not in (None, "") else None
    except (TypeError, ValueError):
        serving_size = None
    code = re.sub(r"\D", "", str(product.get("code") or ""))
    return {
        "name": name[:200],
        "brand": _first(str(product.get("brands") or "").split(",")[0]),
        "store": chosen_store,
        "stores": stores,
        "barcode": code or None,
        "unit": unit,
        "serving_name": _first(product.get("serving_size")),
        "serving_size": serving_size,
        "kcal": kcal,
        "protein": _nutriment(nutr, "proteins"),
        "carbs": _nutriment(nutr, "carbohydrates"),
        "sugar": _nutriment(nutr, "sugars"),
        "fat": _nutriment(nutr, "fat"),
        "sat_fat": _nutriment(nutr, "saturated-fat"),
        "fiber": _nutriment(nutr, "fiber"),
        "salt": _nutriment(nutr, "salt"),
        "source": "openfoodfacts",
        "source_url": f"{OFF_URL}/product/{code}" if code else None,
    }


def _off_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=get_settings().web_timeout,
        headers={"User-Agent": OFF_USER_AGENT},
        follow_redirects=True,
    )


async def off_product(barcode: str) -> dict[str, Any] | None:
    code = re.sub(r"\D", "", barcode or "")
    if not code:
        return None
    try:
        async with _off_client() as client:
            response = await client.get(
                f"{OFF_URL}/api/v2/product/{code}.json", params={"fields": OFF_FIELDS}
            )
    except httpx.HTTPError as exc:
        logger.warning("Open Food Facts unreachable: %s", exc)
        raise _err("Open Food Facts is not reachable right now", 503) from exc
    if response.status_code == 404:
        return None
    if response.status_code >= 400:
        raise _err(f"Open Food Facts answered {response.status_code}", 502)
    data = response.json()
    if data.get("status") != 1 or not data.get("product"):
        return None
    return off_draft(data["product"])


async def off_search(
    query: str, store: Any = None, limit: int = 8
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "search_terms": query,
        "search_simple": 1,
        "action": "process",
        "json": 1,
        "page_size": limit * 2,
        "fields": OFF_FIELDS,
        "tagtype_0": "countries",
        "tag_contains_0": "contains",
        "tag_0": "netherlands",
    }
    wanted = store_name(store)
    if wanted:
        params.update(
            {"tagtype_1": "stores", "tag_contains_1": "contains", "tag_1": wanted}
        )
    try:
        async with _off_client() as client:
            response = await client.get(f"{OFF_URL}/cgi/search.pl", params=params)
    except httpx.HTTPError as exc:
        logger.warning("Open Food Facts search failed: %s", exc)
        return []
    if response.status_code >= 400:
        return []
    drafts = []
    for product in response.json().get("products") or []:
        draft = off_draft(product, wanted)
        if draft is not None:
            drafts.append(draft)
        if len(drafts) >= limit:
            break
    return drafts


async def food_for_barcode(session: AsyncSession, barcode: str) -> Food | None:
    """Silva's food for a barcode; looked up in Open Food Facts and saved
    on first use. None when nobody knows the product (→ label photo)."""
    food = await food_by_barcode(session, barcode)
    if food is not None:
        return food
    draft = await off_product(barcode)
    if draft is None:
        return None
    return await save_food(session, draft)


# --- label photo ----------------------------------------------------------------

LABEL_PROMPT = """You read Dutch/English food packaging. From the photo, return JSON:
{"name": str|null, "brand": str|null, "unit": "g"|"ml",
 "serving_name": str|null, "serving_size": number|null,
 "per_100": {"kcal": number|null, "protein": number|null, "carbs": number|null,
             "sugar": number|null, "fat": number|null, "sat_fat": number|null,
             "fiber": number|null, "salt": number|null},
 "per_serving": {same keys} | null}
Rules: values per 100 g (or 100 ml for drinks) go in per_100. "energie" in kJ
and kcal: use kcal. "waarvan suikers" = sugar, "waarvan verzadigd" = sat_fat,
"koolhydraten" = carbs, "eiwitten" = protein, "vezels" = fiber, "zout" = salt.
If only per-portion values are printed, fill per_serving and serving_size
(grams) and leave per_100 null. Use null for anything not visible. JSON only."""


def _json_from(text: str) -> dict[str, Any]:
    text = text.strip()
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise _err("Could not read the label (no values found)")
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        raise _err("Could not read the label") from exc


def label_draft(data: dict[str, Any]) -> dict[str, Any]:
    per_100 = data.get("per_100") or {}
    per_serving = data.get("per_serving") or {}
    serving = _num(data.get("serving_size"), "serving_size")
    values: dict[str, float | None] = {}
    for key in NUTRIENTS:
        value = per_100.get(key)
        if value in (None, "") and serving and per_serving.get(key) not in (None, ""):
            value = float(per_serving[key]) * 100 / serving
        try:
            values[key] = None if value in (None, "") else round(float(value), 2)
        except (TypeError, ValueError):
            values[key] = None
    if values["kcal"] is None:
        raise _err("Could not find the calories on the label; try a sharper photo")
    return {
        "name": _first(data.get("name")),
        "brand": _first(data.get("brand")),
        "unit": "ml" if str(data.get("unit")).lower() == "ml" else "g",
        "serving_name": _first(data.get("serving_name")),
        "serving_size": serving,
        **values,
        "source": "label",
    }


async def read_label(image: bytes, mime: str | None = None) -> dict[str, Any]:
    """Read a nutrition label photo with the vision model → food fields."""
    from app.services import images

    settings = get_settings()
    if not settings.llm_vision_enabled:
        raise _err("Reading labels needs the vision model (LLM_VISION_ENABLED)", 503)
    data = await asyncio.to_thread(images.resize_for_vision, image)
    b64 = base64.b64encode(data).decode("ascii")
    messages = [
        {"role": "system", "content": LABEL_PROMPT},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Read the nutrition values from this label."},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime or 'image/jpeg'};base64,{b64}"},
                },
            ],
        },
    ]
    try:
        content = await llm.chat_completion(
            messages,
            model=settings.extraction_model,
            response_format={"type": "json_object"},
        )
    except llm.LLMUpstreamError as exc:
        raise _err(str(exc), 502) from exc
    return label_draft(_json_from(content))


# --- logging ------------------------------------------------------------------


def to_quantity(food: Food, amount: float, unit: str) -> float:
    """``amount`` in ``unit`` → grams/ml of ``food``."""
    unit = (unit or food.unit).lower().strip()
    if unit in ("g", "gram", "grams", "ml"):
        return amount
    if unit in ("kg", "l", "liter", "litre"):
        return amount * 1000
    if unit in ("cl",):
        return amount * 10
    if unit in (
        "serving",
        "servings",
        "portion",
        "portie",
        "piece",
        "pieces",
        "stuk",
        "stuks",
    ):
        if not food.serving_size:
            raise _err(
                f"{display_name(food)} has no serving size; give the amount in "
                f"{food.unit} or set its serving size"
            )
        return amount * food.serving_size
    raise _err("unit must be g, ml, kg, l or serving")


def _unit_label(unit: str) -> str:
    unit = (unit or "g").lower()
    if unit in ("servings", "portion", "portie", "piece", "pieces", "stuk", "stuks"):
        return "serving"
    return unit


async def log_food(
    session: AsyncSession,
    food: Food,
    amount: float,
    unit: str | None = None,
    meal: Any = None,
    day: Any = None,
    note: str | None = None,
) -> FoodEntry:
    if amount <= 0:
        raise _err("amount must be more than 0")
    unit = _unit_label(unit or food.unit)
    quantity = to_quantity(food, amount, unit)
    factor = quantity / 100
    entry = FoodEntry(
        day=parse_day(day),
        meal=parse_meal(meal),
        food_id=food.id,
        name=display_name(food),
        amount=amount,
        amount_unit=unit,
        quantity=quantity,
        note=(note or "").strip() or None,
        **{
            key: (None if getattr(food, key) is None else getattr(food, key) * factor)
            for key in NUTRIENTS
        },
    )
    session.add(entry)
    food.times_logged = (food.times_logged or 0) + 1
    await session.commit()
    await session.refresh(entry)
    return entry


async def get_entry(session: AsyncSession, entry_id: Any) -> FoodEntry:
    try:
        entry = await session.get(FoodEntry, int(entry_id))
    except (TypeError, ValueError):
        entry = None
    if entry is None:
        raise _err(f"No food log entry with id {entry_id}", 404)
    return entry


async def update_entry(
    session: AsyncSession, entry_id: Any, args: dict[str, Any]
) -> FoodEntry:
    entry = await get_entry(session, entry_id)
    if "meal" in args and args["meal"] not in (None, ""):
        entry.meal = parse_meal(args["meal"])
    if "day" in args and args["day"] not in (None, ""):
        entry.day = parse_day(args["day"])
    if "note" in args:
        entry.note = (args.get("note") or "").strip() or None
    if args.get("amount") not in (None, "") or args.get("unit"):
        amount = _num(args.get("amount"), "amount") or entry.amount
        unit = _unit_label(args.get("unit") or entry.amount_unit)
        food = await session.get(Food, entry.food_id) if entry.food_id else None
        if food is not None:
            quantity = to_quantity(food, amount, unit)
            per_100 = {key: getattr(food, key) for key in NUTRIENTS}
        else:
            # The food was deleted: scale the snapshot.
            if unit == "serving" and entry.amount_unit != "serving":
                raise _err("This food no longer exists; give the amount in g/ml")
            quantity = entry.quantity * amount / entry.amount
            per_100 = {
                key: None
                if getattr(entry, key) is None
                else getattr(entry, key) * 100 / entry.quantity
                for key in NUTRIENTS
            }
        factor = quantity / 100
        for key, value in per_100.items():
            setattr(entry, key, None if value is None else value * factor)
        entry.amount, entry.amount_unit, entry.quantity = amount, unit, quantity
    await session.commit()
    await session.refresh(entry)
    return entry


async def delete_entry(session: AsyncSession, entry_id: Any) -> dict[str, Any]:
    entry = await get_entry(session, entry_id)
    data = entry_dict(entry)
    await session.delete(entry)
    await session.commit()
    return data


# --- water, weight, targets -----------------------------------------------------


async def log_water(session: AsyncSession, ml: Any, day: Any = None) -> WaterEntry:
    amount = int(_num(ml, "ml", required=True, minimum=1) or 0)
    entry = WaterEntry(day=parse_day(day), ml=amount)
    session.add(entry)
    await session.commit()
    await session.refresh(entry)
    return entry


async def delete_water(session: AsyncSession, entry_id: Any) -> None:
    entry = await session.get(WaterEntry, int(entry_id))
    if entry is None:
        raise _err(f"No water entry with id {entry_id}", 404)
    await session.delete(entry)
    await session.commit()


async def log_weight(
    session: AsyncSession,
    weight_kg: Any,
    body_fat_pct: Any = None,
    day: Any = None,
    note: str | None = None,
) -> BodyWeight:
    weight = _num(weight_kg, "weight_kg", required=True, minimum=20)
    fat = _num(body_fat_pct, "body_fat_pct")
    if fat is not None and not 2 <= fat <= 70:
        raise _err("body_fat_pct must be between 2 and 70")
    when = parse_day(day)
    row = await session.get(BodyWeight, when)
    if row is None:
        row = BodyWeight(day=when, weight_kg=weight)
        session.add(row)
    row.weight_kg = weight
    row.source = "manual"
    if fat is not None:
        row.body_fat_pct = fat
    if note is not None:
        row.note = note.strip() or None
    await session.commit()
    await session.refresh(row)
    return row


def weight_dict(row: BodyWeight) -> dict[str, Any]:
    return {
        "day": row.day.isoformat(),
        "weight_kg": row.weight_kg,
        "body_fat_pct": row.body_fat_pct,
        "note": row.note,
    }


async def weight_history(session: AsyncSession, days: int = 90) -> dict[str, Any]:
    since = today() - timedelta(days=days)
    rows = list(
        (
            await session.execute(
                select(BodyWeight)
                .where(BodyWeight.day >= since)
                .order_by(BodyWeight.day)
            )
        ).scalars()
    )
    points = [weight_dict(r) for r in rows]
    # 7-day moving average, a steadier trend than single weigh-ins.
    for index, row in enumerate(rows):
        window = [r.weight_kg for r in rows if 0 <= (row.day - r.day).days < 7]
        points[index]["trend_kg"] = round(sum(window) / len(window), 2)
    latest = rows[-1] if rows else None
    change = None
    if latest is not None:
        week_ago = [r for r in rows if (latest.day - r.day).days >= 7]
        if week_ago:
            change = round(
                points[-1]["trend_kg"] - points[rows.index(week_ago[-1])]["trend_kg"], 2
            )
    return {
        "weights": points,
        "latest": points[-1] if points else None,
        "weekly_change_kg": change,
    }


async def get_targets(session: AsyncSession) -> dict[str, Any]:
    row = await session.get(KeyValue, TARGETS_KEY)
    values = dict(row.value) if row is not None else {}
    return {key: values.get(key) for key in TARGET_KEYS}


async def set_targets(session: AsyncSession, args: dict[str, Any]) -> dict[str, Any]:
    current = await get_targets(session)
    for key in TARGET_KEYS:
        if key in args:
            current[key] = _num(args.get(key), key)
    row = await session.get(KeyValue, TARGETS_KEY)
    if row is None:
        session.add(KeyValue(key=TARGETS_KEY, value=current))
    else:
        row.value = current
    await session.commit()
    return current


# --- saved meals ------------------------------------------------------------------


async def _meal_items(session: AsyncSession, items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list) or not items:
        raise _err("items must be a list of {food_id, amount, unit}")
    cleaned = []
    for item in items:
        if not isinstance(item, dict):
            raise _err("items must be a list of {food_id, amount, unit}")
        food = await get_food(session, item.get("food_id"))
        amount = _num(item.get("amount"), "amount", required=True)
        unit = _unit_label(item.get("unit") or food.unit)
        to_quantity(food, amount, unit)  # validates the unit
        cleaned.append({"food_id": food.id, "amount": amount, "unit": unit})
    return cleaned


async def save_meal(session: AsyncSession, name: Any, items: Any) -> SavedMeal:
    title = " ".join(str(name or "").split())[:200]
    if not title:
        raise _err("name is required")
    cleaned = await _meal_items(session, items)
    meal = (
        await session.execute(
            select(SavedMeal).where(func.lower(SavedMeal.name) == title.lower())
        )
    ).scalar_one_or_none()
    if meal is None:
        meal = SavedMeal(name=title, items=cleaned)
        session.add(meal)
    else:
        meal.items = cleaned
    await session.commit()
    await session.refresh(meal)
    return meal


async def find_meal(session: AsyncSession, name_or_id: Any) -> SavedMeal:
    meal = None
    if str(name_or_id).isdigit():
        meal = await session.get(SavedMeal, int(name_or_id))
    if meal is None:
        meal = (
            await session.execute(
                select(SavedMeal).where(
                    func.lower(SavedMeal.name) == str(name_or_id or "").strip().lower()
                )
            )
        ).scalar_one_or_none()
    if meal is None:
        names = (
            await session.execute(select(SavedMeal.name).order_by(SavedMeal.name))
        ).scalars()
        known = ", ".join(names) or "none yet"
        raise _err(f"No saved meal {name_or_id!r} (saved meals: {known})", 404)
    return meal


async def meal_dict(session: AsyncSession, meal: SavedMeal) -> dict[str, Any]:
    items, kcal = [], 0.0
    for item in meal.items:
        food = await session.get(Food, item["food_id"])
        if food is None:
            continue
        quantity = to_quantity(food, item["amount"], item["unit"])
        item_kcal = food.kcal * quantity / 100
        kcal += item_kcal
        items.append({**item, "name": display_name(food), "kcal": round(item_kcal)})
    return {"id": meal.id, "name": meal.name, "items": items, "kcal": round(kcal)}


async def list_meals(session: AsyncSession) -> list[dict[str, Any]]:
    meals = (
        await session.execute(select(SavedMeal).order_by(SavedMeal.name))
    ).scalars()
    return [await meal_dict(session, meal) for meal in meals]


async def log_saved_meal(
    session: AsyncSession,
    name_or_id: Any,
    meal: Any = None,
    day: Any = None,
    scale: Any = None,
) -> list[FoodEntry]:
    saved = await find_meal(session, name_or_id)
    factor = _num(scale, "scale") or 1.0
    entries = []
    for item in saved.items:
        food = await session.get(Food, item["food_id"])
        if food is None:
            continue
        entries.append(
            await log_food(
                session,
                food,
                item["amount"] * factor,
                item["unit"],
                meal,
                day,
                note=f"from {saved.name}",
            )
        )
    return entries


async def delete_meal(session: AsyncSession, name_or_id: Any) -> str:
    meal = await find_meal(session, name_or_id)
    name = meal.name
    await session.delete(meal)
    await session.commit()
    return name


# --- the day ------------------------------------------------------------------------


def _totals(entries: list[FoodEntry]) -> dict[str, float | None]:
    totals: dict[str, float | None] = {}
    for key in NUTRIENTS:
        values = [getattr(e, key) for e in entries if getattr(e, key) is not None]
        totals[key] = (
            round(sum(values), 1) if values else (0.0 if key == "kcal" else None)
        )
    return totals


async def day_summary(session: AsyncSession, day: Any = None) -> dict[str, Any]:
    when = parse_day(day)
    entries = list(
        (
            await session.execute(
                select(FoodEntry)
                .where(FoodEntry.day == when)
                .order_by(FoodEntry.created_at, FoodEntry.id)
            )
        ).scalars()
    )
    water = list(
        (
            await session.execute(
                select(WaterEntry).where(WaterEntry.day == when).order_by(WaterEntry.id)
            )
        ).scalars()
    )
    targets = await get_targets(session)
    totals = _totals(entries)
    water_ml = sum(w.ml for w in water)
    remaining = {
        key: (
            round(targets[key] - (totals.get(key) or 0), 1)
            if targets.get(key) is not None
            else None
        )
        for key in NUTRIENTS
    }
    weight = await session.get(BodyWeight, when)
    return {
        "day": when.isoformat(),
        "targets": targets,
        "totals": totals,
        "remaining": remaining,
        "meals": {
            meal: [entry_dict(e) for e in entries if e.meal == meal] for meal in MEALS
        },
        "meal_kcal": {
            meal: round(sum(e.kcal for e in entries if e.meal == meal))
            for meal in MEALS
        },
        "water_ml": water_ml,
        "water": [{"id": w.id, "ml": w.ml} for w in water],
        "weight": weight_dict(weight) if weight else None,
    }


# --- tools ------------------------------------------------------------------------


def _wrap(exc: NutritionError) -> ToolError:
    return ToolError(str(exc))


NUTRIENT_PROPS = {
    "kcal": {"type": "number", "description": "kcal per 100 g/ml"},
    "protein": {"type": "number", "description": "g per 100"},
    "carbs": {"type": "number", "description": "g per 100"},
    "sugar": {"type": "number", "description": "g per 100 (waarvan suikers)"},
    "fat": {"type": "number", "description": "g per 100"},
    "sat_fat": {"type": "number", "description": "g per 100 (waarvan verzadigd)"},
    "fiber": {"type": "number", "description": "g per 100"},
    "salt": {"type": "number", "description": "g per 100"},
}

DAY_PROP = {
    "type": "string",
    "description": "YYYY-MM-DD, 'today' or 'yesterday'; default today",
}
MEAL_PROP = {
    "type": "string",
    "enum": list(MEALS),
    "description": "Default: by time of day",
}


async def _find_food(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    barcode = str(args.get("barcode") or "").strip()
    store = store_name(args.get("store"))
    async with ctx.session_factory() as session:
        if barcode:
            try:
                food = await food_for_barcode(session, barcode)
            except NutritionError as exc:
                raise _wrap(exc) from exc
            if food is None:
                return {
                    "found": False,
                    "note": "Unknown barcode: ask the user for a photo of the label.",
                }
            return {"saved": [food_dict(food)]}
        if not query:
            raise ToolError("query or barcode is required")
        saved = await search_foods(session, query, store)
    result: dict[str, Any] = {"saved": [food_dict(f) for f in saved]}
    exact_store = [f for f in saved if store and f.store == store]
    if not exact_store and args.get("online", True):
        online = await off_search(query, store)
        result["openfoodfacts"] = online
        if online:
            for draft in online:
                if draft.get("source_url"):
                    ctx.state.add_source(
                        {
                            "type": "web",
                            "title": f"Open Food Facts: {draft['name']}",
                            "url": draft["source_url"],
                        }
                    )
    if (
        store
        and not exact_store
        and not any(d.get("store") == store for d in result.get("openfoodfacts", []))
    ):
        result["note"] = (
            f"Nothing from {store} yet. Search the store's website (web_search, then "
            f"fetch_page on the product page) and save_food with source 'web' and the "
            "page URL. If the site has no values, ask the user for a photo of the label."
        )
    return result


async def _save_food(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            food = await save_food(session, args)
        except NutritionError as exc:
            raise _wrap(exc) from exc
        if food.source_url:
            ctx.state.add_source(
                {"type": "web", "title": display_name(food), "url": food.source_url}
            )
        return {"saved": food_dict(food)}


async def _log_food(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            if args.get("food_id") not in (None, ""):
                food = await get_food(session, args["food_id"])
            elif args.get("barcode"):
                food = await food_for_barcode(session, str(args["barcode"]))
                if food is None:
                    raise ToolError(
                        "Unknown barcode: ask the user for a photo of the label"
                    )
            else:
                raise ToolError(
                    "food_id (from find_food/save_food) or barcode is required"
                )
            amount = _num(args.get("amount"), "amount", required=True)
            entry = await log_food(
                session,
                food,
                amount or 0,
                args.get("unit"),
                args.get("meal"),
                args.get("day"),
                args.get("note"),
            )
            summary = await day_summary(session, entry.day)
        except NutritionError as exc:
            raise _wrap(exc) from exc
    return {
        "logged": entry_dict(entry),
        "day_totals": summary["totals"],
        "remaining": summary["remaining"],
    }


async def _update_food_entry(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            entry = await update_entry(session, args.get("entry_id"), args)
        except NutritionError as exc:
            raise _wrap(exc) from exc
        return {"updated": entry_dict(entry)}


async def _prepare_delete_entry(
    ctx: ToolContext, args: dict[str, Any]
) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            entry = await get_entry(session, args.get("entry_id"))
        except NutritionError as exc:
            raise _wrap(exc) from exc
        return {
            **args,
            "_name": f"{entry.name}, {entry.amount:g} {entry.amount_unit} ({entry.meal} {entry.day:%a %d %b})",
        }


async def _delete_food_entry(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            return {"deleted": await delete_entry(session, args.get("entry_id"))}
        except NutritionError as exc:
            raise _wrap(exc) from exc


async def _food_day(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            return await day_summary(session, args.get("day"))
        except NutritionError as exc:
            raise _wrap(exc) from exc


async def _log_water(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            entry = await log_water(session, args.get("ml"), args.get("day"))
            summary = await day_summary(session, entry.day)
        except NutritionError as exc:
            raise _wrap(exc) from exc
    return {
        "logged_ml": entry.ml,
        "water_today_ml": summary["water_ml"],
        "target_ml": summary["targets"]["water_ml"],
    }


async def _log_weight(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            row = await log_weight(
                session,
                args.get("weight_kg"),
                args.get("body_fat_pct"),
                args.get("day"),
            )
            history = await weight_history(session, 30)
        except NutritionError as exc:
            raise _wrap(exc) from exc
    return {
        "logged": weight_dict(row),
        "trend_kg": history["latest"]["trend_kg"] if history["latest"] else None,
        "weekly_change_kg": history["weekly_change_kg"],
    }


async def _weight_history(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        return await weight_history(session, int(args.get("days") or 90))


async def _set_targets(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            return {"targets": await set_targets(session, args)}
        except NutritionError as exc:
            raise _wrap(exc) from exc


async def _save_meal(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            meal = await save_meal(session, args.get("name"), args.get("items"))
            return {"saved": await meal_dict(session, meal)}
        except NutritionError as exc:
            raise _wrap(exc) from exc


async def _list_meals(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        return {"saved_meals": await list_meals(session)}


async def _log_saved_meal(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            entries = await log_saved_meal(
                session,
                args.get("name"),
                args.get("meal"),
                args.get("day"),
                args.get("scale"),
            )
            summary = await day_summary(session, entries[0].day if entries else None)
        except NutritionError as exc:
            raise _wrap(exc) from exc
    return {
        "logged": [entry_dict(e) for e in entries],
        "day_totals": summary["totals"],
        "remaining": summary["remaining"],
    }


async def _delete_meal(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            return {"deleted": await delete_meal(session, args.get("name"))}
        except NutritionError as exc:
            raise _wrap(exc) from exc


def _food_line(args: dict[str, Any]) -> str:
    store = f" ({args['store']})" if args.get("store") else ""
    return f"Save food: {args.get('name')}{store}, {args.get('kcal')} kcal/100{args.get('unit') or 'g'}"


register(
    Tool(
        name="find_food",
        description=(
            "Find a food's nutrition values. Looks in the user's own foods first, "
            "then Open Food Facts (Dutch products, filtered on the store). Always "
            "pass the store when the user says where it's from (AH, Jumbo, Lidl…): "
            "store-specific products differ. Results under 'openfoodfacts' are not "
            "saved yet: pass their barcode to log_food, or save_food them."
        ),
        parameters=obj(
            {
                "query": {
                    "type": "string",
                    "description": "Product name, e.g. 'magere kwark'",
                },
                "store": {"type": "string", "description": "Where it was bought"},
                "barcode": {"type": "string"},
                "online": {
                    "type": "boolean",
                    "description": "Also search Open Food Facts (default true)",
                },
            }
        ),
        run=_find_food,
        label="Looking up the food…",
    )
)

register(
    Tool(
        name="save_food",
        description=(
            "Save a food to the user's food list, values per 100 g (or 100 ml). Use "
            "for values found on a store website (source 'web' + source_url), a "
            "restaurant/takeaway item, or values the user gives. Saving the same "
            "barcode, or the same name+brand+store, updates it."
        ),
        parameters=obj(
            {
                "name": {"type": "string"},
                "brand": {"type": "string"},
                "store": {"type": "string"},
                "barcode": {"type": "string"},
                "unit": {"type": "string", "enum": ["g", "ml"]},
                "serving_name": {
                    "type": "string",
                    "description": "e.g. '1 slice', '1 bar'",
                },
                "serving_size": {
                    "type": "number",
                    "description": "g/ml in one serving",
                },
                **NUTRIENT_PROPS,
                "source": {
                    "type": "string",
                    "enum": ["web", "manual", "openfoodfacts", "label"],
                },
                "source_url": {"type": "string"},
            },
            ["name", "kcal"],
        ),
        run=_save_food,
        confirm=True,
        summarize=_food_line,
        label="Saving the food…",
    )
)

register(
    Tool(
        name="log_food",
        description=(
            "Log what the user ate. Needs food_id (from find_food/save_food) or a "
            "barcode. amount + unit: g, ml, kg, l or 'serving' (uses the food's "
            "serving size). Returns the day's totals and what's left of the targets."
        ),
        parameters=obj(
            {
                "food_id": {"type": "integer"},
                "barcode": {"type": "string"},
                "amount": {"type": "number"},
                "unit": {"type": "string", "description": "g, ml, kg, l or serving"},
                "meal": MEAL_PROP,
                "day": DAY_PROP,
                "note": {"type": "string"},
            },
            ["amount"],
        ),
        run=_log_food,
        confirm=True,
        summarize=lambda a: (
            f"Log food: {a.get('amount')} {a.get('unit') or 'g'} (food {a.get('food_id') or a.get('barcode')})"
        ),
        label="Logging food…",
    )
)

register(
    Tool(
        name="update_food_entry",
        description="Change a logged food: amount/unit, meal, day or note (entry_id from food_day).",
        parameters=obj(
            {
                "entry_id": {"type": "integer"},
                "amount": {"type": "number"},
                "unit": {"type": "string"},
                "meal": MEAL_PROP,
                "day": DAY_PROP,
                "note": {"type": "string"},
            },
            ["entry_id"],
        ),
        run=_update_food_entry,
        confirm=True,
        summarize=lambda a: f"Change food entry {a.get('entry_id')}",
        label="Updating the food log…",
    )
)

register(
    Tool(
        name="delete_food_entry",
        description="Remove a logged food (entry_id from food_day).",
        parameters=obj({"entry_id": {"type": "integer"}}, ["entry_id"]),
        run=_delete_food_entry,
        confirm=True,
        destructive=True,
        prepare=_prepare_delete_entry,
        summarize=lambda a: (
            f"Remove from food log: {a.get('_name') or a.get('entry_id')}"
        ),
        label="Removing from the food log…",
    )
)

register(
    Tool(
        name="food_day",
        description=(
            "A day's food log: entries per meal (with entry ids), totals of kcal and "
            "every nutrient, the targets and what's left, water and the weigh-in."
        ),
        parameters=obj({"day": DAY_PROP}),
        run=_food_day,
        label="Reading the food log…",
    )
)

register(
    Tool(
        name="log_water",
        description="Log water the user drank, in ml (a glass ≈ 250 ml, a bottle 500 ml).",
        parameters=obj({"ml": {"type": "integer"}, "day": DAY_PROP}, ["ml"]),
        run=_log_water,
        confirm=True,
        summarize=lambda a: f"Log water: {a.get('ml')} ml",
        label="Logging water…",
    )
)

register(
    Tool(
        name="log_weight",
        description="Log a weigh-in (kg, optionally body fat %). One per day; a new one replaces it.",
        parameters=obj(
            {
                "weight_kg": {"type": "number"},
                "body_fat_pct": {"type": "number"},
                "day": DAY_PROP,
            },
            ["weight_kg"],
        ),
        run=_log_weight,
        confirm=True,
        summarize=lambda a: f"Log weight: {a.get('weight_kg')} kg",
        label="Logging weight…",
    )
)

register(
    Tool(
        name="weight_history",
        description="Weigh-ins with a 7-day trend and the change per week.",
        parameters=obj(
            {"days": {"type": "integer", "description": "How far back (default 90)"}}
        ),
        run=_weight_history,
        label="Reading weigh-ins…",
    )
)

register(
    Tool(
        name="set_nutrition_targets",
        description=(
            "Set the daily targets (same every day): kcal, protein, carbs, sugar, fat, "
            "sat_fat, fiber, salt in grams, water_ml. Only the given ones change."
        ),
        parameters=obj(
            {
                **{k: {"type": "number"} for k in NUTRIENTS},
                "water_ml": {"type": "number"},
            }
        ),
        run=_set_targets,
        confirm=True,
        summarize=lambda a: (
            "Set targets: "
            + ", ".join(f"{k} {v}" for k, v in a.items() if not k.startswith("_"))
        ),
        label="Setting targets…",
    )
)

register(
    Tool(
        name="save_meal",
        description=(
            "Save a combination of foods under a name ('my usual oats') so it can be "
            "logged in one go. items: [{food_id, amount, unit}]. Same name replaces it."
        ),
        parameters=obj(
            {
                "name": {"type": "string"},
                "items": {
                    "type": "array",
                    "items": obj(
                        {
                            "food_id": {"type": "integer"},
                            "amount": {"type": "number"},
                            "unit": {"type": "string"},
                        },
                        ["food_id", "amount"],
                    ),
                },
            },
            ["name", "items"],
        ),
        run=_save_meal,
        confirm=True,
        summarize=lambda a: f"Save meal: {a.get('name')}",
        label="Saving the meal…",
    )
)

register(
    Tool(
        name="list_saved_meals",
        description="The user's saved meals with their foods and kcal.",
        parameters=obj({}),
        run=_list_meals,
        label="Reading saved meals…",
    )
)

register(
    Tool(
        name="log_saved_meal",
        description="Log a saved meal (all its foods). scale 0.5 = half, 2 = double.",
        parameters=obj(
            {
                "name": {"type": "string"},
                "meal": MEAL_PROP,
                "day": DAY_PROP,
                "scale": {"type": "number"},
            },
            ["name"],
        ),
        run=_log_saved_meal,
        confirm=True,
        summarize=lambda a: f"Log saved meal: {a.get('name')}",
        label="Logging the meal…",
    )
)

register(
    Tool(
        name="delete_saved_meal",
        description="Delete a saved meal (the foods and old log entries stay).",
        parameters=obj({"name": {"type": "string"}}, ["name"]),
        run=_delete_meal,
        confirm=True,
        destructive=True,
        summarize=lambda a: f"Delete saved meal: {a.get('name')}",
        label="Deleting the saved meal…",
    )
)
