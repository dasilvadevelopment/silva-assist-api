"""Todos, calendar and deadline suggestions, against a real CalDAV server.

A throw-away Radicale server (a small CalDAV server, dev dependency) is
started per test module, so the CalDAV code is exercised for real.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import time as time_module
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import caldav
import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.assistant import ActionStatus, PendingAction
from app.models.files import File, FileStatus
from app.schemas.files import ExtractionResult
from app.services import ingest, planner, suggestions
from app.services import tools as tool_registry
from tests.test_assistant import answer_text, events, model, text_round, tool_round  # noqa: F401
from tests.test_chats import _drain, _new_chat
from tests.test_db_ingest import _db_reachable, api_client, session_factory  # noqa: F401

db_only = pytest.mark.skipif(not _db_reachable(), reason="PostgreSQL not reachable")
AMS = ZoneInfo("Europe/Amsterdam")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def radicale_url(tmp_path_factory):
    port = _free_port()
    folder = tmp_path_factory.mktemp("radicale")
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "radicale",
            "--server-hosts",
            f"127.0.0.1:{port}",
            "--storage-filesystem-folder",
            str(folder),
            "--auth-type",
            "none",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time_module.time() + 15
    while time_module.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                break
        except OSError:
            time_module.sleep(0.1)
    url = f"http://127.0.0.1:{port}/"
    client = caldav.DAVClient(url=url, username="kevin", password="x")
    client.principal().make_calendar(name="Personal", supported_calendar_component_set=["VEVENT"])
    yield url
    process.terminate()
    process.wait(timeout=10)


@pytest.fixture
def caldav_settings(radicale_url, monkeypatch):
    settings = get_settings()
    # A fresh Radicale user per test (each has its own calendars) keeps
    # tests independent now that todos are read from every list.
    user = f"kevin{uuid.uuid4().hex[:6]}"
    caldav.DAVClient(url=radicale_url, username=user, password="x").principal().make_calendar(
        name="Personal", supported_calendar_component_set=["VEVENT"]
    )
    monkeypatch.setattr(settings, "caldav_url", radicale_url)
    monkeypatch.setattr(settings, "caldav_username", user)
    monkeypatch.setattr(settings, "caldav_app_password", "x")
    monkeypatch.setattr(settings, "caldav_todo_list", "Silva")
    return settings


# --- unit ---------------------------------------------------------------------------


class TestDates:
    def test_parse_when(self) -> None:
        assert planner.parse_when("2026-12-12") == date(2026, 12, 12)
        assert planner.parse_when("2026-12-12T14:30") == datetime(2026, 12, 12, 14, 30, tzinfo=AMS)
        assert planner.parse_when("2026-12-12 09:05") == datetime(2026, 12, 12, 9, 5, tzinfo=AMS)
        utc = planner.parse_when("2026-07-01T10:00Z")
        assert utc.hour == 12 and utc.tzinfo == AMS  # summer time
        assert planner.parse_when("") is None
        with pytest.raises(planner.PlannerError):
            planner.parse_when("next friday")

    def test_human(self) -> None:
        this_year = planner.today().year
        assert planner.human(date(this_year, 12, 12)).endswith("12 Dec")
        assert planner.human(datetime(this_year, 12, 12, 14, 30, tzinfo=AMS)).endswith("12 Dec 14:30")
        assert planner.human(date(this_year + 1, 1, 2)).endswith(str(this_year + 1))

    def test_event_fields_duration_and_order(self) -> None:
        fields = planner.event_fields(
            {"title": "Tandarts", "start": "2026-12-11T10:00", "duration_minutes": 30}
        )
        assert fields["end"] == datetime(2026, 12, 11, 10, 30, tzinfo=AMS)
        with pytest.raises(planner.PlannerError):
            planner.event_fields({"start": "2026-12-11T10:00", "end": "2026-12-11T09:00"})

    def test_summaries(self) -> None:
        add_todo = tool_registry.get("add_todo")
        assert add_todo.describe({"title": "Verzekering opzeggen", "due": "2030-12-13"}) == (
            "Add todo: Verzekering opzeggen (due Fri 13 Dec 2030)"
        )
        add_event = tool_registry.get("add_event")
        text = add_event.describe(
            {"title": "Tandarts", "start": "2030-12-11T10:00", "end": "2030-12-11T10:30", "location": "Delft"}
        )
        assert text == "Add to calendar: Tandarts — Wed 11 Dec 2030 10:00–10:30 @ Delft"

    def test_planner_tools_are_hidden_until_caldav_is_set_up(self, monkeypatch) -> None:
        monkeypatch.setattr(get_settings(), "caldav_url", "")
        names = [s["function"]["name"] for s in tool_registry.schemas()]
        assert "add_todo" not in names and "search_files" in names
        monkeypatch.setattr(get_settings(), "caldav_url", "https://x")
        monkeypatch.setattr(get_settings(), "caldav_username", "u")
        monkeypatch.setattr(get_settings(), "caldav_app_password", "p")
        names = [s["function"]["name"] for s in tool_registry.schemas()]
        assert {"add_todo", "list_events", "add_event"} <= set(names)


class TestSuggestions:
    def _extraction(self, **fields) -> ExtractionResult:
        base = {
            "category_path": "invoices",
            "confidence": 0.9,
            "transcription": "x",
            "merchant": "Eneco",
            "total_amount": Decimal("84.2"),
            "currency": "EUR",
        }
        return ExtractionResult(**{**base, **fields})

    def test_payment_becomes_a_todo(self) -> None:
        extraction = self._extraction(due_kind="payment", due_date=date(2030, 12, 20))
        tool, args = suggestions.build_suggestion(extraction, "eneco.pdf", date(2030, 12, 1))
        assert tool == "add_todo"
        assert args["title"] == "Pay Eneco €84.20" and args["due"] == "2030-12-20"
        assert "eneco.pdf" in args["notes"]

    def test_model_title_keeps_the_amount(self) -> None:
        extraction = self._extraction(
            due_kind="payment", due_date=date(2030, 12, 20), due_title="Factuur Eneco betalen"
        )
        _, args = suggestions.build_suggestion(extraction, "e.pdf", date(2030, 12, 1))
        assert args["title"] == "Factuur Eneco betalen (€84.20)"

    def test_appointment_becomes_an_event(self) -> None:
        extraction = self._extraction(
            merchant="Tandartspraktijk Delft",
            due_kind="appointment",
            due_date=date(2030, 12, 11),
            due_time="10:15",
            due_title="Tandarts",
            address="Markt 1, Delft",
            total_amount=None,
        )
        tool, args = suggestions.build_suggestion(extraction, "brief.pdf", date(2030, 12, 1))
        assert tool == "add_event"
        assert args["start"] == "2030-12-11T10:15" and args["duration_minutes"] == 60
        assert args["location"] == "Markt 1, Delft" and args["title"] == "Tandarts"

    def test_past_or_missing_dates_are_ignored(self) -> None:
        past = self._extraction(due_kind="payment", due_date=date(2020, 1, 1))
        assert suggestions.build_suggestion(past, "x", date(2030, 1, 1)) is None
        assert suggestions.build_suggestion(self._extraction(), "x", date(2030, 1, 1)) is None

    def test_bad_due_fields_do_not_break_extraction(self) -> None:
        cleaned = ingest._clean_due(
            {"due_kind": "Payment", "due_date": "soon", "due_time": "25:00", "due_title": "x"}
        )
        assert cleaned["due_date"] is None and cleaned["due_kind"] is None
        cleaned = ingest._clean_due(
            {"due_kind": "appointment", "due_date": "2030-12-11", "due_time": "9:30"}
        )
        assert cleaned["due_date"] == date(2030, 12, 11) and cleaned["due_time"] == "9:30"


# --- CalDAV via the API --------------------------------------------------------------


class TestPlannerApi:
    def test_not_configured_is_503(self, monkeypatch) -> None:
        from fastapi.testclient import TestClient

        from app.main import app

        monkeypatch.setattr(get_settings(), "caldav_url", "")
        response = TestClient(app).get("/api/todos")
        assert response.status_code == 503 and "CALDAV_URL" in response.json()["detail"]

    def test_todos_roundtrip(self, caldav_settings) -> None:
        from fastapi.testclient import TestClient

        from app.main import app

        client = TestClient(app)
        later = (planner.today() + timedelta(days=5)).isoformat()
        soon = (planner.today() + timedelta(days=1)).isoformat() + "T09:00"
        first = client.post("/api/todos", json={"title": "Huur betalen", "due": later})
        assert first.status_code == 201, first.text
        second = client.post("/api/todos", json={"title": "Bel garage", "due": soon, "priority": 1})
        client.post("/api/todos", json={"title": "Zonder datum"})

        listed = client.get("/api/todos").json()
        assert [t["title"] for t in listed] == ["Bel garage", "Huur betalen", "Zonder datum"]
        assert listed[0]["due_has_time"] is True and listed[0]["priority"] == 1

        uid = second.json()["uid"]
        patched = client.patch(f"/api/todos/{uid}", json={"title": "Bel de garage"})
        assert patched.json()["title"] == "Bel de garage"
        done = client.post(f"/api/todos/{uid}/complete")
        assert done.json()["completed"] is True
        assert [t["title"] for t in client.get("/api/todos").json()] == ["Huur betalen", "Zonder datum"]
        everything = client.get("/api/todos", params={"include_completed": True}).json()
        assert len(everything) == 3

        assert client.delete(f"/api/todos/{first.json()['uid']}").status_code == 204
        assert client.delete(f"/api/todos/{first.json()['uid']}").status_code == 404
        assert client.post("/api/todos", json={"title": "x", "due": "morgen"}).status_code == 422

    def test_todo_lists(self, caldav_settings) -> None:
        from fastapi.testclient import TestClient

        from app.main import app

        client = TestClient(app)
        assert client.get("/api/todo-lists").json() == {"lists": ["Silva"], "default": "Silva"}
        # An unknown list is an error that names the existing ones.
        missing = client.post("/api/todos", json={"title": "Mailboxen", "list": "Work"})
        assert missing.status_code == 404 and "Silva" in missing.json()["detail"]

        assert client.post("/api/todo-lists", json={"name": "Work"}).status_code == 201
        assert client.post("/api/todo-lists", json={"name": "work"}).status_code == 409
        assert sorted(client.get("/api/todo-lists").json()["lists"]) == ["Silva", "Work"]
        # Todo lists are not event calendars.
        assert all(e["calendar"] != "Work" for e in client.get("/api/events").json())

        work = client.post("/api/todos", json={"title": "Mailboxen Tjeerd", "list": "work"})
        assert work.status_code == 201 and work.json()["list"] == "Work"
        client.post("/api/todos", json={"title": "Boodschappen"})

        everything = client.get("/api/todos").json()
        assert {(t["title"], t["list"]) for t in everything} == {
            ("Mailboxen Tjeerd", "Work"),
            ("Boodschappen", "Silva"),
        }
        only_work = client.get("/api/todos", params={"list": "Work"}).json()
        assert [t["title"] for t in only_work] == ["Mailboxen Tjeerd"]
        # Completing works without knowing the list.
        done = client.post(f"/api/todos/{work.json()['uid']}/complete").json()
        assert done["completed"] is True and done["list"] == "Work"

    async def test_tools_ask_before_using_an_unknown_list(self, caldav_settings) -> None:
        ctx = None
        with pytest.raises(planner.ToolError, match="Ask the user whether to create it"):
            await planner._prepare_add_todo(ctx, {"title": "x", "list": "Work"})  # type: ignore[arg-type]
        args = await planner._prepare_create_list(ctx, {"name": "Work"})  # type: ignore[arg-type]
        from app.services import tools as tool_registry

        tool_registry.load_all()
        assert tool_registry.get("create_todo_list").describe(args) == "Create todo list: Work"
        await planner._create_todo_list(ctx, args)  # type: ignore[arg-type]
        prepared = await planner._prepare_add_todo(ctx, {"title": "x", "list": "work"})  # type: ignore[arg-type]
        assert prepared["list"] == "Work"
        assert planner._todo_summary("Add todo", prepared) == "Add todo: x in Work"

    def test_events_roundtrip(self, caldav_settings) -> None:
        from fastapi.testclient import TestClient

        from app.main import app

        client = TestClient(app)
        day = planner.today() + timedelta(days=3)
        created = client.post(
            "/api/events",
            json={
                "title": "Tandarts",
                "start": f"{day.isoformat()}T10:00",
                "duration_minutes": 30,
                "location": "Delft",
            },
        )
        assert created.status_code == 201, created.text
        assert created.json()["calendar"] == "Personal"
        client.post("/api/events", json={"title": "Vrij", "start": (day + timedelta(days=1)).isoformat()})

        listed = client.get("/api/events", params={"from": day.isoformat()}).json()
        mine = [e for e in listed if e["title"] in ("Tandarts", "Vrij")]
        assert [e["title"] for e in mine][:2] == ["Tandarts", "Vrij"]
        assert mine[1]["all_day"] is True
        assert mine[0]["start"].endswith("10:00:00+01:00") or mine[0]["start"].endswith("10:00:00+02:00")

        uid = created.json()["uid"]
        moved = client.patch(f"/api/events/{uid}", json={"start": f"{day.isoformat()}T15:00"})
        assert moved.json()["end"][11:16] == "15:30"  # kept its length
        assert client.delete(f"/api/events/{uid}").status_code == 204
        assert client.get("/api/events", params={"from": "2026-12-10", "to": "2026-12-01"}).status_code == 422


# --- chat + suggestions -------------------------------------------------------------


@db_only
class TestPlannerInChat:
    async def test_chat_proposes_a_todo_that_lands_after_confirmation(
        self, api_client, model, caldav_settings
    ) -> None:
        due = (planner.today() + timedelta(days=2)).isoformat()
        model["rounds"] = [tool_round(("add_todo", {"title": "Verzekering opzeggen", "due": due}))]
        chat_id = await _new_chat(api_client)
        response = await api_client.post(
            f"/api/chats/{chat_id}/reply",
            json={"model": "qwen4", "content": "Ik moet de verzekering opzeggen voor overmorgen"},
        )
        await _drain()
        confirm = [p for n, p in events(response.text) if n == "confirm"][0]
        assert confirm["summary"].startswith("Add todo: Verzekering opzeggen (due ")
        assert await planner.list_todos() == []

        result = await api_client.post(f"/api/actions/{confirm['action_id']}/confirm", json={})
        assert result.json()["status"] == "done"
        todos = await planner.list_todos()
        assert [(t.title, t.due) for t in todos] == [("Verzekering opzeggen", date.fromisoformat(due))]

        model["rounds"] = [tool_round(("list_todos", {})), text_round("Je hebt 1 todo.")]
        reply = await api_client.post(
            f"/api/chats/{chat_id}/reply", json={"model": "qwen4", "content": "Wat moet ik nog doen?"}
        )
        await _drain()
        assert answer_text(reply.text) == "Je hebt 1 todo."
        assert "Verzekering opzeggen" in model["sent"][-1][-1]["content"]

    async def test_invoice_deadline_becomes_a_suggestion(
        self, api_client, session_factory, caldav_settings, monkeypatch
    ) -> None:
        import app.core.database as database

        monkeypatch.setattr(database, "async_session_factory", session_factory)
        async with session_factory() as session:
            record = File(
                id=uuid.uuid4(),
                original_filename="eneco.pdf",
                stored_path="invoices/eneco.pdf",
                mime_type="application/pdf",
                size=1,
                sha256=uuid.uuid4().hex,
                status=FileStatus.DONE.value,
                tags=[],
            )
            session.add(record)
            await session.commit()
        due = planner.today() + timedelta(days=10)
        extraction = ExtractionResult(
            category_path="invoices",
            confidence=0.9,
            transcription="Factuur",
            merchant="Eneco",
            total_amount=Decimal("84.20"),
            currency="EUR",
            due_kind="payment",
            due_date=due,
        )
        action = await suggestions.suggest_from_extraction(session_factory, record.id, extraction)
        assert action is not None and action.file_id == record.id and action.chat_id is None
        # Reprocessing does not suggest it twice.
        assert await suggestions.suggest_from_extraction(session_factory, record.id, extraction) is None

        listed = (await api_client.get("/api/actions", params={"suggestions_only": True})).json()
        assert [a["summary"] for a in listed] == [action.summary]
        assert listed[0]["file_id"] == str(record.id)

        confirmed = await api_client.post(f"/api/actions/{action.id}/confirm", json={})
        assert confirmed.json()["status"] == ActionStatus.DONE.value
        todos = await planner.list_todos()
        assert todos[0].title == "Pay Eneco €84.20" and todos[0].due == due
        async with session_factory() as session:
            stored = (await session.execute(select(PendingAction))).scalar_one()
            assert stored.status == "done"
