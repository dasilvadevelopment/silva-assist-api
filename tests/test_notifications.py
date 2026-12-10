"""Reminders, the briefing, push delivery and the spending overview."""

from __future__ import annotations

import base64
import json
import threading
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.assistant import KeyValue, PushDevice, SentNotification
from app.models.files import File, FileStatus
from app.services import insights, planner, push, scheduler
from tests.test_db_ingest import _db_reachable, api_client, session_factory  # noqa: F401

db_only = pytest.mark.skipif(not _db_reachable(), reason="PostgreSQL not reachable")
AMS = ZoneInfo("Europe/Amsterdam")


def todo(uid="t1", title="Huur betalen", due=None, completed=False, notes=None) -> planner.TodoItem:
    return planner.TodoItem(
        uid=uid, title=title, due=due, priority=None, notes=notes, completed=completed, completed_at=None
    )


def event(uid="e1", title="Tandarts", start=None, location="Delft") -> planner.EventItem:
    return planner.EventItem(
        uid=uid, title=title, start=start, end=None, location=location, notes=None, calendar="Personal"
    )


# --- timing rules ---------------------------------------------------------------------


class TestReminderTiming:
    settings = get_settings()

    def test_timed_todo_fires_at_its_time_within_the_grace(self) -> None:
        due = datetime(2026, 12, 12, 14, 30, tzinfo=AMS)
        item = todo(due=due)
        assert scheduler.reminders_due([item], [], due - timedelta(minutes=1), self.settings) == []
        fired = scheduler.reminders_due([item], [], due, self.settings)
        assert [n.key for n in fired] == [f"todo:t1:{due.isoformat()}"]
        assert fired[0].body == "Todo due 14:30" and fired[0].url == "silva://plan?todo=t1"
        assert fired[0].payload()["todo"] == "t1"  # → "Done" / "Snooze 1h" buttons
        late = due + timedelta(minutes=self.settings.reminder_grace_minutes)
        assert scheduler.reminders_due([item], [], late, self.settings) == []

    def test_date_only_todo_fires_at_nine_also_on_dst_day(self) -> None:
        # 29 March 2026: clocks go forward at 02:00 in Amsterdam.
        item = todo(due=date(2026, 3, 29))
        nine = datetime(2026, 3, 29, 9, 0, tzinfo=AMS)
        assert nine.utcoffset() == timedelta(hours=2)
        fired = scheduler.reminders_due([item], [], nine.astimezone(ZoneInfo("UTC")), self.settings)
        assert [n.body for n in fired] == ["Todo due today"]
        assert scheduler.reminders_due([item], [], nine - timedelta(minutes=1), self.settings) == []

    def test_done_and_undated_todos_never_fire(self) -> None:
        now = datetime(2026, 12, 12, 9, 0, tzinfo=AMS)
        items = [todo(due=date(2026, 12, 12), completed=True), todo(uid="t2", due=None)]
        assert scheduler.reminders_due(items, [], now, self.settings) == []

    def test_event_fires_before_it_starts(self) -> None:
        start = datetime(2026, 12, 11, 10, 0, tzinfo=AMS)
        fired = scheduler.reminders_due([], [event(start=start)], start - timedelta(minutes=30), self.settings)
        assert fired[0].body == "Starts in 30 min (10:00 · Delft)"
        assert fired[0].key == f"event:e1:{start.isoformat()}"
        assert scheduler.reminders_due([], [event(start=date(2026, 12, 11))], start, self.settings) == []

    def test_moving_a_todo_changes_its_key(self) -> None:
        first = scheduler.reminders_due(
            [todo(due=date(2026, 12, 12))], [], datetime(2026, 12, 12, 9, 0, tzinfo=AMS), self.settings
        )[0]
        second = scheduler.reminders_due(
            [todo(due=date(2026, 12, 13))], [], datetime(2026, 12, 13, 9, 0, tzinfo=AMS), self.settings
        )[0]
        assert first.key != second.key

    def test_briefing_window(self) -> None:
        day = date(2026, 12, 12)
        assert scheduler.briefing_due(datetime(2026, 12, 12, 7, 29, tzinfo=AMS), self.settings) is None
        assert scheduler.briefing_due(datetime(2026, 12, 12, 7, 30, tzinfo=AMS), self.settings) == day
        assert scheduler.briefing_due(datetime(2026, 12, 12, 10, 29, tzinfo=AMS), self.settings) == day
        assert scheduler.briefing_due(datetime(2026, 12, 12, 10, 31, tzinfo=AMS), self.settings) is None

    def test_payload_shape(self) -> None:
        payload = push.Notification(key="k", title="T", body="B", channel="Briefing", url="silva://").payload()
        assert payload["type"] == "Briefing" and payload["url"] == "silva://"
        assert payload == {**payload, "id": push.Notification(key="k", title="x", body="y").payload()["id"]}

    def test_briefing_fallback_text(self) -> None:
        text = insights.fallback_text(
            {
                "weekday": "Friday",
                "events_today": [{"title": "Tandarts", "time": "10:00"}],
                "todos_overdue": ["Huur"],
                "files_waiting_for_input": 2,
            }
        )
        assert "Tandarts (10:00)" in text and "Overdue: Huur" in text and "2 file(s)" in text


# --- real Web Push encryption ------------------------------------------------------------


class _Capture(BaseHTTPRequestHandler):
    received: list[tuple[dict, bytes]] = []

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        _Capture.received.append((dict(self.headers), self.rfile.read(length)))
        self.send_response(201)
        self.end_headers()

    def log_message(self, *args) -> None:
        pass


def test_webpush_message_decrypts_like_a_phone_would() -> None:
    import http_ece
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    receiver = ec.generate_private_key(ec.SECP256R1())
    p256dh = base64.urlsafe_b64encode(
        receiver.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
    ).rstrip(b"=").decode()
    auth_secret = b"0123456789abcdef"
    auth = base64.urlsafe_b64encode(auth_secret).rstrip(b"=").decode()

    server = HTTPServer(("127.0.0.1", 0), _Capture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        _, private_key = push.generate_vapid_keys()
        device = PushDevice(
            endpoint=f"http://127.0.0.1:{server.server_port}/up/abc", p256dh=p256dh, auth=auth
        )
        data = json.dumps(push.Notification(key="k", title="Huur", body="Todo due today").payload())
        assert push._send_webpush(device, data, private_key) == 201
    finally:
        server.shutdown()

    headers, body = _Capture.received[-1]
    assert headers["Content-Encoding"] == "aes128gcm"
    assert headers["Authorization"].startswith("vapid t=")
    decrypted = http_ece.decrypt(body, private_key=receiver, auth_secret=auth_secret, version="aes128gcm")
    assert json.loads(decrypted)["title"] == "Huur"


# --- DB-backed ----------------------------------------------------------------------------


@pytest.fixture
def sent(monkeypatch):
    """Record pushes instead of sending them; a status per endpoint can be scripted."""
    state = {"pushes": [], "status": {}}

    def fake_send(device, data, private_key):
        state["pushes"].append((device.endpoint, json.loads(data)))
        return state["status"].get(device.endpoint, 201)

    monkeypatch.setattr(push, "_send_webpush", fake_send)
    return state


@db_only
class TestPush:
    async def test_vapid_keys_are_generated_once(self, session_factory) -> None:
        async with session_factory() as session:
            first = await push.vapid_keys(session)
        async with session_factory() as session:
            assert await push.vapid_keys(session) == first
            assert (await session.get(KeyValue, push.VAPID_KEY)).value["public"] == first[0]

    async def test_register_send_dedupe_channels_and_gone_devices(
        self, api_client, session_factory, sent, monkeypatch
    ) -> None:
        import app.core.database as database

        monkeypatch.setattr(database, "async_session_factory", session_factory)
        config = (await api_client.get("/api/push/config")).json()
        assert len(base64.urlsafe_b64decode(config["vapid_public_key"] + "==")) == 65
        assert (await api_client.post("/api/push/test")).status_code == 409  # nobody registered

        for name in ("a", "b"):
            response = await api_client.post(
                "/api/push/register",
                json={"endpoint": f"https://ntfy.example/up{name}", "p256dh": "x" * 20, "auth": "y" * 8},
            )
            assert response.status_code == 200
        await api_client.patch(
            "/api/push/channels",
            json={"endpoint": "https://ntfy.example/upb", "channels": {"Briefing": False}},
        )

        note = push.Notification(key="todo:1:2026-12-12", title="Huur", body="due today")
        assert await push.notify(session_factory, note) == 2
        assert await push.notify(session_factory, note) == 0  # never twice
        briefing = push.Notification(key="briefing:x", title="Hi", body="...", channel="Briefing")
        assert await push.notify(session_factory, briefing) == 1  # b switched it off

        sent["status"]["https://ntfy.example/upa"] = 410
        await push.notify(session_factory, push.Notification(key="n3", title="x", body="y"))
        devices = (await api_client.get("/api/push/devices")).json()
        assert [d["channels"]["Briefing"] for d in devices] == [False]  # a was dropped
        test = await api_client.post("/api/push/test", params={"channel": "Files"})
        assert test.json() == {"delivered": 1}

    async def test_failed_delivery_is_retried(self, session_factory, sent) -> None:
        async with session_factory() as session:
            session.add(PushDevice(endpoint="https://e/1", p256dh="p", auth="a", channels={}, failures=0))
            await session.commit()
        sent["status"]["https://e/1"] = 500
        note = push.Notification(key="retry", title="x", body="y")
        assert await push.notify(session_factory, note) == 0
        async with session_factory() as session:
            assert await session.get(SentNotification, "retry") is None
            assert (await session.execute(select(PushDevice))).scalar_one().failures == 1
        sent["status"].clear()
        assert await push.notify(session_factory, note) == 1

    async def test_ntfy_topic(self, session_factory, monkeypatch) -> None:
        requests: list[httpx.Request] = []
        real = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200)

        monkeypatch.setattr(push.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
        monkeypatch.setattr(get_settings(), "ntfy_url", "https://ntfy.example")
        monkeypatch.setattr(get_settings(), "ntfy_topic", "silva-secret")
        delivered = await push.notify(
            session_factory,
            push.Notification(key="n", title="Tandarts", body="Starts in 30 min", url="silva://plan"),
        )
        assert delivered == 1
        assert str(requests[0].url) == "https://ntfy.example/silva-secret"
        assert requests[0].headers["Title"] == "Tandarts" and requests[0].headers["Click"] == "silva://plan"


async def _add_file(session_factory, *, day: date, total: str, category: str, status=FileStatus.DONE.value):
    async with session_factory() as session:
        session.add(
            File(
                id=uuid.uuid4(),
                original_filename="x.jpg",
                stored_path=f"{category}/x.jpg",
                mime_type="image/jpeg",
                size=1,
                sha256=uuid.uuid4().hex,
                status=status,
                category=category,
                document_date=day,
                total_amount=Decimal(total),
                currency="EUR",
                tags=[],
            )
        )
        await session.commit()


@db_only
class TestInsights:
    async def test_spending_per_month_and_category(self, api_client, session_factory) -> None:
        await _add_file(session_factory, day=date(2026, 11, 3), total="40.00", category="bills/restaurant")
        await _add_file(session_factory, day=date(2026, 11, 20), total="10.50", category="receipts")
        await _add_file(session_factory, day=date(2026, 12, 2), total="25.00", category="bills/restaurant")
        await _add_file(session_factory, day=date(2026, 12, 5), total="99.00", category="bills", status=FileStatus.FAILED.value)

        data = (await api_client.get("/api/spending", params={"months": 3, "month": "2026-12"})).json()
        assert [(m["month"], m["total"]) for m in data["months"]] == [
            ("2026-10", 0.0),
            ("2026-11", 50.5),
            ("2026-12", 25.0),
        ]
        assert data["previous"]["by_category"] == [
            {"category": "bills", "total": 40.0, "count": 1},
            {"category": "receipts", "total": 10.5, "count": 1},
        ]
        only = (
            await api_client.get(
                "/api/spending", params={"months": 2, "month": "2026-12", "category": "bills"}
            )
        ).json()
        assert [m["total"] for m in only["months"]] == [40.0, 25.0]
        assert only["current"]["by_category"] == [{"category": "bills/restaurant", "total": 25.0, "count": 1}]

    async def test_briefing_is_written_once_a_day(self, api_client, session_factory, monkeypatch) -> None:
        import app.core.database as database

        monkeypatch.setattr(database, "async_session_factory", session_factory)
        monkeypatch.setattr(get_settings(), "caldav_url", "")
        calls: list[str] = []

        async def fake_completion(messages, *, model, response_format=None):
            calls.append(messages[-1]["content"])
            return "Goedemorgen! Rustige dag."

        monkeypatch.setattr(insights, "chat_completion", fake_completion)
        await _add_file(
            session_factory, day=insights.today_local() - timedelta(days=1), total="12.00", category="bills"
        )
        first = (await api_client.get("/api/briefing")).json()
        assert first["text"] == "Goedemorgen! Rustige dag."
        assert first["facts"]["spent_yesterday"]["total"] == 12.0
        assert (await api_client.get("/api/briefing")).json() == first
        assert len(calls) == 1
        await api_client.get("/api/briefing", params={"refresh": True})
        assert len(calls) == 2

    async def test_scheduler_tick_sends_reminders_and_briefing_once(
        self, session_factory, sent, monkeypatch
    ) -> None:
        settings = get_settings()
        monkeypatch.setattr(settings, "caldav_url", "https://x")
        monkeypatch.setattr(settings, "caldav_username", "u")
        monkeypatch.setattr(settings, "caldav_app_password", "p")
        now = datetime(2026, 12, 12, 9, 0, tzinfo=AMS)

        async def fake_todos(**kwargs):
            return [todo(due=date(2026, 12, 12))]

        async def fake_events(start, end):
            return [event(start=now + timedelta(minutes=30))]

        async def fake_briefing(factory, day, refresh=False):
            return {"text": "Busy day."}

        monkeypatch.setattr(planner, "list_todos", fake_todos)
        monkeypatch.setattr(planner, "list_events", fake_events)
        monkeypatch.setattr(insights, "build_briefing", fake_briefing)

        runner = scheduler.Scheduler(session_factory)
        assert await runner.tick(now) == 0  # no device registered yet
        async with session_factory() as session:
            session.add(PushDevice(endpoint="https://e/1", p256dh="p", auth="a", channels={}, failures=0))
            await session.commit()
        assert await runner.tick(now) == 3  # todo + event + briefing
        assert await runner.tick(now + timedelta(minutes=1)) == 0
        titles = [payload["title"] for _, payload in sent["pushes"]]
        assert titles == ["Huur betalen", "Tandarts", "Good morning — Saturday 12 December"]
