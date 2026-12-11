"""The tool-calling loop behind every chat answer.

One answer is up to ``AGENT_MAX_ROUNDS`` model rounds. Each round streams
from the LLM with the tool schemas attached:

- text deltas go straight to the app as OpenAI-style ``data:`` frames, so
  the answer appears while it is written;
- tool calls are collected; read-only tools run at once (the app sees an
  ``event: tool`` status line) and their results go back to the model for
  the next round;
- a tool that changes something (``confirm=True``) is never run here: it
  becomes a :class:`PendingAction`, the app gets an ``event: confirm``
  card, and the answer stops until the user confirms (see
  ``app.services.actions``).

The answer ends with ``event: sources`` (files and web pages the tools
used) and ``data: [DONE]``.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastapi import HTTPException

from app.api.routes import llm as llm_routes
from app.core.config import get_settings
from app.models.assistant import ActionStatus, PendingAction
from app.services import tools as tool_registry
from app.services.tools import ToolContext, ToolError

logger = logging.getLogger(__name__)

ONE_CHANGE_AT_A_TIME = (
    "Not done: only one change can wait for the user's confirmation at a time. "
    "Propose this one again after the user has answered the first."
)


def content_frame(text: str) -> bytes:
    payload = {"choices": [{"index": 0, "delta": {"content": text}}]}
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


def event(name: str, payload: dict[str, Any]) -> bytes:
    return f"event: {name}\ndata: {json.dumps(payload, default=str, ensure_ascii=False)}\n\n".encode()


DONE = b"data: [DONE]\n\n"


@dataclass
class ToolCall:
    id: str = ""
    name: str = ""
    arguments: str = ""

    def as_message(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": self.arguments or "{}"},
        }


@dataclass
class RoundOutput:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)


class StreamParser:
    """Splits an OpenAI-style SSE stream into text deltas and tool calls.

    Tool calls arrive in pieces (``index``, then the name, then the
    arguments a few characters at a time); they are stitched together per
    index. Frames may be split across network chunks.
    """

    def __init__(self) -> None:
        self._buffer = b""
        self._calls: dict[int, ToolCall] = {}
        self.text_parts: list[str] = []
        self.done = False
        #: The model's thinking (``reasoning_content``), for the status line.
        self.reasoning = ""

    def feed(self, chunk: bytes) -> list[str]:
        """Feed raw bytes; returns the text deltas completed by them."""
        self._buffer += chunk
        deltas: list[str] = []
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            deltas.extend(self._line(line))
        return deltas

    def close(self) -> list[str]:
        if self._buffer:
            line, self._buffer = self._buffer, b""
            return self._line(line)
        return []

    def _line(self, raw: bytes) -> list[str]:
        line = raw.decode("utf-8", errors="replace").strip()
        if not line.startswith("data:"):
            return []
        payload = line[5:].strip()
        if payload == "[DONE]":
            self.done = True
            return []
        try:
            choice = json.loads(payload)["choices"][0]
            delta = choice.get("delta") or choice.get("message") or {}
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            return []
        out: list[str] = []
        thought = delta.get("reasoning_content") or delta.get("reasoning")
        if isinstance(thought, str) and thought:
            self.reasoning += thought
        content = delta.get("content")
        if isinstance(content, str) and content:
            self.text_parts.append(content)
            out.append(content)
        for piece in delta.get("tool_calls") or []:
            if not isinstance(piece, dict):
                continue
            index = piece.get("index", len(self._calls))
            call = self._calls.setdefault(index, ToolCall())
            if piece.get("id"):
                call.id = piece["id"]
            function = piece.get("function") or {}
            if function.get("name"):
                call.name += function["name"]
            if function.get("arguments"):
                arguments = function["arguments"]
                call.arguments += (
                    arguments if isinstance(arguments, str) else json.dumps(arguments)
                )
        return out

    def output(self) -> RoundOutput:
        calls = [self._calls[i] for i in sorted(self._calls) if self._calls[i].name]
        for call in calls:
            if not call.id:
                call.id = f"call_{uuid.uuid4().hex[:12]}"
        return RoundOutput(text="".join(self.text_parts), tool_calls=calls)


#: Seconds between status-line updates while the model thinks.
STATUS_INTERVAL = 0.8


class StatusLine:
    """Turns the model's streamed thinking into one short, readable line:
    the last finished sentence, at most every ``interval`` seconds."""

    def __init__(self, interval: float | None = None, width: int = 110) -> None:
        self.interval = STATUS_INTERVAL if interval is None else interval
        self.width = width
        self._last = ""
        self._at = 0.0

    def update(self, reasoning: str) -> str | None:
        now = time.monotonic()
        if not reasoning or now - self._at < self.interval:
            return None
        line = latest_sentence(reasoning, self.width)
        if not line or line == self._last:
            return None
        self._last, self._at = line, now
        return line


def latest_sentence(text: str, width: int = 110) -> str:
    """The last complete sentence (or line) of ``text``, plain and short."""
    text = re.sub(r"[*`#>]+", "", text)
    # Only finished sentences: drop the one still being written.
    finished = re.split(r"(?<=[.!?:])\s+|\n+", text.strip())
    if len(finished) > 1 and not re.search(r"[.!?:]\s*$", text.strip()):
        finished = finished[:-1]
    for candidate in reversed(finished):
        candidate = " ".join(candidate.split())
        if len(candidate) >= 12:
            if len(candidate) > width:
                candidate = candidate[: width - 1].rsplit(" ", 1)[0] + "…"
            return candidate
    return ""


def parse_arguments(raw: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ToolError(f"The arguments are not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ToolError("The arguments must be a JSON object")
    return value


def tool_message(call: ToolCall, result: Any) -> dict[str, Any]:
    limit = get_settings().agent_tool_result_chars
    text = result if isinstance(result, str) else json.dumps(result, default=str, ensure_ascii=False)
    if len(text) > limit:
        text = text[:limit] + " …[truncated]"
    return {"role": "tool", "tool_call_id": call.id, "name": call.name, "content": text}


@dataclass
class TurnResult:
    """What an answer produced besides its text."""

    #: The change waiting for confirmation, when the answer stopped for one.
    action: PendingAction | None = None
    error: str | None = None


class Agent:
    """Runs one answer. Call :meth:`start` (may raise HTTP 502), then :meth:`stream`."""

    def __init__(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        ctx: ToolContext,
        question: str,
        use_tools: bool = True,
        turn_messages: list[dict[str, Any]] | None = None,
    ) -> None:
        self.model = model
        #: Everything sent to the model, growing with every round.
        self.messages = messages
        self.ctx = ctx
        self.question = question
        self.use_tools = use_tools
        #: Messages added during this answer (tool calls and results) —
        #: stored with a pending action so the answer can continue later.
        self.turn_messages: list[dict[str, Any]] = list(turn_messages or [])
        self.result = TurnResult()
        self._first: tuple[httpx.AsyncClient, httpx.Response] | None = None

    def _tools_for(self, round_index: int) -> list[dict] | None:
        if not self.use_tools or round_index >= get_settings().agent_max_rounds - 1:
            return None  # the last round must answer
        return tool_registry.schemas()

    async def start(self) -> None:
        """Open the first round now, so an unreachable LLM is an HTTP 502."""
        self._first = await llm_routes.open_upstream(self.model, self.messages, self._tools_for(0))

    async def stream(self) -> AsyncIterator[bytes]:
        settings = get_settings()
        try:
            for round_index in range(settings.agent_max_rounds):
                if round_index == 0 and self._first is not None:
                    client, upstream = self._first
                    self._first = None
                else:
                    try:
                        client, upstream = await llm_routes.open_upstream(
                            self.model, self.messages, self._tools_for(round_index)
                        )
                    except HTTPException as exc:
                        self.result.error = str(exc.detail)
                        yield content_frame(f"\n\n(Silva could not reach the model: {exc.detail})")
                        break

                parser = StreamParser()
                status = StatusLine()
                yield event("status", {"text": "Thinking…" if round_index == 0 else "Reading the results…"})
                try:
                    async for chunk in upstream.aiter_raw():
                        for delta in parser.feed(chunk):
                            yield content_frame(delta)
                        if not parser.text_parts and (line := status.update(parser.reasoning)):
                            yield event("status", {"text": line})
                    for delta in parser.close():
                        yield content_frame(delta)
                finally:
                    await upstream.aclose()
                    await client.aclose()

                output = parser.output()
                if not output.tool_calls:
                    break

                assistant = {
                    "role": "assistant",
                    "content": output.text,
                    "tool_calls": [call.as_message() for call in output.tool_calls],
                }
                self._add(assistant)
                paused = False
                async for frame in self._run_calls(output.tool_calls):
                    if frame is None:
                        paused = True
                    else:
                        yield frame
                if paused:
                    break

            if self.ctx.state.sources:
                yield event("sources", {"sources": self.ctx.state.sources})
            yield DONE
        finally:
            if self._first is not None:  # stream() never ran its first round
                client, upstream = self._first
                await upstream.aclose()
                await client.aclose()

    def _add(self, message: dict[str, Any]) -> None:
        self.messages.append(message)
        self.turn_messages.append(message)

    async def _run_calls(self, calls: list[ToolCall]) -> AsyncIterator[bytes | None]:
        """Run (or hold for confirmation) the calls of one round.

        Yields SSE frames; yields ``None`` once when a change now waits for
        the user, after the remaining calls got their results.
        """
        pending: tuple[ToolCall, dict[str, Any]] | None = None
        for call in calls:
            tool = tool_registry.get(call.name)
            if tool is None:
                self._add(tool_message(call, f"Error: there is no tool named {call.name!r}."))
                continue
            try:
                args = parse_arguments(call.arguments)
            except ToolError as exc:
                self._add(tool_message(call, f"Error: {exc}"))
                continue

            confirm = tool.needs_confirmation()
            if confirm and pending is not None:
                self._add(tool_message(call, ONE_CHANGE_AT_A_TIME))
                continue
            if tool.prepare is not None:
                # Checks the call (e.g. an unknown todo list goes back to
                # the model, which asks the user) before anything happens.
                try:
                    args = await tool.prepare(self.ctx, args)
                except ToolError as exc:
                    self._add(tool_message(call, f"Error: {exc}"))
                    continue
            if confirm:
                pending = (call, args)
                continue

            yield event("tool", {"name": tool.name, "label": tool.label, "status": "running"})
            try:
                result = await tool.run(self.ctx, args)
                status = "done"
            except ToolError as exc:
                result, status = f"Error: {exc}", "error"
            except Exception as exc:  # noqa: BLE001 — report, don't crash the answer
                logger.exception("Tool %s failed", tool.name)
                result, status = f"Error: the tool failed ({type(exc).__name__})", "error"
            logger.info("Tool %s → %s", tool.name, status)
            self._add(tool_message(call, result))
            yield event("tool", {"name": tool.name, "label": tool.label, "status": status})

        if pending is not None:
            call, args = pending
            tool = tool_registry.get(call.name)
            assert tool is not None
            action = await self._hold(call, args, tool.describe(args))
            yield event(
                "confirm",
                {
                    "action_id": str(action.id),
                    "tool": action.tool,
                    "summary": action.summary,
                    "args": action.args,
                },
            )
            yield None

    async def _hold(self, call: ToolCall, args: dict[str, Any], summary: str) -> PendingAction:
        action = PendingAction(
            id=uuid.uuid4(),
            tool=call.name,
            args=args,
            summary=summary,
            status=ActionStatus.PENDING.value,
            chat_id=self.ctx.chat_id,
            tool_call_id=call.id,
            turn_messages=self.turn_messages,
            question=self.question,
            model=self.model,
        )
        async with self.ctx.session_factory() as session:
            session.add(action)
            await session.commit()
        logger.info("Action %s (%s) waits for confirmation", action.id, action.tool)
        self.result.action = action
        return action
