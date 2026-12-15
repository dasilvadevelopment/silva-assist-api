"""Saved chats: CRUD, replies, summaries of long chats and recall across chats.

The LLM server is replaced by a scripted stream (``open_upstream``) and a
scripted ``chat_completion`` (summaries); the embedder is a tiny topic
embedder, so recall is predictable. DB tests use ``silva_test``.
"""

from __future__ import annotations

import asyncio
import json
import math

import pytest
from sqlalchemy import select

import app.core.database as database
from app.api.routes import chats as chats_route
from app.api.routes import llm as llm_routes
from app.core.config import get_settings
from app.models.chats import Chat, ChatMessage
from app.models.files import EMBEDDING_DIMENSION
from app.services import chats as chat_service
from app.services import embeddings, push
from tests.test_db_ingest import _db_reachable, api_client, session_factory  # noqa: F401

db_only = pytest.mark.skipif(not _db_reachable(), reason="PostgreSQL not reachable")

TOPICS = ["insurance", "pizza", "holiday"]


def _vector(text: str) -> list[float]:
    """One dimension per topic word; unrelated text gets its own direction."""
    vector = [0.0] * EMBEDDING_DIMENSION
    lowered = text.lower()
    hits = [i for i, topic in enumerate(TOPICS) if topic in lowered]
    for i in hits or [len(TOPICS)]:
        vector[i] = 1.0
    norm = math.sqrt(sum(x * x for x in vector))
    return [x / norm for x in vector]


class TopicEmbedder:
    def embed_passages(self, texts):
        return [_vector(t) for t in texts]

    def embed_query(self, text):
        return _vector(text)


class FakeStream:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def aiter_raw(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        pass


def sse(*parts: str) -> list[bytes]:
    frames = [
        ("data: " + json.dumps({"choices": [{"delta": {"content": p}}]}) + "\n\n").encode()
        for p in parts
    ]
    return [*frames, b"data: [DONE]\n\n"]


@pytest.fixture
def llm(monkeypatch, session_factory):
    """Scripted answers; records the messages each reply sent to the model."""
    state = {"answers": [], "sent": [], "summaries": []}

    async def fake_open(model, messages, tools=None):
        state["sent"].append([dict(m) for m in messages])
        answer = state["answers"].pop(0) if state["answers"] else "OK."
        return FakeStream([]), FakeStream(sse(*answer.split("|")))

    async def fake_completion(messages, *, model, response_format=None):
        state["summaries"].append(messages[-1]["content"])
        return "SUMMARY: the user talked about their bike."

    monkeypatch.setattr(llm_routes, "open_upstream", fake_open)
    monkeypatch.setattr(chat_service, "chat_completion", fake_completion)
    monkeypatch.setattr(embeddings, "_embedder", TopicEmbedder())
    monkeypatch.setattr(database, "async_session_factory", session_factory)
    return state


async def _drain() -> None:
    """Wait for the background save/embed tasks of finished replies."""
    while chats_route._background:
        # A stopped answer's task ends cancelled; that's expected.
        await asyncio.gather(*list(chats_route._background), return_exceptions=True)


async def _reply(client, chat_id: str, text: str, **extra) -> str:
    response = await client.post(
        f"/api/chats/{chat_id}/reply", json={"model": "qwen4", "content": text, **extra}
    )
    assert response.status_code == 200, response.text
    await _drain()
    return response.text


async def _new_chat(client) -> str:
    response = await client.post("/api/chats", json={})
    assert response.status_code == 201
    return response.json()["id"]


# --- unit ---------------------------------------------------------------------


class TestHelpers:
    def test_title_from_first_line_cut_at_a_word(self) -> None:
        assert chat_service.title_from("  Hoi Silva\nmore text") == "Hoi Silva"
        long = "Can you help me compare the insurance offers from three companies for my car"
        title = chat_service.title_from(long)
        assert title.endswith("…") and len(title) <= chat_service.TITLE_CHARS + 1
        assert chat_service.title_from("   ") == "New chat"

    def test_delta_collector_handles_split_frames(self) -> None:
        collector = chat_service.DeltaCollector()
        data = b"".join(sse("Hel", "lo ", "wereld"))
        for i in range(0, len(data), 7):  # arbitrary chunk boundaries
            collector.feed(data[i : i + 7])
        collector.close()
        assert collector.text == "Hello wereld"

    def test_split_for_summary_keeps_recent_and_whole_turns(self) -> None:
        messages = [
            ChatMessage(id=i, role="user" if i % 2 == 0 else "assistant", content="x" * 100)
            for i in range(10)
        ]
        fold, keep = chat_service.split_for_summary(messages, budget=450, keep_recent=4)
        assert [m.id for m in keep] == [6, 7, 8, 9]
        assert keep[0].role == "user"  # starts with a question
        assert len(fold) + len(keep) == 10
        assert chat_service.split_for_summary(messages, budget=5000, keep_recent=4)[0] == []

    def test_system_prompt_has_the_date(self) -> None:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        prompt = chat_service.system_prompt(
            datetime(2026, 12, 9, 14, 5, tzinfo=ZoneInfo("Europe/Amsterdam"))
        )
        assert "Wednesday 09 December 2026" in prompt and "14:05" in prompt
        assert "Europe/Amsterdam" in prompt


# --- API -------------------------------------------------------------------------


@db_only
class TestChats:
    async def test_reply_saves_both_messages_and_titles_the_chat(self, api_client, llm) -> None:
        llm["answers"] = ["Hallo! |Hoe gaat het?"]
        chat_id = await _new_chat(api_client)
        body = await _reply(api_client, chat_id, "Hoi Silva, hoe gaat het?")
        first_event = body.split("\n\n")[0]
        assert first_event.startswith("event: chat")
        assert json.loads(first_event.split("data: ", 1)[1])["title"] == "Hoi Silva, hoe gaat het?"
        assert "Hoe gaat het?" in body

        chat = (await api_client.get(f"/api/chats/{chat_id}")).json()
        assert chat["title"] == "Hoi Silva, hoe gaat het?"
        assert chat["model"] == "qwen4"
        assert [(m["role"], m["content"]) for m in chat["messages"]] == [
            ("user", "Hoi Silva, hoe gaat het?"),
            ("assistant", "Hallo! Hoe gaat het?"),
        ]
        assert chat["messages"][1]["meta"] is None  # the embedded turn text stays internal

        # The model saw the system prompt and the question.
        sent = llm["sent"][0]
        assert sent[0]["role"] == "system" and "You are Silva" in sent[0]["content"]
        assert sent[-1] == {"role": "user", "content": "Hoi Silva, hoe gaat het?"}

    async def test_follow_up_sends_the_history(self, api_client, llm) -> None:
        llm["answers"] = ["Fiets.", "Blauw."]
        chat_id = await _new_chat(api_client)
        await _reply(api_client, chat_id, "Wat heb ik gekocht?")
        await _reply(api_client, chat_id, "Welke kleur?")
        sent = [m for m in llm["sent"][1] if m["role"] != "system"]
        assert [m["content"] for m in sent] == ["Wat heb ik gekocht?", "Fiets.", "Welke kleur?"]

    async def test_list_search_rename_delete(self, api_client, llm, session_factory) -> None:
        llm["answers"] = ["About pizza.", "About insurance."]
        first = await _new_chat(api_client)
        await _reply(api_client, first, "Best pizza in Delft?")
        second = await _new_chat(api_client)
        await _reply(api_client, second, "Is my insurance cancelled?")

        listed = (await api_client.get("/api/chats")).json()
        assert [c["id"] for c in listed] == [second, first]  # most recent first
        assert listed[0]["preview"] == "About insurance." and listed[0]["message_count"] == 2

        found = (await api_client.get("/api/chats", params={"q": "pizza"})).json()
        assert [c["id"] for c in found] == [first]

        renamed = await api_client.patch(f"/api/chats/{first}", json={"title": "Pizza"})
        assert renamed.json()["title"] == "Pizza"

        assert (await api_client.delete(f"/api/chats/{first}")).status_code == 204
        assert (await api_client.get(f"/api/chats/{first}")).status_code == 404
        async with session_factory() as session:
            left = (await session.execute(select(ChatMessage.chat_id))).scalars().all()
        assert {str(c) for c in left} == {second}

    async def test_unknown_chat_is_404(self, api_client, llm) -> None:
        missing = "00000000-0000-0000-0000-000000000000"
        assert (await api_client.get(f"/api/chats/{missing}")).status_code == 404
        response = await api_client.post(
            f"/api/chats/{missing}/reply", json={"model": "qwen4", "content": "hi"}
        )
        assert response.status_code == 404

    async def test_uploads_are_shown_but_not_sent_to_the_model(self, api_client, llm) -> None:
        chat_id = await _new_chat(api_client)
        response = await api_client.post(
            f"/api/chats/{chat_id}/uploads",
            json={"note": "work dinner", "files": ["bon.jpg"]},
        )
        assert response.status_code == 201
        assert response.json()["kind"] == "upload"
        await _reply(api_client, chat_id, "Thanks!")

        chat = (await api_client.get(f"/api/chats/{chat_id}")).json()
        assert chat["title"] == "work dinner"
        assert chat["messages"][0]["meta"]["files"] == ["bon.jpg"]
        assert all("work dinner" not in m["content"] for m in llm["sent"][0])

    async def test_long_chats_fold_into_a_summary(
        self, api_client, llm, monkeypatch, session_factory
    ) -> None:
        monkeypatch.setattr(get_settings(), "chat_context_chars", 120)
        monkeypatch.setattr(get_settings(), "chat_keep_recent", 2)
        llm["answers"] = ["A" * 50, "B" * 50, "C" * 50]
        chat_id = await _new_chat(api_client)
        await _reply(api_client, chat_id, "first question " + "x" * 40)
        await _reply(api_client, chat_id, "second question " + "y" * 40)
        await _reply(api_client, chat_id, "third question")

        assert llm["summaries"], "the summary model was not called"
        assert "first question" in llm["summaries"][0]
        sent = llm["sent"][-1]
        assert any("SUMMARY: the user talked about their bike." in m["content"] for m in sent)
        assert not any("first question" in m["content"] for m in sent if m["role"] == "user")
        async with session_factory() as session:
            chat = await session.get(Chat, __import__("uuid").UUID(chat_id))
            assert chat.summary.startswith("SUMMARY") and chat.summarized_upto is not None

    async def test_recall_from_an_earlier_chat(self, api_client, llm) -> None:
        llm["answers"] = ["Your insurance renews on 1 March with Centraal Beheer.", "Noted."]
        earlier = await _new_chat(api_client)
        await _reply(api_client, earlier, "When does my car insurance renew?")

        later = await _new_chat(api_client)
        body = await _reply(api_client, later, "Remind me about the insurance again?")
        assert "event: recall" in body
        recall_system = [m["content"] for m in llm["sent"][-1] if m["role"] == "system"]
        joined = "\n".join(recall_system)
        assert "Excerpts from earlier chats" in joined
        assert 'chat "When does my car insurance renew?"' in joined
        assert "Centraal Beheer" in joined

        chat = (await api_client.get(f"/api/chats/{later}")).json()
        assert chat["messages"][1]["meta"]["recalled"][0]["chat_id"] == earlier

    async def test_unrelated_chats_are_not_recalled(self, api_client, llm) -> None:
        earlier = await _new_chat(api_client)
        await _reply(api_client, earlier, "When does my car insurance renew?")
        later = await _new_chat(api_client)
        body = await _reply(api_client, later, "Best pizza nearby?")
        assert "event: recall" not in body
        assert not any("Excerpts from earlier" in m["content"] for m in llm["sent"][-1])

    async def test_the_same_chat_is_not_recalled_into_itself(self, api_client, llm) -> None:
        chat_id = await _new_chat(api_client)
        await _reply(api_client, chat_id, "My insurance number is 123.")
        body = await _reply(api_client, chat_id, "What was my insurance number?")
        assert "event: recall" not in body


# --- server-side answers and the queue ---------------------------------------------


@pytest.fixture
def pushes(monkeypatch):
    sent: list = []

    async def fake_notify(factory, notification, *, force=False):
        sent.append(notification)
        return 1

    monkeypatch.setattr(push, "notify", fake_notify)
    return sent


class _Gate:
    """A first answer that stops halfway until released."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    def stream(self):
        gate = self

        class SlowStream:
            async def aiter_raw(self):
                yield sse("Half ")[0]
                gate.started.set()
                await gate.release.wait()
                yield sse("klaar.")[0]
                yield b"data: [DONE]\n\n"

            async def aclose(self) -> None:
                pass

        return SlowStream()


def _gated(monkeypatch, answers: list[str]) -> tuple[_Gate, list[str]]:
    gate = _Gate()
    asked: list[str] = []

    async def fake_open(model, messages, tools=None):
        asked.append(messages[-1]["content"])
        if len(asked) == 1:
            return FakeStream([]), gate.stream()
        return FakeStream([]), FakeStream(sse(answers.pop(0) if answers else "OK."))

    monkeypatch.setattr(llm_routes, "open_upstream", fake_open)
    return gate, asked


async def _send(client, chat_id: str, text: str) -> dict:
    response = await client.post(
        f"/api/chats/{chat_id}/messages", json={"model": "qwen4", "content": text}
    )
    assert response.status_code == 201, response.text
    return response.json()


def _conversation(chat: dict) -> list[tuple[str, str]]:
    return [(m["role"], m["content"]) for m in chat["messages"]]


@db_only
class TestServerSideAnswers:
    async def test_queued_messages_are_answered_in_order_with_nobody_watching(
        self, api_client, llm, pushes
    ) -> None:
        llm["answers"] = ["Eerste.", "Tweede."]
        chat_id = await _new_chat(api_client)
        await _send(api_client, chat_id, "een")
        await _send(api_client, chat_id, "twee")
        await _drain()

        chat = (await api_client.get(f"/api/chats/{chat_id}")).json()
        assert _conversation(chat) == [
            ("user", "een"),
            ("assistant", "Eerste."),
            ("user", "twee"),
            ("assistant", "Tweede."),
        ]
        assert chat["queued"] == [] and chat["answering"] is False
        # The second answer saw the first one, in order.
        assert [m["content"] for m in llm["sent"][1][-3:]] == ["een", "Eerste.", "twee"]
        # Nobody was following: each finished answer is pushed.
        assert [n.channel for n in pushes] == ["Chat", "Chat"]
        assert pushes[0].url.startswith(f"silva://chat?id={chat_id}&n=") and pushes[0].body == "Eerste."

    async def test_stop_the_running_answer_and_remove_a_queued_message(
        self, api_client, llm, pushes, monkeypatch
    ) -> None:
        gate, asked = _gated(monkeypatch, ["Derde."])
        chat_id = await _new_chat(api_client)
        await _send(api_client, chat_id, "een")
        await asyncio.wait_for(gate.started.wait(), 5)
        two = await _send(api_client, chat_id, "twee")
        await _send(api_client, chat_id, "drie")

        chat = (await api_client.get(f"/api/chats/{chat_id}")).json()
        assert chat["answering"] is True and chat["paused"] is False
        assert [q["content"] for q in chat["queued"]] == ["twee", "drie"]
        assert (await api_client.delete(f"/api/chats/{chat_id}/queue/{two['id']}")).status_code == 204
        assert (await api_client.delete(f"/api/chats/{chat_id}/queue/{two['id']}")).status_code == 404

        assert (await api_client.post(f"/api/chats/{chat_id}/stop")).json() == {"stopped": True}
        await _drain()
        chat = (await api_client.get(f"/api/chats/{chat_id}")).json()
        assert _conversation(chat) == [
            ("user", "een"),
            ("assistant", "Half "),
            ("user", "drie"),
            ("assistant", "Derde."),
        ]
        assert chat["messages"][1]["meta"]["stopped"] is True
        assert asked == ["een", "drie"]
        # A stopped answer is not announced; the one after it is.
        assert [n.body for n in pushes] == ["Derde."]
        assert (await api_client.post(f"/api/chats/{chat_id}/stop")).json() == {"stopped": False}

    async def test_events_replay_the_running_answer_then_follow_the_queue(
        self, api_client, llm, pushes, monkeypatch
    ) -> None:
        gate, _ = _gated(monkeypatch, ["Tweede."])
        chat_id = await _new_chat(api_client)
        await _send(api_client, chat_id, "een")
        await asyncio.wait_for(gate.started.wait(), 5)
        await _send(api_client, chat_id, "twee")

        # The app (re)attaches halfway through the first answer.
        follow = asyncio.create_task(api_client.get(f"/api/chats/{chat_id}/events"))
        await asyncio.sleep(0.2)
        gate.release.set()
        body = (await asyncio.wait_for(follow, 10)).text
        await _drain()

        names = [frame.split("\n")[0] for frame in body.split("\n\n") if frame.startswith("event:")]
        assert [n for n in names if n in ("event: run", "event: run_end", "event: idle")] == [
            "event: run",
            "event: run_end",
            "event: run",
            "event: run_end",
            "event: idle",
        ]
        texts = [
            json.loads(line[6:])["choices"][0]["delta"]["content"]
            for line in body.split("\n")
            if line.startswith("data: {\"choices\"")
        ]
        assert texts == ["Half ", "klaar.", "Tweede."]
        assert "[DONE]" not in body
        # Someone was watching both answers: no pushes.
        assert pushes == []

    async def test_events_on_an_idle_chat_end_right_away(self, api_client, llm) -> None:
        chat_id = await _new_chat(api_client)
        body = (await api_client.get(f"/api/chats/{chat_id}/events")).text
        assert body.startswith("event: idle")
