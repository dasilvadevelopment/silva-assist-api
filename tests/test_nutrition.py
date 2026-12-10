"""Food: Open Food Facts (barcode / store search), label photos, logging
with g/ml/servings, saved meals, water, weigh-ins, targets and the API."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest

from app.services import nutrition
from app.services.planner import today
from app.services.tools import ToolContext, ToolError
from app.services.tools import get as get_tool
from tests.test_db_ingest import _db_reachable, api_client, session_factory  # noqa: F401

KWARK = {
    "code": "8718452318012",
    "product_name_nl": "Magere kwark",
    "brands": "AH",
    "stores": "Albert Heijn",
    "quantity": "500 g",
    "serving_size": "150 g",
    "serving_quantity": "150",
    "nutriments": {
        "energy-kcal_100g": 57,
        "proteins_100g": 9.4,
        "carbohydrates_100g": 3.6,
        "sugars_100g": 3.6,
        "fat_100g": 0.2,
        "saturated-fat_100g": 0.1,
        "salt_100g": 0.1,
    },
}
COLA = {
    "code": "5449000000996",
    "product_name": "Coca-Cola",
    "brands": "Coca-Cola",
    "stores": "Jumbo, Albert Heijn",
    "quantity": "1,5 l",
    "nutrition_data_per": "100g",
    "nutriments": {"energy_100g": 180, "sugars_100g": 10.6, "carbohydrates_100g": 10.6},
}


@pytest.fixture
def off(monkeypatch):
    """Open Food Facts answering from KWARK/COLA; records the requests."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path.endswith(f"{KWARK['code']}.json"):
            return httpx.Response(200, json={"status": 1, "product": KWARK})
        if path.endswith(f"{COLA['code']}.json"):
            return httpx.Response(200, json={"status": 1, "product": COLA})
        if path.startswith("/api/v2/product/"):
            return httpx.Response(404, json={"status": 0})
        if path == "/cgi/search.pl":
            store = request.url.params.get("tag_1")
            products = [KWARK] if store in (None, "Albert Heijn") else []
            return httpx.Response(200, json={"products": products})
        return httpx.Response(500)

    monkeypatch.setattr(
        nutrition,
        "_off_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return seen


class TestParsing:
    def test_off_product(self) -> None:
        draft = nutrition.off_draft(KWARK, "ah")
        assert draft["store"] == "Albert Heijn" and draft["barcode"] == KWARK["code"]
        assert (draft["kcal"], draft["protein"], draft["serving_size"]) == (57, 9.4, 150)
        assert draft["fiber"] is None and draft["unit"] == "g"

    def test_kj_only_and_liquids(self) -> None:
        draft = nutrition.off_draft(COLA)
        assert draft["kcal"] == pytest.approx(43, abs=0.1)
        assert draft["unit"] == "ml"
        assert draft["store"] is None  # sold in several stores, none asked

    def test_label_per_serving_only(self) -> None:
        draft = nutrition.label_draft(
            {
                "name": "Proteïnereep",
                "serving_size": 60,
                "per_100": {"kcal": None},
                "per_serving": {"kcal": 210, "protein": 20, "fat": 6},
            }
        )
        assert draft["kcal"] == 350 and draft["protein"] == pytest.approx(33.33, abs=0.01)
        assert draft["source"] == "label"

    def test_label_without_kcal_fails(self) -> None:
        with pytest.raises(nutrition.NutritionError, match="calories"):
            nutrition.label_draft({"per_100": {"protein": 3}})

    def test_store_names_and_meals(self) -> None:
        assert nutrition.store_name("AH") == "Albert Heijn"
        assert nutrition.store_name("appie") == "Albert Heijn"
        assert nutrition.store_name("Marqt") == "Marqt"
        assert nutrition.parse_meal("ontbijt") == "breakfast"
        with pytest.raises(nutrition.NutritionError):
            nutrition.parse_meal("brunch")


pytestmark_db = pytest.mark.skipif(not _db_reachable(), reason="PostgreSQL not reachable")


def _ctx(factory) -> ToolContext:
    return ToolContext(session_factory=factory)


@pytestmark_db
class TestFoods:
    async def test_barcode_is_saved_on_first_scan(self, session_factory, off) -> None:
        async with session_factory() as session:
            food = await nutrition.food_for_barcode(session, KWARK["code"])
            again = await nutrition.food_for_barcode(session, KWARK["code"])
            assert again.id == food.id and food.source == "openfoodfacts"
            assert await nutrition.food_for_barcode(session, "123") is None
        product_requests = [r for r in off if "/product/" in r.url.path]
        assert len(product_requests) == 2  # kwark once, unknown once

    async def test_store_specific_search_and_web_fallback_note(self, session_factory, off) -> None:
        result = await get_tool("find_food").run(_ctx(session_factory), {"query": "magere kwark", "store": "AH"})
        assert result["openfoodfacts"][0]["store"] == "Albert Heijn"
        assert "note" not in result
        jumbo = await get_tool("find_food").run(_ctx(session_factory), {"query": "magere kwark", "store": "jumbo"})
        assert jumbo["openfoodfacts"] == [] and "Jumbo" in jumbo["note"] and "label" in jumbo["note"]

    async def test_own_foods_first_and_store_specific(self, session_factory, off) -> None:
        async with session_factory() as session:
            await nutrition.save_food(session, {"name": "Magere kwark", "store": "Jumbo", "kcal": 55, "protein": 9})
            await nutrition.save_food(session, {"name": "Magere kwark", "store": "AH", "kcal": 57, "protein": 9.4})
            # Same name+store = same product: updated, not duplicated.
            await nutrition.save_food(session, {"name": "magere kwark", "store": "jumbo", "kcal": 56})
        result = await get_tool("find_food").run(_ctx(session_factory), {"query": "kwark", "store": "jumbo"})
        assert [(f["store"], f["per_100"]["kcal"]) for f in result["saved"]] == [("Jumbo", 56)]
        assert "openfoodfacts" not in result  # found locally for that store

    async def test_save_food_from_store_site_adds_source(self, session_factory) -> None:
        ctx = _ctx(session_factory)
        result = await get_tool("save_food").run(
            ctx,
            {"name": "Skyr naturel", "store": "Lidl", "kcal": 63, "protein": 11, "source": "web",
             "source_url": "https://www.lidl.nl/p/skyr"},
        )
        assert result["saved"]["source"] == "web"
        assert ctx.state.sources[0]["url"] == "https://www.lidl.nl/p/skyr"
        assert not get_tool("save_food").needs_confirmation()


@pytestmark_db
class TestLog:
    async def _food(self, factory, **fields):
        async with factory() as session:
            return await nutrition.save_food(
                session,
                {"name": "Havermout", "kcal": 370, "protein": 13, "carbs": 59, "fat": 7, "fiber": 10,
                 "serving_name": "1 bowl", "serving_size": 80, **fields},
            )

    async def test_grams_servings_totals_and_targets(self, session_factory) -> None:
        oats = await self._food(session_factory)
        async with session_factory() as session:
            await nutrition.set_targets(session, {"kcal": 2800, "protein": 180, "water_ml": 3000})
            a = await nutrition.log_food(session, oats, 1, "serving", "breakfast")
            b = await nutrition.log_food(session, oats, 40, "g", "snack")
            await nutrition.log_water(session, 500)
            day = await nutrition.day_summary(session)
        assert a.quantity == 80 and a.kcal == pytest.approx(296)
        assert b.kcal == pytest.approx(148)
        assert day["totals"]["kcal"] == pytest.approx(444)
        assert day["remaining"]["kcal"] == pytest.approx(2356)
        assert day["remaining"]["protein"] == pytest.approx(180 - 15.6)
        assert day["remaining"]["salt"] is None  # no target
        assert day["meal_kcal"] == {"breakfast": 296, "lunch": 0, "dinner": 0, "snack": 148}
        assert day["water_ml"] == 500
        assert day["totals"]["sugar"] is None  # unknown stays unknown

    async def test_snapshot_survives_food_changes_and_edit_rescales(self, session_factory) -> None:
        oats = await self._food(session_factory)
        async with session_factory() as session:
            entry = await nutrition.log_food(session, oats, 100, "g", "breakfast")
            await nutrition.update_food(session, oats.id, {"kcal": 400})
            assert (await nutrition.get_entry(session, entry.id)).kcal == 370
            edited = await nutrition.update_entry(session, entry.id, {"amount": 50})
        assert edited.kcal == 200  # recalculated from the food now (400/100 g)

    async def test_serving_without_size_is_refused(self, session_factory) -> None:
        async with session_factory() as session:
            apple = await nutrition.save_food(session, {"name": "Appel", "kcal": 52})
            with pytest.raises(nutrition.NutritionError, match="no serving size"):
                await nutrition.log_food(session, apple, 1, "serving")

    async def test_saved_meal(self, session_factory) -> None:
        oats = await self._food(session_factory)
        async with session_factory() as session:
            milk = await nutrition.save_food(session, {"name": "Halfvolle melk", "unit": "ml", "kcal": 46})
            meal = await nutrition.save_meal(
                session, "Usual oats", [{"food_id": oats.id, "amount": 80}, {"food_id": milk.id, "amount": 250, "unit": "ml"}]
            )
            assert (await nutrition.meal_dict(session, meal))["kcal"] == 411
            entries = await nutrition.log_saved_meal(session, "usual OATS", "breakfast", scale=0.5)
        assert [e.quantity for e in entries] == [40, 125]

    async def test_weight_trend(self, session_factory) -> None:
        async with session_factory() as session:
            for days_ago, kg in [(14, 82.0), (10, 81.8), (7, 81.6), (3, 81.2), (0, 81.0)]:
                await nutrition.log_weight(session, kg, day=today() - timedelta(days=days_ago))
            await nutrition.log_weight(session, 80.8)  # replaces today's
            history = await nutrition.weight_history(session, 30)
        assert len(history["weights"]) == 5 and history["latest"]["weight_kg"] == 80.8
        assert history["weekly_change_kg"] < 0

    async def test_tools(self, session_factory, off) -> None:
        ctx = _ctx(session_factory)
        logged = await get_tool("log_food").run(ctx, {"barcode": KWARK["code"], "amount": 250, "meal": "dinner"})
        assert logged["logged"]["kcal"] == pytest.approx(142.5)
        assert logged["logged"]["name"] == "Magere kwark (AH, Albert Heijn)"
        with pytest.raises(ToolError, match="photo of the label"):
            await get_tool("log_food").run(ctx, {"barcode": "999", "amount": 1})
        assert get_tool("delete_food_entry").needs_confirmation()
        prepared = await get_tool("delete_food_entry").prepare(ctx, {"entry_id": logged["logged"]["id"]})
        assert prepared["_name"].startswith("Magere kwark (AH, Albert Heijn), 250 g (dinner")


@pytestmark_db
class TestApi:
    async def test_food_flow(self, api_client, off, monkeypatch) -> None:
        scanned = await api_client.get(f"/api/nutrition/barcode/{KWARK['code']}")
        assert scanned.status_code == 200
        assert (await api_client.get("/api/nutrition/barcode/42")).status_code == 404

        async def fake_label(image, mime=None):
            return {"name": "Reep", "kcal": 400, "protein": 30, "unit": "g", "source": "label"}

        monkeypatch.setattr(nutrition, "read_label", fake_label)
        label = await api_client.post("/api/nutrition/label", files={"image": ("l.jpg", b"jpg", "image/jpeg")})
        assert label.json()["kcal"] == 400
        created = await api_client.post("/api/nutrition/foods", json={**label.json(), "barcode": "42"})
        assert created.status_code == 201
        assert (await api_client.get("/api/nutrition/barcode/42")).json()["name"] == "Reep"

        entry = await api_client.post(
            "/api/nutrition/entries", json={"food_id": scanned.json()["id"], "amount": 150, "meal": "breakfast"}
        )
        assert entry.status_code == 201
        await api_client.put("/api/nutrition/targets", json={"kcal": 2500})
        await api_client.post("/api/nutrition/water", json={"ml": 250})
        await api_client.post("/api/body/weights", json={"weight_kg": 80})
        day = (await api_client.get("/api/nutrition/day")).json()
        assert day["totals"]["kcal"] == pytest.approx(85.5)
        assert day["targets"]["kcal"] == 2500 and day["water_ml"] == 250 and day["weight"]["weight_kg"] == 80
        listed = (await api_client.get("/api/nutrition/foods")).json()["saved"]
        assert listed[0]["name"] == "Magere kwark"  # recently logged
        deleted = await api_client.delete(f"/api/nutrition/entries/{entry.json()['id']}")
        assert deleted.status_code == 204
