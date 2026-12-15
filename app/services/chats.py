"""Saved chats: building the model's context, summarising, recall, saving.

For every reply the model gets, in this order:

1. a system prompt (who Silva is, today's date in ``TIMEZONE``);
2. the chat's running summary, when older messages were folded into it;
3. excerpts of related turns from *other* chats ("recall"), found by
   embedding similarity — only when they are similar enough;
4. the chat's remaining messages verbatim (uploads excluded).

Long chats stay within ``CHAT_CONTEXT_CHARS``: the oldest messages beyond
the newest ``CHAT_KEEP_RECENT`` are folded into the summary by the LLM.
After a reply, the whole turn (question + answer) is embedded so later
chats can recall it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.llm import LLMUpstreamError, chat_completion
from app.models.chats import Chat, ChatMessage
from app.services import embeddings, memory

logger = logging.getLogger(__name__)

TITLE_CHARS = 60
#: A recalled turn is cut to this many characters.
RECALL_SNIPPET_CHARS = 700
#: Text embedded per turn (the e5 model reads ~512 tokens anyway).
TURN_EMBED_CHARS = 1800

SYSTEM_PROMPT = """\
You are Silva, a personal assistant. Answer in the language the user \
writes in (Dutch or English), concisely and helpfully.
Today is {today}; the time is {time} ({timezone}). Resolve relative dates \
("Friday", "tomorrow", "next week") against today.

You have tools:
- search_files / get_file_stats: the user's own uploaded documents \
(bills, receipts, invoices, letters, notes) and totals over them. Use them \
whenever an answer may be in their files; mention which file you used.
- list_folders / list_folder_files / move_files / delete_files / \
delete_folder: the user's folders; moving files to another folder, \
deleting files or a whole folder. There is no catch-all "other" folder: \
when it's unclear where something belongs, ask the user.
- web_search / fetch_page: current or public information. Cite the URLs.
- Todos and calendar (list/add/update/complete/delete) when available. \
Todos can be in several lists (list_todo_lists); when the user names a \
list that doesn't exist, ask before creating it (create_todo_list).
- remember / forget / list_memories: lasting facts about the user.
- Food (find_food, log_food, food_day, saved meals, water, weigh-ins, \
targets): when the user says what they ate, find_food (with the store \
when they name one: store products differ), then log_food with the \
amount. Not found for that store: web_search the store's site \
(ah.nl, jumbo.com …), fetch_page the product and save_food with source \
'web' and the URL; if the site has no values, ask for a photo of the \
label. Never invent nutrition values; generic foods (an apple, rice) \
may come from Open Food Facts without a store. After logging, give the \
day's kcal and protein left in one line.
- Training (log_sets, workout_today, start_workout, workout templates, \
exercise_stats, personal_records): pass sets in the user's own gym \
notation to log_sets ("rdl 40x6 rir 2"). Unknown exercise: ask whether \
to add it (create_exercise), never substitute another. A working set \
without RIR: ask for the RIR, then update_set. New workout without an \
energy rating: ask how energized they feel (1–5). Mention PRs from the \
tool result. Weights are kg. Workout templates ("these 5 exercises are \
my squat day") rotate in order, no weekdays. Before save_template, \
show the planned sets×reps @RIR you picked and save only once the user \
agrees. A changed plan becomes a new version; the old ones stay \
(template_history shows what changed).
- Watch data (body_days, workout_energy): sleep, steps, heart rate and \
calories from the user's Garmin (via Health Connect).
- Mail (search_mail, recent_mail, read_mail, mail_overview, mail_senders, \
set_mail_sender): all mailboxes are downloaded into Silva (two Gmail, \
one Proton), organized per sender category. Search before saying \
something isn't in the mail; mention which mailbox and date. Silva \
never deletes, moves or sends mail.
Adding and changing things (todos, events, lists, memories, moving \
files, food and training logs) happens right away: say briefly what \
you did, from the tool \
result. Deleting is never done right away: the user sees a confirmation \
card. After proposing a deletion, say in one short sentence what you \
proposed; never claim it is done until a tool result says so.\
"""

SUMMARY_PROMPT = """\
You keep a running summary of a conversation between a user and their \
assistant Silva, so it can continue the conversation later without the \
full text. Update the summary with the new messages. Keep every fact, \
decision, name, date, number and open question; drop small talk. Write \
compact notes in the language of the conversation, at most ~250 words. \
Return only the summary.\
"""


def now_local() -> datetime:
    return datetime.now(ZoneInfo(get_settings().timezone))


def system_prompt(now: datetime | None = None) -> str:
    now = now or now_local()
    return SYSTEM_PROMPT.format(
        today=now.strftime("%A %d %B %Y"),
        time=now.strftime("%H:%M"),
        timezone=get_settings().timezone,
    )


def title_from(text: str) -> str:
    """A chat title from its first message: the first line, cut at a word."""
    line = " ".join(text.strip().split("\n", 1)[0].split())
    if len(line) <= TITLE_CHARS:
        return line or "New chat"
    cut = line[:TITLE_CHARS].rsplit(" ", 1)[0]
    return (cut or line[:TITLE_CHARS]) + "…"


def turn_text(question: str, answer: str) -> str:
    return f"User: {question.strip()}\nSilva: {answer.strip()}"[:TURN_EMBED_CHARS]


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------


@dataclass
class Recalled:
    chat_id: uuid.UUID
    chat_title: str
    created_at: datetime
    text: str
    score: float


#: Message kinds the model reads: the conversation itself and the proposed
#: changes (as "[Proposed change — confirmed and done] Add todo: …").
MODEL_KINDS = ("text", "action")


def conversation(
    messages: list[ChatMessage],
    summarized_upto: int | None,
    exclude_ids: Collection[int] = (),
) -> list[ChatMessage]:
    """The messages still sent verbatim: text and actions after the summary."""
    return [
        m
        for m in messages
        if m.kind in MODEL_KINDS
        and m.id not in exclude_ids
        and (summarized_upto is None or m.id > summarized_upto)
    ]


def split_for_summary(
    messages: list[ChatMessage], budget: int, keep_recent: int
) -> tuple[list[ChatMessage], list[ChatMessage]]:
    """(to fold into the summary, to keep) when ``messages`` exceed ``budget`` chars.

    Always keeps at least the newest ``keep_recent``; folds the oldest ones
    until the kept part fits (or only ``keep_recent`` remain).
    """
    total = sum(len(m.content) for m in messages)
    if total <= budget or len(messages) <= keep_recent:
        return [], messages
    fold_count = 0
    while total > budget and len(messages) - fold_count > keep_recent:
        total -= len(messages[fold_count].content)
        fold_count += 1
    # Never split a question from its answer: fold whole turns.
    if fold_count < len(messages) and messages[fold_count].role == "assistant":
        fold_count += 1
    return messages[:fold_count], messages[fold_count:]


async def update_summary(
    previous: str | None, messages: list[ChatMessage], model: str
) -> str:
    transcript = "\n".join(
        f"{'User' if m.role == 'user' else 'Silva'}: {m.content.strip()}" for m in messages
    )
    user = (
        f"Current summary:\n{previous or '(none yet)'}\n\nNew messages:\n{transcript}"
    )
    return (
        await chat_completion(
            [{"role": "system", "content": SUMMARY_PROMPT}, {"role": "user", "content": user}],
            model=model,
        )
    ).strip()


async def recall(
    session: AsyncSession, chat_id: uuid.UUID, text: str
) -> list[Recalled]:
    """Turns from other chats similar to ``text`` (best first)."""
    settings = get_settings()
    if settings.chat_recall_limit <= 0 or not text.strip():
        return []
    try:
        vector = await asyncio.to_thread(embeddings.get_embedder().embed_query, text)
    except embeddings.EmbeddingError as exc:
        logger.warning("Chat recall skipped: %s", exc)
        return []

    distance = ChatMessage.embedding.cosine_distance(vector)
    rows = (
        await session.execute(
            select(ChatMessage, Chat.title, (1 - distance).label("score"))
            .join(Chat, Chat.id == ChatMessage.chat_id)
            .where(ChatMessage.chat_id != chat_id, ChatMessage.embedding.is_not(None))
            .order_by(distance)
            .limit(settings.chat_recall_limit)
        )
    ).all()
    found = [
        Recalled(
            chat_id=message.chat_id,
            chat_title=title,
            created_at=message.created_at,
            text=(message.meta or {}).get("turn") or message.content,
            score=float(score),
        )
        for message, title, score in rows
        if score >= settings.chat_recall_min_score
    ]
    if found:
        logger.info(
            "Chat recall: %d turn(s), scores %s",
            len(found),
            ", ".join(f"{r.score:.2f}" for r in found),
        )
    return found


def recall_block(recalled: list[Recalled]) -> str:
    tz = ZoneInfo(get_settings().timezone)
    lines = [
        "Excerpts from earlier chats with this user that may be relevant. Use "
        "them only if they help; say so when you rely on them."
    ]
    for item in recalled:
        when = item.created_at.astimezone(tz).strftime("%d %b %Y")
        snippet = item.text[:RECALL_SNIPPET_CHARS]
        lines.append(f'\n[{when}, chat "{item.chat_title}"]\n{snippet}')
    return "\n".join(lines)


async def build_context(
    session: AsyncSession, chat: Chat, model: str, exclude_ids: Collection[int] = ()
) -> tuple[list[dict], list[Recalled]]:
    """Messages for the model (the new user message is already saved).

    Folds old messages into the summary first when the chat is too long.
    ``exclude_ids`` leaves messages out (the card of an action whose
    answer is being continued).
    """
    settings = get_settings()
    history = conversation(chat.messages, chat.summarized_upto, exclude_ids)
    to_fold, keep = split_for_summary(
        history, settings.chat_context_chars, settings.chat_keep_recent
    )
    if to_fold:
        try:
            chat.summary = await update_summary(chat.summary, to_fold, model)
            chat.summarized_upto = to_fold[-1].id
            await session.commit()
            logger.info("Chat %s: folded %d message(s) into the summary", chat.id, len(to_fold))
            history = keep
        except LLMUpstreamError as exc:
            # Could not summarise: send what fits instead of failing.
            logger.warning("Chat %s: summary failed (%s); trimming instead", chat.id, exc)
            history = keep

    latest = next((m.content for m in reversed(history) if m.role == "user"), "")
    recalled = await recall(session, chat.id, latest)

    messages: list[dict] = [{"role": "system", "content": system_prompt()}]
    remembered = memory.prompt_block(await memory.relevant(session, latest))
    if remembered:
        messages.append({"role": "system", "content": remembered})
    if chat.summary:
        messages.append(
            {
                "role": "system",
                "content": f"Summary of the earlier part of this conversation:\n{chat.summary}",
            }
        )
    if recalled:
        messages.append({"role": "system", "content": recall_block(recalled)})
    messages.extend({"role": m.role, "content": m.content} for m in history)
    return messages, recalled


# ---------------------------------------------------------------------------
# Streaming capture and saving
# ---------------------------------------------------------------------------


class DeltaCollector:
    """Collects the assistant's text from OpenAI-style SSE bytes."""

    def __init__(self) -> None:
        self._buffer = b""
        self.parts: list[str] = []

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            self._line(line)

    def close(self) -> None:
        if self._buffer:
            self._line(self._buffer)
            self._buffer = b""

    def _line(self, line: bytes) -> None:
        text = line.decode("utf-8", errors="replace").strip()
        if not text.startswith("data:"):
            return
        payload = text[5:].strip()
        if payload == "[DONE]":
            return
        try:
            delta = json.loads(payload)["choices"][0]["delta"].get("content")
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            return
        if isinstance(delta, str):
            self.parts.append(delta)

    @property
    def text(self) -> str:
        return "".join(self.parts)


async def save_reply(
    session_factory: async_sessionmaker[AsyncSession],
    chat_id: uuid.UUID,
    question: str,
    answer: str,
    meta: dict | None,
    *,
    stopped: bool,
    action_id: uuid.UUID | None = None,
) -> int | None:
    """Store the assistant's answer (also a partial one) and embed the turn.

    When the answer stopped for a change that needs confirmation, its card
    is stored right after the text as an ``action`` message.
    """
    from app.models.assistant import PendingAction
    from app.services import actions

    message_id: int | None = None
    turn = turn_text(question, answer)
    async with session_factory() as session:
        if answer.strip():
            message = ChatMessage(
                chat_id=chat_id,
                role="assistant",
                kind="text",
                content=answer,
                meta={**(meta or {}), "turn": turn, **({"stopped": True} if stopped else {})},
            )
            session.add(message)
            await session.flush()
            message_id = message.id
        if action_id is not None:
            action = await session.get(PendingAction, action_id)
            if action is not None:
                card = ChatMessage(
                    chat_id=chat_id,
                    role="assistant",
                    kind="action",
                    content=actions.message_content(action),
                    meta=actions.action_meta(action),
                )
                session.add(card)
                await session.flush()
                action.message_id = card.id
        chat = await session.get(Chat, chat_id)
        if chat is not None:
            chat.updated_at = now_local()
        await session.commit()

    if message_id is None:
        return None
    try:
        vector = await asyncio.to_thread(embeddings.get_embedder().embed_passages, [turn])
    except embeddings.EmbeddingError as exc:
        logger.warning("Chat turn not embedded (recall will skip it): %s", exc)
        return message_id
    async with session_factory() as session:
        stored = await session.get(ChatMessage, message_id)
        if stored is not None:
            stored.embedding = vector[0]
            await session.commit()
    return message_id
