"""Watch data from Health Connect: daily rows, synced weigh-ins (manual
wins), the tool and the sleep-vs-energy view."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.services import body, nutrition, training
from app.services.planner import today
from app.services.tools import ToolContext, ToolError
from app.services.tools import get as get_tool
from tests.test_db_ingest import _db_reachable, api_client, session_factory  # noqa: F401

pytestmark = pytest.mark.skipif(not _db_reachable(), reason="PostgreSQL not reachable")


async def test_sync_days_and_weights(session_factory, api_client) -> None:
    day = today()
    yesterday = day - timedelta(days=1)
    response = await api_client.post(
        "/api/body/sync",
        json={
            "days": [
                {"day": yesterday.isoformat(), "steps": 8000.4, "sleep_minutes": 420, "resting_hr": 52,
                 "sleep_start": "2026-12-09T23:10:00Z", "exercises": [{"type": "strength", "minutes": 70, "kcal": 300}]},
                {"day": day.isoformat(), "steps": 1200},
            ],
            "weights": [
                {"day": yesterday.isoformat(), "weight_kg": 82.4, "body_fat_pct": 18},
                {"day": day.isoformat(), "weight_kg": 82.0},
            ],
        },
    )
    assert response.json() == {"days": 2, "weights": 2}
    # Partial update keeps the other fields; a manual weigh-in wins.
    async with session_factory() as session:
        await body.save_days(session, [{"day": yesterday.isoformat(), "steps": 9000}])
        await nutrition.log_weight(session, 81.5, day=day)
        assert await body.save_weights(session, [{"day": day.isoformat(), "weight_kg": 83}]) == 0
        rows = await body.recent_days(session, 7)
        history = await nutrition.weight_history(session, 7)
    assert rows[0]["steps"] == 9000 and rows[0]["sleep_minutes"] == 420
    assert rows[0]["exercises"][0]["type"] == "strength"
    assert [w["weight_kg"] for w in history["weights"]] == [82.4, 81.5]
    daily = (await api_client.get("/api/body/daily", params={"days": 7})).json()
    assert daily["averages"]["steps"] == pytest.approx(5100)


async def test_tool_and_energy_vs_sleep(session_factory) -> None:
    ctx = ToolContext(session_factory=session_factory)
    with pytest.raises(ToolError, match="Health Connect"):
        await get_tool("body_days").run(ctx, {})
    async with session_factory() as session:
        await body.save_days(session, [{"day": today().isoformat(), "sleep_minutes": 380}])
        await training.ensure_seeded(session)
        await training.start_session(session, energy=2)
    result = await get_tool("body_days").run(ctx, {"days": 3})
    assert result["averages"]["sleep_minutes"] == 380
    energy = await get_tool("workout_energy").run(ctx, {})
    assert energy["workouts"][0] == {**energy["workouts"][0], "energy": 2, "sleep_minutes": 380}
