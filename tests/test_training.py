"""Training: gym notation, exercises and aliases, warmup detection, RIR,
e1RM/PRs, double progression, versioned workout templates, and the
training API."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.models.health import WorkoutSession
from app.services import training
from app.services.planner import today
from app.services.tools import ToolContext, ToolError
from app.services.tools import get as get_tool
from tests.test_db_ingest import _db_reachable, api_client, session_factory  # noqa: F401


class TestParseSets:
    def test_basic_rir_and_alias_text(self) -> None:
        assert training.parse_sets("rdl 40x6 rir 2") == [
            {"exercise": "rdl", "weight_kg": 40.0, "reps": 6, "rir": 2.0, "warmup": False}
        ]

    def test_multiple_sets_warmups_and_continuation(self) -> None:
        sets = training.parse_sets("squat 60x5 wu, 80x3 warmup, 100x5x3 @2")
        assert [s["weight_kg"] for s in sets] == [60, 80, 100, 100, 100]
        assert [s["warmup"] for s in sets] == [True, True, False, False, False]
        assert all(s["exercise"] == "squat" for s in sets)
        assert sets[-1]["rir"] == 2

    def test_decimal_comma_kg_and_bodyweight(self) -> None:
        assert training.parse_sets("cable lat raise 12,5kg x 12 @1.5")[0]["weight_kg"] == 12.5
        pull = training.parse_sets("pull-up bw+10x6 rir 1")[0]
        assert pull["exercise"] == "pull-up" and pull["weight_kg"] == 10
        assert training.parse_sets("dips bw x 12")[0]["weight_kg"] == 0

    def test_no_rir_is_undecided(self) -> None:
        assert training.parse_sets("bench 80x5")[0]["warmup"] is None

    def test_name_with_number_and_two_exercises(self) -> None:
        sets = training.parse_sets("45 degree back extension 20x10 @2; bench 80x5 @2")
        assert sets[0]["exercise"] == "45 degree back extension"
        assert sets[1]["exercise"] == "bench"

    def test_unreadable(self) -> None:
        with pytest.raises(training.TrainingError, match="rdl 40x6"):
            training.parse_sets("did some rdls")
        with pytest.raises(training.TrainingError, match="Which exercise"):
            training.parse_sets("40x6")


def test_e1rm() -> None:
    assert training.e1rm(100, 5, 2) == pytest.approx(123.3, abs=0.1)
    assert training.e1rm(100, 1, 0) == 100
    assert training.e1rm(100, 0, None) is None


pytestmark_db = pytest.mark.skipif(not _db_reachable(), reason="PostgreSQL not reachable")


async def _seeded(factory) -> None:
    async with factory() as session:
        await training.ensure_seeded(session)


def _ctx(factory) -> ToolContext:
    return ToolContext(session_factory=factory)


@pytestmark_db
class TestExercises:
    async def test_aliases_resolve_and_unknown_is_never_guessed(self, session_factory) -> None:
        await _seeded(session_factory)
        async with session_factory() as session:
            assert (await training.resolve_exercise(session, "RDL")).name == "Romanian deadlift"
            assert (await training.resolve_exercise(session, "pull ups")).name == "Pull-up"
            assert (await training.resolve_exercise(session, "db lat raise")).name == "Dumbbell lateral raise"
            with pytest.raises(training.TrainingError, match="ask the user whether to add it") as err:
                await training.resolve_exercise(session, "romanian deadlfit")
            assert "Romanian deadlift" in str(err.value)

    async def test_create_is_global_and_rejects_duplicates(self, session_factory) -> None:
        await _seeded(session_factory)
        async with session_factory() as session:
            made = await training.create_exercise(
                session, {"name": "seal row", "aliases": ["Seal"], "kind": "accessory"}
            )
            assert made.name == "Seal row" and made.aliases == ["seal"]
            assert (await training.resolve_exercise(session, "seal")).id == made.id
            with pytest.raises(training.TrainingError, match="already exists"):
                await training.create_exercise(session, {"name": "RDL"})

    async def test_seed_runs_once(self, session_factory) -> None:
        await _seeded(session_factory)
        async with session_factory() as session:
            await training.delete_exercise(session, "Shrug")
            await training.ensure_seeded(session)
            with pytest.raises(training.TrainingError):
                await training.resolve_exercise(session, "shrug")


async def _log(factory, text: str, session_id=None) -> dict:
    async with factory() as session:
        return await training.log_sets(session, training.parse_sets(text), session_id)


async def _past_workout(factory, days_ago: int, text: str, version_id=None) -> int:
    async with factory() as session:
        workout = WorkoutSession(day=today() - timedelta(days=days_ago), template_version_id=version_id)
        workout.ended_at = None
        session.add(workout)
        await session.commit()
        workout_id = workout.id
    await _log(factory, text, workout_id)
    async with factory() as session:
        await training.update_session(session, workout_id, {"finish": True})
    return workout_id


@pytestmark_db
class TestLogging:
    async def test_rdl_is_logged_as_romanian_deadlift_and_starts_a_workout(self, session_factory) -> None:
        await _seeded(session_factory)
        result = await _log(session_factory, "rdl 40x6 rir 2")
        logged = result["logged"][0]
        assert logged["exercise"] == "Romanian deadlift"
        assert (logged["weight_kg"], logged["reps"], logged["rir"], logged["warmup"]) == (40, 6, 2, False)
        assert logged["e1rm"] == pytest.approx(40 * (1 + 8 / 30), abs=0.1)
        assert result["ask_energy"]
        again = await _log(session_factory, "rdl 40x6 rir 2")
        assert again["session_id"] == result["session_id"] and "ask_energy" not in again

    async def test_working_set_without_rir_asks_for_it(self, session_factory) -> None:
        await _seeded(session_factory)
        result = await _log(session_factory, "bench 80x5")
        assert result["needs_rir"] == [result["logged"][0]["id"]]
        assert result["logged"][0]["warmup"] is False
        async with session_factory() as session:
            fixed = await training.update_set(session, result["needs_rir"][0], {"rir": 2})
        assert fixed.rir == 2 and fixed.e1rm

    async def test_light_sets_before_the_working_weight_are_warmups(self, session_factory) -> None:
        await _seeded(session_factory)
        await _past_workout(session_factory, 3, "squat 100x5x3 @2")
        result = await _log(session_factory, "squat 20x8, 60x5, 80x3, 100x5 @2, 90x5")
        flags = [s["warmup"] for s in result["logged"]]
        # 20/60/80 before the first working set: warmups (no RIR asked).
        # 90 after it is a back-off set: working, needs RIR.
        assert flags == [True, True, True, False, False]
        assert result["needs_rir"] == [result["logged"][4]["id"]]
        assert all(s["rir"] is None and s["e1rm"] is None for s in result["logged"][:3])

    async def test_warmup_word_wins_and_rir_makes_it_working(self, session_factory) -> None:
        await _seeded(session_factory)
        await _past_workout(session_factory, 3, "deadlift 150x5 @2")
        result = await _log(session_factory, "deadlift 140x3 wu, 100x5 @4")
        assert [s["warmup"] for s in result["logged"]] == [True, False]

    async def test_prs_for_any_exercise(self, session_factory) -> None:
        await _seeded(session_factory)
        await _past_workout(session_factory, 7, "db lat raise 10x12 @2")
        result = await _log(session_factory, "db lat raise 12x12 @2")
        kinds = {p["type"] for p in result["prs"]}
        assert {"e1RM", "12-rep"} <= kinds
        async with session_factory() as session:
            stats = await training.exercise_stats(session, "lateral raise")
            assert stats["best_e1rm"]["weight_kg"] == 12
            assert {r["reps"]: r["weight_kg"] for r in stats["rep_prs"]}[12] == 12
            assert len(stats["history"]) == 2
            records = await training.records(session)
        assert records[0]["exercise"] == "Dumbbell lateral raise"

    async def test_unknown_exercise_logs_nothing(self, session_factory) -> None:
        await _seeded(session_factory)
        with pytest.raises(training.TrainingError, match="create_exercise"):
            await _log(session_factory, "bench 80x5 @2, zercher squat 60x5 @2")
        async with session_factory() as session:
            assert await training.open_session(session) is None


SQUAT_DAY = [
    {"exercise": "squat", "sets": 3, "reps": "5", "rir": "2-3"},
    {"exercise": "rdl", "sets": 2, "reps": "8-10", "rir": "1-2", "increment_kg": 5},
]
BENCH_DAY = [{"exercise": "bench", "sets": 4, "reps": "4-6"}]


async def _templates(factory) -> tuple[training.WorkoutTemplate, training.WorkoutTemplate]:
    async with factory() as session:
        squat, _ = await training.save_template(session, "Squat day", SQUAT_DAY)
        bench, _ = await training.save_template(session, "Bench day", BENCH_DAY)
    return squat, bench


@pytestmark_db
class TestTemplates:
    async def test_save_and_unknown_exercises(self, session_factory) -> None:
        await _seeded(session_factory)
        squat, bench = await _templates(session_factory)
        data = training.template_dict(squat)
        assert (data["version"], data["position"], data["archived"]) == (1, 0, False)
        assert training.template_dict(bench)["position"] == 1
        rdl = data["exercises"][1]
        assert (rdl["exercise"], rdl["reps"], rdl["rir"], rdl["increment_kg"]) == ("Romanian deadlift", "8-10", "1-2", 5)
        async with session_factory() as session:
            with pytest.raises(training.TrainingError, match="Unknown exercises: zercher"):
                await training.save_template(session, "Other", [{"exercise": "zercher"}])
            assert [t.name for t in await training.list_templates(session)] == ["Squat day", "Bench day"]

    async def test_structural_change_makes_a_version_and_keeps_the_old_one(self, session_factory) -> None:
        await _seeded(session_factory)
        squat, _ = await _templates(session_factory)
        old_version_id = squat.versions[0].id
        await _past_workout(session_factory, 3, "squat 100x5x3 @2", old_version_id)
        async with session_factory() as session:
            # Same plan, other notes/start weight → edited in place.
            same = [dict(SQUAT_DAY[0], notes="belt"), SQUAT_DAY[1]]
            template, status = await training.save_template(session, "squat DAY", same)
            assert status == "updated" and len(template.versions) == 1
            _, status = await training.save_template(session, "Squat day", same)
            assert status == "unchanged"
            # Swap RDL for leg press, more squat sets → v2.
            changed = [
                {"exercise": "squat", "sets": 4, "reps": "5", "rir": "2-3"},
                {"exercise": "leg press", "sets": 3, "reps": "10-12", "rir": "1-2"},
            ]
            template, status = await training.save_template(
                session, "Squat day", changed, "RDL hurt my back"
            )
            assert status == "new_version" and [v.number for v in template.versions] == [1, 2]
            history = training.template_dict(template, history=True)
            v2, v1 = history["versions"]
            assert v2["note"] == "RDL hurt my back" and v1["changes"] == []
            assert set(v2["changes"]) == {
                "added Leg press (3×10-12 @1-2)",
                "removed Romanian deadlift",
                "Squat: sets 3 → 4",
            }
            assert [e["exercise"] for e in v1["exercises"]] == ["Squat", "Romanian deadlift"]
            # The old workout still points at v1.
            old = await training.session_view(session, await training.get_session(session, (await training.history(session))[0]["id"]))
            assert old["template_version"] == 1 and old["template_id"] == template.id

    async def test_reorder_is_a_change_too(self, session_factory) -> None:
        await _seeded(session_factory)
        await _templates(session_factory)
        async with session_factory() as session:
            template, status = await training.save_template(session, "Squat day", SQUAT_DAY[::-1])
            assert status == "new_version"
            changes = training.template_dict(template, history=True)["versions"][0]["changes"]
            assert changes == ["new order: Romanian deadlift, Squat"]

    async def test_rotation_follows_the_last_workout_without_weekdays(self, session_factory) -> None:
        await _seeded(session_factory)
        squat, bench = await _templates(session_factory)
        async with session_factory() as session:
            await training.save_template(session, "Deadlift day", [{"exercise": "deadlift"}])
            assert (await training.next_template(session)).name == "Squat day"
        await _past_workout(session_factory, 2, "squat 100x5 @2", squat.versions[0].id)
        async with session_factory() as session:
            assert (await training.next_template(session)).name == "Bench day"
            # Archived templates are skipped; reorder changes what comes next.
            await training.update_template(session, "bench", {"archived": True})
            assert (await training.next_template(session)).name == "Deadlift day"
            await training.update_template(session, "bench", {"archived": False})
            await training.reorder_templates(session, ["Bench day", "Squat day"])
            names = [t.name for t in await training.list_templates(session)]
            assert names == ["Bench day", "Squat day", "Deadlift day"]
            assert (await training.next_template(session)).name == "Deadlift day"
            workout = await training.start_session(session, energy=3)
            assert workout.name == "Deadlift day"

    async def test_update_template_in_place(self, session_factory) -> None:
        await _seeded(session_factory)
        await _templates(session_factory)
        async with session_factory() as session:
            template, status = await training.update_template(
                session, "squat", {"name": "Legs", "notes": "low bar"}
            )
            assert status == "updated" and template.name == "Legs" and len(template.versions) == 1
            with pytest.raises(training.TrainingError, match="already a template"):
                await training.update_template(session, "Legs", {"name": "bench day"})
            assert await training.delete_template(session, "Legs") == "Legs"
            with pytest.raises(training.TrainingError, match="No template"):
                await training.get_template(session, "Legs")

    async def test_save_workout_as_template(self, session_factory) -> None:
        await _seeded(session_factory)
        await _log(session_factory, "squat 60x5 wu, 100x5 @3, 100x5 @2, 100x4 @1; leg press 150x12 @2, 150x10")
        async with session_factory() as session:
            with pytest.raises(training.TrainingError, match="name"):
                await training.template_from_workout(session)
            template, status = await training.template_from_workout(session, name="Squat day")
            assert status == "created"
            squat, press = training.template_dict(template)["exercises"]
            assert (squat["exercise"], squat["sets"], squat["reps"], squat["rir"], squat["start_weight_kg"]) == ("Squat", 3, "4-5", "1-3", 100)
            # Leg press RIR unknown on one set: range from the known one.
            assert (press["sets"], press["reps"], press["rir"]) == (2, "10-12", "2")
            # The workout now belongs to the template; saving again → same plan.
            workout = await training.open_session(session)
            assert workout.template_version_id == template.versions[0].id
            _, status = await training.template_from_workout(session)
            assert status in ("unchanged", "updated")

    async def test_double_progression(self, session_factory) -> None:
        await _seeded(session_factory)
        squat, _ = await _templates(session_factory)
        version_id = squat.versions[0].id
        slot_id = squat.versions[0].exercises[1].id  # rdl 2x8-10 @1-2, +5
        # Top of the range on both sets at RIR 2 → +5 kg, back to 8 reps.
        await _past_workout(session_factory, 7, "rdl 80x10 @2, 80x10 @1", version_id)
        async with session_factory() as session:
            slot = await session.get(training.TemplateExercise, slot_id)
            up = await training.suggestion(session, slot)
        assert (up["weight_kg"], up["reps"]) == (85, 8)
        # Not all at the top → same weight, one more rep.
        await _past_workout(session_factory, 3, "rdl 85x8 @2, 85x9 @2", version_id)
        async with session_factory() as session:
            slot = await session.get(training.TemplateExercise, slot_id)
            same = await training.suggestion(session, slot)
        assert (same["weight_kg"], same["reps"]) == (85, 9)
        # Ground out (RIR 0 when 1-2 was planned) → same weight.
        await _past_workout(session_factory, 1, "rdl 85x10 @0, 85x10 @0", version_id)
        async with session_factory() as session:
            slot = await session.get(training.TemplateExercise, slot_id)
            hold = await training.suggestion(session, slot)
        assert hold["weight_kg"] == 85 and "harder" in hold["reason"]

    async def test_plan_drives_warmup_detection(self, session_factory) -> None:
        await _seeded(session_factory)
        _, bench = await _templates(session_factory)
        await _past_workout(session_factory, 7, "bench 80x6x4 @3", bench.versions[0].id)
        async with session_factory() as session:
            workout = await training.start_session(session, "bench", energy=4)
            view = await training.session_view(session, workout)
        assert view["energy"] == 4 and view["plan"][0]["suggested"]["weight_kg"] == 82.5
        # 75 < 90 % of 82.5 → warmup; 80 isn't (≥ 74.25) → working, RIR asked.
        result = await _log(session_factory, "bench 40x8, 75x3, 80x3")
        assert [s["warmup"] for s in result["logged"]] == [True, False, False]


@pytestmark_db
class TestTools:
    async def test_tools_and_confirmation(self, session_factory) -> None:
        await _seeded(session_factory)
        assert not get_tool("log_sets").needs_confirmation()
        assert get_tool("delete_set").needs_confirmation()
        assert get_tool("delete_workout").needs_confirmation()
        result = await get_tool("log_sets").run(_ctx(session_factory), {"text": "rdl 40x6 rir 2"})
        set_id = result["logged"][0]["id"]
        prepared = await get_tool("delete_set").prepare(_ctx(session_factory), {"set_id": set_id})
        assert prepared["_set"] == "Romanian deadlift 40×6 (RIR 2)"
        with pytest.raises(ToolError, match="create_exercise"):
            await get_tool("log_sets").run(_ctx(session_factory), {"text": "zercher 60x5 @2"})
        today_view = await get_tool("workout_today").run(_ctx(session_factory), {})
        assert today_view["exercises"][0]["working_sets"] == 1

    async def test_template_tools(self, session_factory) -> None:
        await _seeded(session_factory)
        assert get_tool("delete_template").needs_confirmation()
        assert not get_tool("save_template").needs_confirmation()
        ctx = _ctx(session_factory)
        saved = await get_tool("save_template").run(
            ctx, {"name": "Squat day", "exercises": SQUAT_DAY}
        )
        assert saved["status"] == "created"
        await get_tool("save_template").run(
            ctx, {"name": "Squat day", "exercises": SQUAT_DAY[:1], "change_note": "no RDL"}
        )
        listed = await get_tool("list_templates").run(ctx, {})
        assert listed["next"] == "Squat day" and listed["templates"][0]["version"] == 2
        history = await get_tool("template_history").run(ctx, {"template": "squat"})
        assert history["versions"][0]["changes"] == ["removed Romanian deadlift"]
        # Passing a template back exactly as read (incl. the shown default
        # increments) is not a change.
        again = await get_tool("save_template").run(
            ctx, {"name": "Squat day", "exercises": listed["templates"][0]["exercises"]}
        )
        assert again["status"] == "unchanged"
        preview = await get_tool("workout_today").run(ctx, {})
        assert preview["next"]["name"] == "Squat day" and preview["next"]["version"] == 2


@pytestmark_db
class TestApi:
    async def test_quick_entry_and_today(self, api_client, session_factory) -> None:
        await _seeded(session_factory)
        started = (await api_client.post("/api/training/sessions", json={"energy": 3})).json()
        response = await api_client.post(
            f"/api/training/sessions/{started['id']}/quick", json={"text": "rdl 40x6 rir 2"}
        )
        assert response.status_code == 201
        assert response.json()["logged"][0]["exercise"] == "Romanian deadlift"
        today_view = (await api_client.get("/api/training/today")).json()
        assert today_view["session"]["id"] == started["id"]
        bad = await api_client.post(f"/api/training/sessions/{started['id']}/quick", json={"text": "zercher 1x1"})
        assert bad.status_code == 404
        exercises = (await api_client.get("/api/training/exercises")).json()
        assert any(e["name"] == "Squat" and "sq" in e["aliases"] for e in exercises)
        finished = await api_client.patch(f"/api/training/sessions/{started['id']}", json={"finish": True})
        assert finished.json()["ended_at"]
        assert (await api_client.get("/api/training/sessions")).json()[0]["exercises"][0]["working_sets"] == 1

    async def test_templates_api(self, api_client, session_factory) -> None:
        await _seeded(session_factory)
        created = await api_client.post(
            "/api/training/templates", json={"name": "Squat day", "exercises": SQUAT_DAY}
        )
        assert created.status_code == 201 and created.json()["status"] == "created"
        template_id = created.json()["id"]
        await api_client.post("/api/training/templates", json={"name": "Bench day", "exercises": BENCH_DAY})
        patched = await api_client.patch(
            f"/api/training/templates/{template_id}",
            json={"exercises": [{"exercise": "front squat", "sets": 3, "reps": "6-8"}], "change_note": "variation block"},
        )
        body = patched.json()
        assert body["status"] == "new_version" and body["version"] == 2
        assert body["versions"][0]["note"] == "variation block" and len(body["versions"]) == 2
        bench_id = (await api_client.get("/api/training/templates")).json()[1]["id"]
        order = await api_client.post("/api/training/templates/order", json={"ids": [bench_id, template_id]})
        assert [t["name"] for t in order.json()] == ["Bench day", "Squat day"]
        today_view = (await api_client.get("/api/training/today")).json()
        assert today_view["next"]["name"] == "Bench day"
        started = (await api_client.post("/api/training/sessions", json={"template": "squat"})).json()
        assert started["name"] == "Squat day" and started["template_version"] == 2
        await api_client.post(f"/api/training/sessions/{started['id']}/quick", json={"text": "front squat 80x8 @2, 80x7 @1"})
        saved = await api_client.post(f"/api/training/sessions/{started['id']}/template", json={})
        assert saved.json()["status"] == "new_version" and saved.json()["version"] == 3
        assert (await api_client.get(f"/api/training/templates/{template_id}")).json()["versions"][0]["changes"] == [
            "Front squat: sets 3 → 2, reps 6-8 → 7-8, RIR 2-3 → 1-2"
        ]
        assert (await api_client.delete(f"/api/training/templates/{template_id}")).status_code == 204
