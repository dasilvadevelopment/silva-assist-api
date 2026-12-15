"""Tool calling, confirmations, personal memory and web tools.

The LLM is a scripted stream: each model *round* is either a text answer
or a list of tool calls (sent in small pieces, as llama.cpp streams them).
DB tests use ``silva_test``.
"""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
from sqlalchemy import select

import app.core.database as database
from app.api.routes import llm as llm_routes
from app.models.assistant import ActionStatus, Memory, PendingAction
from app.models.chats import ChatMessage
from app.services import agent, chats as chat_service, embeddings, memory, push, web
from app.core.config import get_settings
from app.services.tools import ToolError
from tests.test_chats import TopicEmbedder, _drain, _new_chat
from tests.test_db_ingest import _db_reachable, api_client, session_factory  # noqa: F401

db_only = pytest.mark.skipif(not _db_reachable(), reason="PostgreSQL not reachable")


class FakeStream:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def aiter_raw(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        pass


def text_round(text: str) -> list[bytes]:
    frames = [
        ("data: " + json.dumps({"choices": [{"delta": {"content": part}}]}) + "\n\n").encode()
        for part in text.split("|")
    ]
    return [*frames, b"data: [DONE]\n\n"]


def tool_round(*calls: tuple[str, dict], text: str = "") -> list[bytes]:
    """Tool calls streamed like llama.cpp does: name first, arguments in pieces."""
    frames: list[bytes] = []
    if text:
        frames.append(
            ("data: " + json.dumps({"choices": [{"delta": {"content": text}}]}) + "\n\n").encode()
        )
    for index, (name, args) in enumerate(calls):
        head = {"index": index, "id": f"call_{index}", "function": {"name": name, "arguments": ""}}
        frames.append(
            ("data: " + json.dumps({"choices": [{"delta": {"tool_calls": [head]}}]}) + "\n\n").encode()
        )
        raw = json.dumps(args)
        for start in range(0, len(raw), 5):
            piece = {"index": index, "function": {"arguments": raw[start : start + 5]}}
            frames.append(
                ("data: " + json.dumps({"choices": [{"delta": {"tool_calls": [piece]}}]}) + "\n\n").encode()
            )
    frames.append(
        ("data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}) + "\n\n").encode()
    )
    return [*frames, b"data: [DONE]\n\n"]


@pytest.fixture
def model(monkeypatch, session_factory):
    """Scripted model rounds; records what each round was sent."""
    state: dict = {"rounds": [], "sent": [], "tools": []}

    async def fake_open(model_name, messages, tools=None):
        state["sent"].append(json.loads(json.dumps(messages, default=str)))
        state["tools"].append([t["function"]["name"] for t in tools or []])
        chunks = state["rounds"].pop(0) if state["rounds"] else text_round("OK.")
        return FakeStream([]), FakeStream(chunks)

    async def fake_completion(messages, *, model, response_format=None):
        return "summary"

    monkeypatch.setattr(llm_routes, "open_upstream", fake_open)
    monkeypatch.setattr(chat_service, "chat_completion", fake_completion)
    monkeypatch.setattr(embeddings, "_embedder", TopicEmbedder())
    monkeypatch.setattr(database, "async_session_factory", session_factory)
    # These tests exercise the confirmation flow with ordinary changes too;
    # the default (only deletes are confirmed) is tested separately.
    monkeypatch.setattr(get_settings(), "confirm_only_deletes", False)
    return state


def events(body: str) -> list[tuple[str, dict | str]]:
    out = []
    for frame in body.split("\n\n"):
        if not frame.strip():
            continue
        name = "message"
        data = ""
        for line in frame.split("\n"):
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data = line[5:].strip()
        try:
            out.append((name, json.loads(data)))
        except ValueError:
            out.append((name, data))
    return out


def answer_text(body: str) -> str:
    return "".join(
        payload["choices"][0]["delta"].get("content") or ""
        for name, payload in events(body)
        if name == "message" and isinstance(payload, dict)
    )


async def _reply(client, chat_id: str, text: str) -> str:
    response = await client.post(
        f"/api/chats/{chat_id}/reply", json={"model": "qwen4", "content": text}
    )
    assert response.status_code == 200, response.text
    await _drain()
    return response.text


# --- unit -------------------------------------------------------------------------


class TestStreamParser:
    def test_stitches_tool_calls_split_across_chunks(self) -> None:
        data = b"".join(tool_round(("remember", {"fact": "Mijn auto heeft APK in maart"}), text="Ok"))
        parser = agent.StreamParser()
        texts: list[str] = []
        for i in range(0, len(data), 3):  # arbitrary network chunks
            texts.extend(parser.feed(data[i : i + 3]))
        texts.extend(parser.close())
        output = parser.output()
        assert "".join(texts) == "Ok"
        assert [(c.name, json.loads(c.arguments)) for c in output.tool_calls] == [
            ("remember", {"fact": "Mijn auto heeft APK in maart"})
        ]
        assert output.tool_calls[0].id == "call_0"

    def test_plain_text_has_no_tool_calls(self) -> None:
        parser = agent.StreamParser()
        for chunk in text_round("Hal|lo"):
            parser.feed(chunk)
        assert parser.output().text == "Hallo" and parser.output().tool_calls == []

    def test_bad_arguments_are_reported(self) -> None:
        with pytest.raises(ToolError):
            agent.parse_arguments("{not json")
        assert agent.parse_arguments("") == {}


class TestWebHelpers:
    def test_html_to_text_skips_scripts_and_navigation(self) -> None:
        title, text = web.html_to_text(
            "<html><head><title> Openingstijden </title><script>var x=1</script></head>"
            "<body><nav>Menu</nav><h1>Bakkerij</h1><p>Open  ma-za</p><p>9:00 - 17:00</p>"
            "<footer>cookies</footer></body></html>"
        )
        assert title == "Openingstijden"
        assert text == "Bakkerij\nOpen ma-za\n9:00 - 17:00"
        assert "var x" not in text and "Menu" not in text and "cookies" not in text

    async def test_searxng_results_are_trimmed(self, monkeypatch) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.params["format"] == "json"
            assert request.url.params["q"] == "weer Texel"
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"title": f"Result {i}", "url": f"https://e.example/{i}", "content": "x"}
                        for i in range(9)
                    ]
                },
            )

        real = httpx.AsyncClient
        monkeypatch.setattr(
            web.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
        )
        results = await web.searxng_search("weer Texel", 5)
        assert len(results) == 5 and results[0] == {
            "title": "Result 0",
            "url": "https://e.example/0",
            "snippet": "x",
        }

    async def test_searxng_without_json_output_explains_the_fix(self, monkeypatch) -> None:
        real = httpx.AsyncClient
        monkeypatch.setattr(
            web.httpx,
            "AsyncClient",
            lambda **kw: real(transport=httpx.MockTransport(lambda r: httpx.Response(403)), **kw),
        )
        with pytest.raises(ToolError, match="formats"):
            await web.searxng_search("x", 5)

    async def test_fetch_only_http(self) -> None:
        with pytest.raises(ToolError):
            await web.fetch_text("file:///etc/passwd")


# --- chat flow ----------------------------------------------------------------------


@db_only
class TestToolCalling:
    async def test_read_only_tool_runs_and_answer_continues(self, api_client, model) -> None:
        model["rounds"] = [
            tool_round(("list_memories", {})),
            text_round("Ik weet nog |niets over je."),
        ]
        chat_id = await _new_chat(api_client)
        body = await _reply(api_client, chat_id, "Wat weet je over mij?")

        names = [name for name, _ in events(body)]
        assert names.count("tool") == 2  # running + done
        assert answer_text(body) == "Ik weet nog niets over je."
        # Round 2 got the tool call and its result.
        second = model["sent"][1]
        assert second[-2]["tool_calls"][0]["function"]["name"] == "list_memories"
        assert second[-1]["role"] == "tool" and json.loads(second[-1]["content"]) == {"memories": []}
        assert "search_files" in model["tools"][0] and "web_search" in model["tools"][0]

        chat = (await api_client.get(f"/api/chats/{chat_id}")).json()
        assert [m["content"] for m in chat["messages"]] == [
            "Wat weet je over mij?",
            "Ik weet nog niets over je.",
        ]

    async def test_status_line_from_thinking(self, api_client, model, monkeypatch) -> None:
        from app.services import agent

        monkeypatch.setattr(agent, "STATUS_INTERVAL", 0)
        thinking = [
            ("data: " + json.dumps({"choices": [{"delta": {"reasoning_content": part}}]}) + "\n\n").encode()
            for part in ["The user asks about **memories**. ", "I should call list_memories first. Then"]
        ]
        model["rounds"] = [
            [*thinking, *tool_round(("list_memories", {}))],
            text_round("Niets."),
        ]
        chat_id = await _new_chat(api_client)
        body = await _reply(api_client, chat_id, "Wat weet je?")
        statuses = [payload["text"] for name, payload in events(body) if name == "status"]
        assert statuses[0] == "Thinking…"
        assert "I should call list_memories first." in statuses
        assert statuses[-1] == "Reading the results…"
        assert answer_text(body) == "Niets."  # thinking never ends up in the answer

    async def test_queue_waits_for_the_confirmation_then_goes_on(
        self, api_client, model, monkeypatch
    ) -> None:
        async def no_push(*args, **kwargs):
            return 0

        monkeypatch.setattr(push, "notify", no_push)
        model["rounds"] = [
            tool_round(("remember", {"fact": "Kevin's car MOT is in March"}), text="Ik onthoud het. "),
        ]
        chat_id = await _new_chat(api_client)
        body = await _reply(api_client, chat_id, "Onthoud dat mijn APK in maart is")
        action_id = [p for n, p in events(body) if n == "confirm"][0]["action_id"]

        # Sent while the change waits: it waits too.
        queued = await api_client.post(
            f"/api/chats/{chat_id}/messages", json={"model": "qwen4", "content": "En verder?"}
        )
        assert queued.status_code == 201
        await _drain()
        chat = (await api_client.get(f"/api/chats/{chat_id}")).json()
        assert chat["paused"] is True and [q["content"] for q in chat["queued"]] == ["En verder?"]
        assert chat["messages"][-1]["kind"] == "action"

        # Confirming continues that answer, then the queue goes on.
        model["rounds"] = [text_round("Genoteerd!"), text_round("Verder niets.")]
        await api_client.post(f"/api/actions/{action_id}/confirm", json={})
        await _drain()
        chat = (await api_client.get(f"/api/chats/{chat_id}")).json()
        assert chat["queued"] == [] and chat["paused"] is False
        assert [m["content"] for m in chat["messages"][-3:]] == [
            "Genoteerd!",
            "En verder?",
            "Verder niets.",
        ]

    async def test_change_waits_for_confirmation_then_continues(
        self, api_client, model, session_factory
    ) -> None:
        model["rounds"] = [
            tool_round(("remember", {"fact": "Kevin's car MOT is in March"}), text="Ik onthoud het. "),
        ]
        chat_id = await _new_chat(api_client)
        body = await _reply(api_client, chat_id, "Onthoud dat mijn APK in maart is")

        confirm = [p for n, p in events(body) if n == "confirm"]
        assert len(confirm) == 1 and confirm[0]["summary"] == "Remember: Kevin's car MOT is in March"
        assert len(model["sent"]) == 1  # stopped: nothing ran yet
        async with session_factory() as session:
            assert (await session.execute(select(Memory))).scalars().all() == []

        chat = (await api_client.get(f"/api/chats/{chat_id}")).json()
        card = chat["messages"][-1]
        assert card["kind"] == "action"
        assert card["meta"]["action"]["status"] == "pending"
        action_id = confirm[0]["action_id"]
        assert card["meta"]["action"]["id"] == action_id

        # Confirming continues the answer on the server right away.
        model["rounds"] = [text_round("Genoteerd!")]
        confirmed = await api_client.post(f"/api/actions/{action_id}/confirm", json={})
        assert confirmed.status_code == 200 and confirmed.json()["status"] == "done"
        again = await api_client.post(f"/api/actions/{action_id}/confirm", json={})
        assert again.status_code == 409

        # /continue follows that answer (it doesn't run it a second time).
        continued = await api_client.post(
            f"/api/chats/{chat_id}/continue", json={"action_id": action_id}
        )
        assert continued.status_code == 200
        await _drain()
        assert answer_text(continued.text) == "Genoteerd!"
        sent = model["sent"][-1]
        assert sent[-2]["tool_calls"][0]["function"]["name"] == "remember"
        assert sent[-1]["role"] == "tool" and "remembered" in sent[-1]["content"]
        # The card itself is not sent twice.
        assert not any("[Proposed change" in str(m.get("content")) for m in sent)

        async with session_factory() as session:
            memories = (await session.execute(select(Memory))).scalars().all()
            assert [m.content for m in memories] == ["Kevin's car MOT is in March"]
            assert str(memories[0].source_chat_id) == chat_id
        chat = (await api_client.get(f"/api/chats/{chat_id}")).json()
        assert chat["messages"][2]["meta"]["action"]["status"] == "done"
        assert chat["messages"][-1]["content"] == "Genoteerd!"

        # Next chat: the memory is in the system prompt.
        model["rounds"] = [text_round("In maart.")]
        other = await _new_chat(api_client)
        await _reply(api_client, other, "Wanneer is mijn APK?")
        system = "\n".join(m["content"] for m in model["sent"][-1] if m["role"] == "system")
        assert "Kevin's car MOT is in March" in system

    async def test_edit_and_cancel(self, api_client, model, session_factory) -> None:
        model["rounds"] = [tool_round(("remember", {"fact": "Likes tea"}))]
        chat_id = await _new_chat(api_client)
        body = await _reply(api_client, chat_id, "Onthoud dat ik thee lekker vind")
        action_id = [p for n, p in events(body) if n == "confirm"][0]["action_id"]
        # Confirming continues the answer on the server: let that finish.
        model["rounds"] = [text_round("Genoteerd!")]
        edited = await api_client.post(
            f"/api/actions/{action_id}/confirm", json={"args": {"fact": "Likes green tea"}}
        )
        assert edited.json()["summary"] == "Remember: Likes green tea"
        await api_client.post(f"/api/chats/{chat_id}/continue", json={"action_id": action_id})
        async with session_factory() as session:
            assert [m.content for m in (await session.execute(select(Memory))).scalars()] == [
                "Likes green tea"
            ]

        model["rounds"] = [tool_round(("remember", {"fact": "Hates coffee"}))]
        body = await _reply(api_client, chat_id, "En onthoud dat ik koffie vies vind")
        action_id = [p for n, p in events(body) if n == "confirm"][0]["action_id"]
        cancelled = await api_client.post(f"/api/actions/{action_id}/cancel")
        assert cancelled.json()["status"] == "cancelled"
        async with session_factory() as session:
            assert len((await session.execute(select(Memory))).scalars().all()) == 1
            card = (
                await session.execute(
                    select(ChatMessage).where(ChatMessage.kind == "action").order_by(ChatMessage.id)
                )
            ).scalars().all()[-1]
            assert card.content.startswith("[Proposed change — cancelled by the user]")

        # The model sees the cancelled card in the next turn's history.
        model["rounds"] = [text_round("Ok.")]
        await _reply(api_client, chat_id, "Laat maar")
        assert any(
            "cancelled by the user" in str(m.get("content")) for m in model["sent"][-1]
        )

    async def test_only_one_change_waits_at_a_time(self, api_client, model, session_factory) -> None:
        model["rounds"] = [
            tool_round(("remember", {"fact": "A"}), ("remember", {"fact": "B"})),
        ]
        chat_id = await _new_chat(api_client)
        body = await _reply(api_client, chat_id, "Onthoud A en B")
        assert len([1 for n, _ in events(body) if n == "confirm"]) == 1
        async with session_factory() as session:
            action = (await session.execute(select(PendingAction))).scalar_one()
        turn = action.turn_messages
        assert turn[-1]["content"] == agent.ONE_CHANGE_AT_A_TIME
        assert action.status == ActionStatus.PENDING.value

    async def test_unknown_tool_and_bad_arguments_go_back_to_the_model(
        self, api_client, model
    ) -> None:
        model["rounds"] = [
            [
                *tool_round(("does_not_exist", {}))[:-1],
                b"data: [DONE]\n\n",
            ],
            text_round("Sorry."),
        ]
        chat_id = await _new_chat(api_client)
        body = await _reply(api_client, chat_id, "Doe iets")
        assert answer_text(body) == "Sorry."
        assert "no tool named" in model["sent"][1][-1]["content"]

    async def test_last_round_gets_no_tools(self, api_client, model, monkeypatch) -> None:
        from app.core.config import get_settings

        monkeypatch.setattr(get_settings(), "agent_max_rounds", 2)
        model["rounds"] = [tool_round(("list_memories", {})), text_round("Klaar.")]
        chat_id = await _new_chat(api_client)
        await _reply(api_client, chat_id, "Hoi")
        assert model["tools"][0] and model["tools"][1] == []

    async def test_web_sources_are_sent_and_saved(self, api_client, model, monkeypatch) -> None:
        async def fake_search(query, limit):
            return [{"title": "KNMI", "url": "https://knmi.nl/x", "snippet": "regen"}]

        monkeypatch.setattr(web, "searxng_search", fake_search)
        model["rounds"] = [tool_round(("web_search", {"query": "weer"})), text_round("Regen [KNMI].")]
        chat_id = await _new_chat(api_client)
        body = await _reply(api_client, chat_id, "Wordt het regen?")
        sources = [p for n, p in events(body) if n == "sources"][0]["sources"]
        assert sources == [{"type": "web", "title": "KNMI", "url": "https://knmi.nl/x"}]
        chat = (await api_client.get(f"/api/chats/{chat_id}")).json()
        assert chat["messages"][-1]["meta"]["sources"] == sources


@db_only
class TestMemoryApi:
    async def test_add_list_delete(self, api_client, model) -> None:
        created = await api_client.post("/api/memories", json={"content": "  Woont in  Den Haag "})
        assert created.status_code == 201 and created.json()["content"] == "Woont in Den Haag"
        listed = (await api_client.get("/api/memories")).json()
        assert [m["content"] for m in listed] == ["Woont in Den Haag"]
        memory_id = listed[0]["id"]
        assert (await api_client.delete(f"/api/memories/{memory_id}")).status_code == 204
        assert (await api_client.delete(f"/api/memories/{memory_id}")).status_code == 404

    async def test_many_memories_are_picked_by_similarity(
        self, model, session_factory, monkeypatch
    ) -> None:
        from app.core.config import get_settings

        monkeypatch.setattr(get_settings(), "memory_prompt_all", 2)
        monkeypatch.setattr(get_settings(), "memory_prompt_top", 1)
        async with session_factory() as session:
            for fact in ["Loves pizza margherita", "Car insurance at Centraal Beheer", "Holiday in May"]:
                await memory.add_memory(session, fact)
            picked = await memory.relevant(session, "Which insurance do I have?")
        assert [m.content for m in picked] == ["Car insurance at Centraal Beheer"]

    async def test_list_pending_actions(self, api_client, model) -> None:
        model["rounds"] = [tool_round(("remember", {"fact": "X"}))]
        chat_id = await _new_chat(api_client)
        await _reply(api_client, chat_id, "Onthoud X")
        pending = (await api_client.get("/api/actions")).json()
        assert [a["summary"] for a in pending] == ["Remember: X"]
        assert (await api_client.get("/api/actions", params={"suggestions_only": True})).json() == []
        missing = uuid.uuid4()
        assert (await api_client.post(f"/api/actions/{missing}/cancel")).status_code == 409


@db_only
class TestOnlyDeletesAreConfirmed:
    async def test_adding_runs_right_away_and_deleting_waits(
        self, api_client, model, session_factory, monkeypatch
    ) -> None:
        monkeypatch.setattr(get_settings(), "confirm_only_deletes", True)
        model["rounds"] = [
            tool_round(("remember", {"fact": "Kevin drinks his coffee black"})),
            text_round("Onthouden."),
        ]
        chat_id = await _new_chat(api_client)
        body = await _reply(api_client, chat_id, "Onthoud dat ik mijn koffie zwart drink")
        assert not [p for n, p in events(body) if n == "confirm"]
        assert answer_text(body) == "Onthouden."
        async with session_factory() as session:
            memories = (await session.execute(select(Memory))).scalars().all()
        assert [m.content for m in memories] == ["Kevin drinks his coffee black"]

        model["rounds"] = [tool_round(("forget", {"memory_id": memories[0].id}))]
        body = await _reply(api_client, chat_id, "Vergeet dat weer")
        confirm = [p for n, p in events(body) if n == "confirm"]
        assert len(confirm) == 1 and confirm[0]["tool"] == "forget"
        async with session_factory() as session:
            assert len((await session.execute(select(Memory))).scalars().all()) == 1
