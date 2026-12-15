"""Chat answers run on the server, not inside the app's request.

A message sent to a chat goes into its queue (``chat_queue``). One loop
per chat answers the queue in order — the oldest first, a message marked
``first`` (a voice message that interrupted) before the rest. An answer
keeps running when the app disconnects (the phone locked, the app was
closed); the app follows it live by reattaching, and when nobody was
watching when it finished, a push notification says it's ready.

An answer that paused for a confirmation blocks the queue until the user
confirms or cancels: then the answer continues (server-side, also when
the app is gone) and after it the queue goes on. Only one answer runs per
chat, and the frames of the running answer are kept so a client that
attaches late gets the whole answer so far.

State lives in memory (one API process); queued messages survive a
restart in the database and are picked up again at startup.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core import database
from app.core.config import get_settings
from app.models.assistant import ActionStatus, PendingAction
from app.models.chats import Chat, ChatMessage, QueuedMessage
from app.services import actions as actions_service
from app.services import agent
from app.services import chats as chat_service
from app.services import push
from app.services.tools import ToolContext

logger = logging.getLogger(__name__)

#: Every task this module starts (kept referenced; tests wait for them).
background: set[asyncio.Task[Any]] = set()

#: How long a follower waits for something to happen before a keep-alive.
KEEPALIVE_SECONDS = 15.0


def _event(name: str, payload: dict[str, Any]) -> bytes:
    return f"event: {name}\ndata: {json.dumps(payload, default=str)}\n\n".encode()


def _spawn(coro: Any) -> asyncio.Task[Any]:
    task = asyncio.create_task(coro)
    background.add(task)
    task.add_done_callback(background.discard)
    return task


class Run:
    """One answer: its SSE frames so far, and whoever follows it live."""

    def __init__(self, key: str) -> None:
        self.key = key
        self.frames: list[bytes] = []
        self.started = False
        self.finished = False
        self.user_message_id: int | None = None
        self.message_id: int | None = None
        self.stopped = False
        self._listeners: set[asyncio.Queue[bytes | None]] = set()
        self._started = asyncio.Event()
        self._done = asyncio.Event()

    @property
    def watched(self) -> bool:
        return bool(self._listeners)

    def start(self) -> None:
        self.started = True
        self._started.set()

    def emit(self, frame: bytes) -> None:
        self.frames.append(frame)
        for listener in self._listeners:
            listener.put_nowait(frame)

    def finish(self) -> None:
        self.finished = True
        self._started.set()
        self._done.set()
        for listener in self._listeners:
            listener.put_nowait(None)

    async def wait_started(self) -> None:
        await self._started.wait()

    async def follow(self) -> AsyncIterator[bytes]:
        """Everything so far, then live until the answer ends."""
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        backlog = list(self.frames)
        done = self.finished
        if not done:
            self._listeners.add(queue)
        try:
            for frame in backlog:
                yield frame
            if done:
                return
            while True:
                try:
                    frame = await asyncio.wait_for(queue.get(), KEEPALIVE_SECONDS)
                except TimeoutError:
                    yield b": keep-alive\n\n"
                    continue
                if frame is None:
                    return
                yield frame
        finally:
            self._listeners.discard(queue)


@dataclass
class _ChatState:
    run: Run | None = None
    #: The task answering the current job (cancelled by stop()).
    job: asyncio.Task[Any] | None = None
    loop: asyncio.Task[Any] | None = None
    #: Actions answered by the user whose answer still has to continue.
    continuations: list[uuid.UUID] = field(default_factory=list)
    #: Runs created before their job starts (a /reply waiting its turn).
    waiting: dict[str, Run] = field(default_factory=dict)
    #: Finished continuations, so a late /continue replays instead of rerunning.
    continued: dict[str, Run] = field(default_factory=dict)
    changed: asyncio.Event = field(default_factory=asyncio.Event)

    def pulse(self) -> None:
        """Wake everyone waiting for the next run (or the end)."""
        previous, self.changed = self.changed, asyncio.Event()
        previous.set()

    def run_for(self, key: str) -> Run:
        if self.run is not None and self.run.key == key:
            return self.run
        return self.waiting.setdefault(key, Run(key))


_chats: dict[uuid.UUID, _ChatState] = {}


def _state(chat_id: uuid.UUID) -> _ChatState:
    return _chats.setdefault(chat_id, _ChatState())


def is_answering(chat_id: uuid.UUID) -> bool:
    state = _chats.get(chat_id)
    return bool(state and state.run is not None and not state.run.finished)


def queued_key(queued_id: int) -> str:
    return f"queued:{queued_id}"


def action_key(action_id: uuid.UUID) -> str:
    return f"action:{action_id}"


# --- queueing ----------------------------------------------------------------


async def enqueue(
    chat_id: uuid.UUID,
    *,
    content: str,
    model: str,
    use_files: bool = False,
    filters: dict[str, Any] | None = None,
    interrupt: bool = False,
) -> QueuedMessage:
    """Queue a message; ``interrupt`` stops the running answer and puts
    this message first (voice)."""
    async with database.async_session_factory() as session:
        if await session.get(Chat, chat_id) is None:
            raise HTTPException(status_code=404, detail="Chat not found")
        queued = QueuedMessage(
            chat_id=chat_id,
            content=content,
            model=model,
            use_files=use_files,
            filters=filters,
            first=interrupt,
        )
        session.add(queued)
        await session.commit()
        await session.refresh(queued)
    if interrupt:
        stop(chat_id)
    kick(chat_id)
    return queued


async def remove_queued(chat_id: uuid.UUID, queued_id: int) -> bool:
    """Take a message out of the queue (False when it's already answered)."""
    async with database.async_session_factory() as session:
        queued = await session.get(QueuedMessage, queued_id)
        if queued is None or queued.chat_id != chat_id:
            return False
        await session.delete(queued)
        await session.commit()
    state = _state(chat_id)
    run = state.waiting.pop(queued_key(queued_id), None)
    if run is not None:
        run.finish()
    return True


def request_continue(chat_id: uuid.UUID, action_id: uuid.UUID) -> Run:
    """Continue the answer that paused for this (now answered) action.

    Idempotent: confirming queues the continuation, and the app's
    /continue then just follows it.
    """
    state = _state(chat_id)
    key = action_key(action_id)
    if state.run is not None and state.run.key == key:
        return state.run
    if key in state.continued:
        return state.continued[key]
    run = state.waiting.get(key)
    if run is not None and run.finished:
        return run
    if action_id not in state.continuations:
        state.continuations.append(action_id)
    run = state.run_for(key)
    kick(chat_id)
    return run


def stop(chat_id: uuid.UUID) -> bool:
    """Stop the running answer (it's saved as far as it got); the queue
    goes on with the next message."""
    state = _chats.get(chat_id)
    if state is None or state.job is None or state.job.done():
        return False
    state.job.cancel()
    return True


def forget(chat_id: uuid.UUID) -> None:
    """The chat was deleted: stop everything for it."""
    state = _chats.pop(chat_id, None)
    if state is None:
        return
    for task in (state.job, state.loop):
        if task is not None and not task.done():
            task.cancel()
    for run in state.waiting.values():
        run.finish()
    if state.run is not None:
        state.run.finish()
    state.pulse()


def kick(chat_id: uuid.UUID) -> None:
    """Make sure the chat's loop is running."""
    state = _state(chat_id)
    if state.loop is None or state.loop.done():
        state.loop = _spawn(_loop(chat_id))


async def recover() -> None:
    """At startup: answer what was still queued."""
    async with database.async_session_factory() as session:
        chat_ids = set(
            (await session.execute(select(QueuedMessage.chat_id).distinct())).scalars()
        )
    for chat_id in chat_ids:
        kick(chat_id)
    if chat_ids:
        logger.info("Resuming the queue of %d chat(s)", len(chat_ids))


# --- the loop --------------------------------------------------------------------


async def _paused(chat_id: uuid.UUID) -> bool:
    """Whether an answer in this chat waits for a confirmation."""
    async with database.async_session_factory() as session:
        return (
            await session.execute(
                select(PendingAction.id)
                .where(
                    PendingAction.chat_id == chat_id,
                    PendingAction.status == ActionStatus.PENDING.value,
                )
                .limit(1)
            )
        ).first() is not None


async def _next_queued(chat_id: uuid.UUID, *, only_first: bool) -> int | None:
    async with database.async_session_factory() as session:
        stmt = (
            select(QueuedMessage.id)
            .where(QueuedMessage.chat_id == chat_id)
            .order_by(QueuedMessage.first.desc(), QueuedMessage.id)
            .limit(1)
        )
        if only_first:
            stmt = stmt.where(QueuedMessage.first.is_(True))
        return (await session.execute(stmt)).scalar_one_or_none()


async def _loop(chat_id: uuid.UUID) -> None:
    state = _state(chat_id)
    try:
        while _chats.get(chat_id) is state:
            if state.continuations:
                action_id = state.continuations.pop(0)
                key, job = action_key(action_id), _continue(chat_id, action_id)
            else:
                # A paused answer holds the queue, except for a message
                # that interrupted (voice).
                queued_id = await _next_queued(chat_id, only_first=await _paused(chat_id))
                if queued_id is None:
                    break
                key, job = queued_key(queued_id), _answer(chat_id, queued_id)

            run = state.waiting.pop(key, None) or Run(key)
            state.run = run
            state.pulse()
            state.job = _spawn(_guarded(run, job))
            await asyncio.wait({state.job})
            state.job = None
            run.finish()
            if key.startswith("action:"):
                state.continued[key] = run
            state.pulse()
    finally:
        if _chats.get(chat_id) is state:
            state.run = None
            state.pulse()


async def _guarded(run: Run, job: Any) -> None:
    try:
        await job
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — one failed answer must not stop the queue
        logger.exception("Answer %s failed", run.key)
        run.emit(_event("error", {"detail": str(exc) or type(exc).__name__}))


async def _load_chat(session: Any, chat_id: uuid.UUID) -> Chat | None:
    return (
        await session.execute(
            select(Chat)
            .where(Chat.id == chat_id)
            .options(selectinload(Chat.messages))
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def _answer(chat_id: uuid.UUID, queued_id: int) -> None:
    """Turn the queued message into a chat message and answer it."""
    from app.api.routes import llm as llm_routes
    from app.schemas.files import FileFilter

    run = _state(chat_id).run
    assert run is not None
    async with database.async_session_factory() as session:
        queued = await session.get(QueuedMessage, queued_id)
        chat = await session.get(Chat, chat_id)
        if queued is None or chat is None:
            return
        question = queued.content
        model = queued.model
        user_message = ChatMessage(chat_id=chat_id, role="user", kind="text", content=question)
        session.add(user_message)
        if chat.title == "New chat":
            chat.title = chat_service.title_from(question)
        chat.model = model
        chat.updated_at = chat_service.now_local()
        use_files, filters = queued.use_files, queued.filters
        await session.delete(queued)
        await session.commit()
        run.user_message_id = user_message.id
        run.start()
        run.emit(
            _event(
                "chat",
                {"chat_id": str(chat_id), "title": chat.title, "user_message_id": user_message.id},
            )
        )

        chat = await _load_chat(session, chat_id)
        assert chat is not None
        messages, recalled = await chat_service.build_context(session, chat, model)
        ctx = ToolContext(session_factory=database.async_session_factory, chat_id=chat_id)
        if use_files:
            filter_model = FileFilter(**filters) if filters else None
            for source in await llm_routes.prepare_rag(model, filter_model, messages, session):
                ctx.state.add_source({"type": "file", **source})

    meta: dict[str, Any] = {}
    if recalled:
        run.emit(
            _event(
                "recall",
                {
                    "recalled": [
                        {
                            "chat_id": str(r.chat_id),
                            "chat_title": r.chat_title,
                            "date": r.created_at.date().isoformat(),
                        }
                        for r in recalled
                    ]
                },
            )
        )
        meta["recalled"] = [{"chat_id": str(r.chat_id), "chat_title": r.chat_title} for r in recalled]
    runner = agent.Agent(model=model, messages=messages, ctx=ctx, question=question)
    await _stream(run, chat_id, runner, question, meta)


async def _continue(chat_id: uuid.UUID, action_id: uuid.UUID) -> None:
    """Continue the answer that paused for this action."""
    run = _state(chat_id).run
    assert run is not None
    async with database.async_session_factory() as session:
        action = await session.get(PendingAction, action_id)
        chat = await _load_chat(session, chat_id)
        if action is None or chat is None or action.status == ActionStatus.PENDING.value:
            return
        run.start()
        run.emit(_event("chat", {"chat_id": str(chat_id), "title": chat.title}))
        model = action.model or chat.model or get_settings().llm_default_model
        exclude = [action.message_id] if action.message_id is not None else []
        messages, _ = await chat_service.build_context(session, chat, model, exclude_ids=exclude)
        turn = [*(action.turn_messages or []), actions_service.result_message(action)]
        messages.extend(turn)
        question = action.question or ""

    ctx = ToolContext(session_factory=database.async_session_factory, chat_id=chat_id)
    runner = agent.Agent(
        model=model, messages=messages, ctx=ctx, question=question, turn_messages=turn
    )
    await _stream(run, chat_id, runner, question, {})


async def _stream(
    run: Run, chat_id: uuid.UUID, runner: agent.Agent, question: str, meta: dict[str, Any]
) -> None:
    """Run the agent into ``run`` and save the answer (also when stopped)."""
    collector = chat_service.DeltaCollector()
    finished = False
    try:
        try:
            await runner.start()
        except HTTPException as exc:
            run.emit(_event("error", {"detail": f"Silva could not reach the model: {exc.detail}"}))
            return
        async for chunk in runner.stream():
            collector.feed(chunk)
            run.emit(chunk)
        finished = True
    finally:
        collector.close()
        run.stopped = not finished
        sources = runner.ctx.state.sources
        saved_meta = {**meta, **({"sources": sources} if sources else {})}
        action = runner.result.action
        # Shielded: a stop must not lose the answer so far.
        save = _spawn(
            _save_and_notify(
                run,
                chat_id,
                question,
                collector.text,
                saved_meta or None,
                stopped=not finished,
                action_id=action.id if action is not None else None,
            )
        )
        await asyncio.shield(save)


async def _save_and_notify(
    run: Run,
    chat_id: uuid.UUID,
    question: str,
    answer: str,
    meta: dict[str, Any] | None,
    *,
    stopped: bool,
    action_id: uuid.UUID | None,
) -> None:
    run.message_id = await chat_service.save_reply(
        database.async_session_factory,
        chat_id,
        question,
        answer,
        meta,
        stopped=stopped,
        action_id=action_id,
    )
    if stopped or run.watched or not (answer.strip() or action_id):
        return
    # Nobody was watching when it finished (phone locked, app closed).
    async with database.async_session_factory() as session:
        chat = await session.get(Chat, chat_id)
        title = chat.title if chat is not None else "Silva"
    body = " ".join(answer.split())
    if action_id is not None:
        body = (body + " " if body else "") + "Waiting for your confirmation."
    try:
        await push.notify(
            database.async_session_factory,
            push.Notification(
                key=f"chat:{chat_id}:{run.message_id or action_id}",
                title=title,
                body=body[:240] + ("…" if len(body) > 240 else ""),
                channel="Chat",
                # n: a new link each time, so tapping it reopens the chat.
                url=f"silva://chat?id={chat_id}&n={run.message_id or action_id}",
            ),
        )
    except Exception:  # noqa: BLE001 — the answer is saved; the push is a bonus
        logger.exception("Could not send the 'answer ready' notification")


# --- following -------------------------------------------------------------------


async def follow_chat(chat_id: uuid.UUID) -> AsyncIterator[bytes]:
    """SSE for the app: every answer of this chat from now until the queue
    is empty — the running one from its start — each between ``run`` and
    ``run_end`` events, then ``idle``."""
    state = _state(chat_id)
    # An answer that already ended is in the chat the app just loaded.
    seen: set[int] = {id(state.run)} if state.run is not None and state.run.finished else set()
    while True:
        run = state.run
        if run is not None and id(run) not in seen:
            seen.add(id(run))
            await run.wait_started()
            yield _event("run", {"key": run.key, "user_message_id": run.user_message_id})
            async for frame in run.follow():
                if frame != agent.DONE:
                    yield frame
            yield _event(
                "run_end",
                {
                    "key": run.key,
                    "user_message_id": run.user_message_id,
                    "message_id": run.message_id,
                    "stopped": run.stopped,
                },
            )
            continue
        if state.loop is None or state.loop.done():
            yield _event("idle", {})
            return
        waiter = state.changed
        try:
            await asyncio.wait_for(waiter.wait(), KEEPALIVE_SECONDS)
        except TimeoutError:
            yield b": keep-alive\n\n"


async def follow_run(run: Run) -> AsyncIterator[bytes]:
    """SSE for one answer (/reply, /continue): waits for its turn."""
    while not run.started and not run.finished:
        try:
            await asyncio.wait_for(run.wait_started(), KEEPALIVE_SECONDS)
        except TimeoutError:
            yield b": keep-alive\n\n"
    async for frame in run.follow():
        yield frame
