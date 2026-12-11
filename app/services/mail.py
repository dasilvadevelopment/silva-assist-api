"""Mail: download every mailbox once, keep up with new mail, organize it
per sender, make it searchable, file document attachments and notify
about important new mail.

One round (every MAIL_SYNC_MINUTES, see ``MailSyncer``), per mailbox:

1. New mail (UIDs above the newest one downloaded), then a batch of the
   backlog (below the oldest one) until everything is in. Each message is
   stored as .eml under MAIL_DIR and parsed into ``mail_messages``.
2. Senders without a category get one from the model, a batch at a time
   (senders of new mail first). Their mail follows the sender.
3. New mail from an important sender → push notification.
4. Document attachments (PDFs, scans) of mail from document-ish senders
   go through the same pipeline as uploads (asking when a folder is
   unclear).
5. Messages without an embedding get one (for search and questions).

Nothing on the server is ever changed: no deleting, moving or marking.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.core.llm import LLMUpstreamError, chat_completion
from app.models.files import File, FileStatus
from app.models.mail import (
    DOCUMENT_CATEGORIES,
    IMPORTANT_CATEGORIES,
    MAIL_CATEGORIES,
    MailAccount,
    MailMessage,
    MailSender,
)
from app.services import mailbox, push
from app.services.push import Notification
from app.services.tools import Tool, ToolContext, ToolError, obj, register

logger = logging.getLogger(__name__)

#: Model calls for sender categories per round (25 senders each).
CATEGORIZE_CALLS_PER_ROUND = 4
CATEGORIZE_BATCH = 25
#: Attachments filed per round (the ingest queue does the heavy work).
ATTACHMENTS_PER_ROUND = 20
EMBED_PER_ROUND = 512
EMBED_BATCH = 32
#: Mail older than this is never notified (e.g. after a long outage).
NOTIFY_MAX_AGE = timedelta(days=2)
#: IMAP FETCH this many messages per request.
FETCH_CHUNK = 25

SourceFactory = Callable[[mailbox.AccountConfig], mailbox.MailSource]


class MailError(Exception):
    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def account_configs() -> list[mailbox.AccountConfig]:
    configs = []
    for data in get_settings().mail_accounts:
        try:
            configs.append(mailbox.AccountConfig.from_dict(data))
        except mailbox.MailboxError as exc:
            logger.warning("%s", exc)
    return configs


# --- importing -----------------------------------------------------------------


def _raw_path(account: str, uid: int, when: datetime | None) -> str:
    when = when or datetime.now(UTC)
    return f"{account}/{when:%Y}/{when:%m}/{uid}.eml"


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


async def _sender(session: AsyncSession, address: str | None, name: str | None, when: datetime | None) -> MailSender | None:
    if not address:
        return None
    sender = (
        await session.execute(select(MailSender).where(MailSender.address == address))
    ).scalar_one_or_none()
    if sender is None:
        sender = MailSender(address=address, name=name, message_count=0)
        session.add(sender)
        await session.flush()
    sender.message_count = (sender.message_count or 0) + 1
    if name and not sender.name:
        sender.name = name
    if when and (sender.last_seen is None or when > sender.last_seen):
        sender.last_seen = when
        if name:
            sender.name = name
    return sender


async def import_message(
    session: AsyncSession, account: str, fetched: mailbox.FetchedMessage, *, live: bool
) -> MailMessage | None:
    """Store and parse one downloaded message (None when already there)."""
    parsed = await asyncio.to_thread(mailbox.parse_message, fetched.raw)
    existing = (
        await session.execute(
            select(MailMessage).where(
                MailMessage.account == account,
                or_(
                    MailMessage.uid == fetched.uid,
                    and_(
                        MailMessage.message_id.is_not(None),
                        MailMessage.message_id == parsed.message_id,
                    ),
                ),
            )
        )
    ).scalars().first()
    if existing is not None:
        existing.uid = fetched.uid
        return None
    relative = _raw_path(account, fetched.uid, parsed.date)
    await asyncio.to_thread(_write, get_settings().mail_path / relative, fetched.raw)
    sender = await _sender(session, parsed.from_address, parsed.from_name, parsed.date)
    attachments = [
        {"filename": a.filename, "mime": a.mime, "size": a.size, "document": a.is_document}
        for a in parsed.attachments
    ]
    message = MailMessage(
        account=account,
        uid=fetched.uid,
        message_id=parsed.message_id,
        sender_id=sender.id if sender else None,
        from_name=parsed.from_name,
        from_address=parsed.from_address,
        to=parsed.to,
        cc=parsed.cc,
        subject=parsed.subject,
        date=parsed.date,
        snippet=parsed.snippet,
        body=parsed.body,
        size=len(fetched.raw),
        seen="\\Seen" in fetched.flags,
        attachments=attachments,
        attachments_pending=any(a["document"] for a in attachments),
        raw_path=relative,
        live=live,
    )
    session.add(message)
    return message


async def _account_row(session: AsyncSession, config: mailbox.AccountConfig) -> MailAccount:
    row = await session.get(MailAccount, config.name)
    if row is None:
        row = MailAccount(name=config.name, address=config.address)
        session.add(row)
        await session.flush()
    row.address = config.address
    return row


async def sync_account(
    session_factory: async_sessionmaker[AsyncSession],
    config: mailbox.AccountConfig,
    source: mailbox.MailSource,
    batch_size: int | None = None,
) -> dict[str, int]:
    """New mail first, then one batch of the backlog. Returns counts."""
    batch_size = batch_size or get_settings().mail_batch_size
    counts = {"new": 0, "backfill": 0}
    try:
        folder, uidvalidity, total = await asyncio.to_thread(source.open)
        all_uids = await asyncio.to_thread(source.uids)
        async with session_factory() as session:
            row = await _account_row(session, config)
            if row.uidvalidity is not None and row.uidvalidity != uidvalidity:
                # The server renumbered everything: start over, matching
                # already-downloaded mail on Message-ID.
                logger.warning("%s: UIDVALIDITY changed, re-scanning", config.name)
                await session.execute(
                    update(MailMessage).where(MailMessage.account == config.name).values(uid=None)
                )
                row.newest_uid = row.oldest_uid = None
                row.backfill_done = False
            row.folder, row.uidvalidity, row.server_count = folder, uidvalidity, total
            first_sync = row.newest_uid is None
            newest, oldest = row.newest_uid, row.oldest_uid
            await session.commit()

        if first_sync:
            # Start with the newest batch; everything older is backlog.
            new_uids = all_uids[-batch_size:]
        else:
            new_uids = [u for u in all_uids if u > (newest or 0)][:batch_size]
        if new_uids:
            counts["new"] = await _download(
                session_factory, config, source, new_uids, live=not first_sync
            )
            async with session_factory() as session:
                row = await _account_row(session, config)
                row.newest_uid = max(new_uids + [row.newest_uid or 0])
                row.oldest_uid = min(new_uids + ([row.oldest_uid] if row.oldest_uid else []))
                oldest = row.oldest_uid
                await session.commit()

        elif first_sync:
            # Empty mailbox: from now on everything that arrives is new.
            async with session_factory() as session:
                row = await _account_row(session, config)
                row.newest_uid = 0
                await session.commit()

        async with session_factory() as session:
            row = await _account_row(session, config)
            backlog = [u for u in all_uids if oldest is not None and u < oldest]
            if not backlog:
                row.backfill_done = True
            await session.commit()
        if backlog:
            chunk = backlog[-batch_size:]
            counts["backfill"] = await _download(session_factory, config, source, chunk, live=False)
            async with session_factory() as session:
                row = await _account_row(session, config)
                row.oldest_uid = min(chunk)
                row.backfill_done = len(backlog) <= batch_size
                await session.commit()

        async with session_factory() as session:
            row = await _account_row(session, config)
            row.last_sync_at = datetime.now(UTC)
            row.last_error = None
            await session.commit()
    except mailbox.MailboxError as exc:
        logger.warning("Mail sync %s: %s", config.name, exc)
        async with session_factory() as session:
            row = await _account_row(session, config)
            row.last_error = str(exc)
            row.last_sync_at = datetime.now(UTC)
            await session.commit()
    finally:
        await asyncio.to_thread(source.close)
    return counts


async def _download(
    session_factory: async_sessionmaker[AsyncSession],
    config: mailbox.AccountConfig,
    source: mailbox.MailSource,
    uids: list[int],
    *,
    live: bool,
) -> int:
    imported = 0
    for start in range(0, len(uids), FETCH_CHUNK):
        fetched = await asyncio.to_thread(source.fetch, uids[start : start + FETCH_CHUNK])
        async with session_factory() as session:
            for item in fetched:
                try:
                    if await import_message(session, config.name, item, live=live):
                        imported += 1
                except Exception:
                    logger.exception("%s: couldn't import UID %s", config.name, item.uid)
            await session.commit()
    return imported


# --- organizing ------------------------------------------------------------------

CATEGORIZE_PROMPT = f"""You sort email senders for a personal mailbox (Dutch and English mail).
For each sender, pick exactly one category from: {", ".join(MAIL_CATEGORIES)}.
- personal: real people writing personally; work: colleagues, employer, clients
- bills: invoices and payment requests (energy, phone, rent, subscriptions)
- banking: banks, payment providers; government: Belastingdienst, gemeente, DUO, etc.
- insurance: insurers, health insurance; orders: shops' order confirmations
- deliveries: PostNL, DHL, parcel tracking; travel: tickets, bookings, airlines, NS
- accounts: login codes, password resets, security alerts
- newsletters, promotions (marketing), social (social networks), notifications (other automated mail)
Also say whether NEW mail from the sender should notify the user right away
("important": true for people, bills, banking, government, insurance,
deliveries, travel, security codes; false for marketing and newsletters).
Answer only JSON: {{"senders": [{{"n": <number>, "category": "...", "important": true|false}}]}}"""


async def _senders_to_categorize(session: AsyncSession, limit: int) -> list[MailSender]:
    live_first = (
        select(MailSender)
        .join(MailMessage, MailMessage.sender_id == MailSender.id)
        .where(MailSender.decided_by.is_(None), MailMessage.live.is_(True), MailMessage.notified.is_(False))
        .distinct()
        .limit(limit)
    )
    senders = list((await session.execute(live_first)).scalars())
    if len(senders) < limit:
        rest = (
            select(MailSender)
            .where(MailSender.decided_by.is_(None), MailSender.id.not_in([s.id for s in senders] or [0]))
            .order_by(MailSender.message_count.desc())
            .limit(limit - len(senders))
        )
        senders += list((await session.execute(rest)).scalars())
    return senders


async def categorize_senders(
    session_factory: async_sessionmaker[AsyncSession], calls: int = CATEGORIZE_CALLS_PER_ROUND
) -> int:
    """Give uncategorized senders a category (a few model calls per round)."""
    done = 0
    settings = get_settings()
    for _ in range(calls):
        async with session_factory() as session:
            senders = await _senders_to_categorize(session, CATEGORIZE_BATCH)
            if not senders:
                return done
            lines = []
            for index, sender in enumerate(senders):
                subjects = list(
                    (
                        await session.execute(
                            select(MailMessage.subject)
                            .where(MailMessage.sender_id == sender.id)
                            .order_by(MailMessage.date.desc().nulls_last())
                            .limit(3)
                        )
                    ).scalars()
                )
                lines.append(
                    {"n": index, "name": sender.name, "address": sender.address,
                     "messages": sender.message_count, "subjects": [s for s in subjects if s]}
                )
            try:
                content = await chat_completion(
                    [
                        {"role": "system", "content": CATEGORIZE_PROMPT},
                        {"role": "user", "content": json.dumps(lines, ensure_ascii=False)},
                    ],
                    model=settings.extraction_model,
                    response_format={"type": "json_object"},
                )
                answer = json.loads(content[content.find("{") : content.rfind("}") + 1] or "{}")
            except (LLMUpstreamError, json.JSONDecodeError, ValueError) as exc:
                logger.warning("Sender categories skipped this round: %s", exc)
                return done
            by_index = {
                item.get("n"): item for item in answer.get("senders", []) if isinstance(item, dict)
            }
            for index, sender in enumerate(senders):
                item = by_index.get(index) or {}
                category = str(item.get("category") or "").strip().lower()
                # Tried either way, so a sender the model can't place
                # doesn't come back every round.
                sender.decided_by = "model"
                if category in MAIL_CATEGORIES:
                    sender.category = category
                    if isinstance(item.get("important"), bool):
                        sender.important = item["important"]
                    done += 1
            await session.commit()
    return done


def sender_is_important(sender: MailSender | None) -> bool:
    if sender is None:
        return False
    if sender.important is not None:
        return sender.important
    return sender.category in IMPORTANT_CATEGORIES


async def notify_new_mail(session_factory: async_sessionmaker[AsyncSession]) -> int:
    """Push a notification for new mail from important senders."""
    settings = get_settings()
    sent = 0
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(MailMessage, MailSender)
                .outerjoin(MailSender, MailSender.id == MailMessage.sender_id)
                .where(MailMessage.live.is_(True), MailMessage.notified.is_(False))
                .order_by(MailMessage.date)
            )
        ).all()
        now = datetime.now(UTC)
        to_send: list[Notification] = []
        for message, sender in rows:
            if sender is not None and sender.decided_by is None:
                continue  # wait for its category
            message.notified = True
            recent = message.date is None or now - message.date < NOTIFY_MAX_AGE
            if settings.mail_notify and recent and sender_is_important(sender):
                to_send.append(
                    Notification(
                        key=f"mail:{message.id}",
                        title=f"✉ {message.from_name or message.from_address or 'New mail'}",
                        body=message.subject or message.snippet or "",
                        channel="Mail",
                        url=f"silva://mail?id={message.id}",
                    )
                )
        await session.commit()
    for notification in to_send:
        sent += 1 if await push.notify(session_factory, notification) else 0
    return sent


async def file_attachments(
    session_factory: async_sessionmaker[AsyncSession], limit: int = ATTACHMENTS_PER_ROUND
) -> int:
    """Send document attachments of mail from document-ish senders to the
    upload pipeline (deduplicated on content)."""
    from app.api.routes.files import ALLOWED_TYPES
    from app.services import ingest

    settings = get_settings()
    filed = 0
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(MailMessage, MailSender)
                .join(MailSender, MailSender.id == MailMessage.sender_id)
                .where(MailMessage.attachments_pending.is_(True), MailSender.decided_by.is_not(None))
                .order_by(MailMessage.date.desc().nulls_last())
                .limit(limit)
            )
        ).all()
        for message, sender in rows:
            message.attachments_pending = False
            if not settings.mail_file_attachments or sender.category not in DOCUMENT_CATEGORIES:
                continue
            path = settings.mail_path / (message.raw_path or "")
            try:
                raw = await asyncio.to_thread(path.read_bytes)
            except OSError:
                continue
            parsed = await asyncio.to_thread(mailbox.parse_message, raw)
            records = list(message.attachments or [])
            for index, attachment in enumerate(parsed.attachments):
                if not attachment.is_document or attachment.mime not in ALLOWED_TYPES:
                    continue
                sha256 = ingest.compute_sha256(attachment.data)
                existing = (
                    await session.execute(select(File).where(File.sha256 == sha256))
                ).scalar_one_or_none()
                if existing is None:
                    stored = f"{uuid.uuid4().hex}{ALLOWED_TYPES[attachment.mime]}"
                    await asyncio.to_thread(_write, settings.storage_path / "_inbox" / stored, attachment.data)
                    sent_on = f", {message.date:%d %b %Y}" if message.date else ""
                    existing = File(
                        original_filename=attachment.filename,
                        stored_path=f"_inbox/{stored}",
                        mime_type=attachment.mime,
                        size=attachment.size,
                        sha256=sha256,
                        status=FileStatus.PENDING.value,
                        tags=[],
                        caption=(
                            f"From mail: {message.subject or '(no subject)'} — "
                            f"{sender.name or sender.address}{sent_on}"
                        )[:500],
                    )
                    session.add(existing)
                    await session.flush()
                    ingest.queue.enqueue(str(existing.id))
                    filed += 1
                if index < len(records):
                    records[index] = {**records[index], "file_id": str(existing.id)}
            message.attachments = records
        await session.commit()
    return filed


def _embed_text(message: MailMessage) -> str:
    sender = f"{message.from_name or ''} <{message.from_address or ''}>"
    return f"{message.subject or ''}\nFrom: {sender}\n{(message.body or '')[:1500]}"


async def embed_messages(
    session_factory: async_sessionmaker[AsyncSession], limit: int = EMBED_PER_ROUND
) -> int:
    from app.services import embeddings

    try:
        embedder = embeddings.get_embedder()
    except embeddings.EmbeddingError:
        return 0
    done = 0
    while done < limit:
        async with session_factory() as session:
            messages = list(
                (
                    await session.execute(
                        select(MailMessage)
                        .where(MailMessage.embedding.is_(None))
                        .order_by(MailMessage.date.desc().nulls_last())
                        .limit(EMBED_BATCH)
                    )
                ).scalars()
            )
            if not messages:
                break
            vectors = await asyncio.to_thread(
                embedder.embed_passages, [_embed_text(m) for m in messages]
            )
            for message, vector in zip(messages, vectors, strict=True):
                message.embedding = vector
            await session.commit()
            done += len(messages)
    return done


# --- the sync loop ---------------------------------------------------------------


class MailSyncer:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        source_factory: SourceFactory | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.source_factory = source_factory or (lambda config: mailbox.ImapSource(config))
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()

    def start(self) -> None:
        if self._task is None and account_configs():
            self._task = asyncio.create_task(self._run(), name="silva-mail")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def wake(self) -> None:
        self._wake.set()

    async def _run(self) -> None:
        logger.info("Mail sync started for %d mailbox(es)", len(account_configs()))
        while True:
            try:
                busy = await self.round()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Mail sync round failed")
                busy = False
            # While the backlog is downloading, go again right away.
            delay = 5 if busy else get_settings().mail_sync_minutes * 60
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except TimeoutError:
                pass

    async def round(self) -> bool:
        """One pass over all mailboxes; True while there's backlog left."""
        async with self._lock:
            busy = False
            for config in account_configs():
                counts = await sync_account(self.session_factory, config, self.source_factory(config))
                busy = busy or counts["backfill"] > 0
            await categorize_senders(self.session_factory)
            await notify_new_mail(self.session_factory)
            await file_attachments(self.session_factory)
            embedded = await embed_messages(self.session_factory)
            async with self.session_factory() as session:
                waiting = (
                    await session.execute(
                        select(func.count(MailSender.id)).where(MailSender.decided_by.is_(None))
                    )
                ).scalar_one()
            return busy or embedded >= EMBED_PER_ROUND or waiting > 0


_syncer: MailSyncer | None = None


def get_syncer(session_factory: async_sessionmaker[AsyncSession]) -> MailSyncer:
    global _syncer
    if _syncer is None:
        _syncer = MailSyncer(session_factory)
    return _syncer


# --- reading -------------------------------------------------------------------------


def message_dict(message: MailMessage, sender: MailSender | None = None, *, body: bool = False) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": message.id,
        "account": message.account,
        "from_name": message.from_name,
        "from_address": message.from_address,
        "subject": message.subject,
        "date": message.date.isoformat() if message.date else None,
        "snippet": message.snippet,
        "seen": message.seen,
        "category": sender.category if sender else None,
        "important": sender_is_important(sender),
        "attachments": [
            {k: v for k, v in a.items() if k in ("filename", "mime", "size", "file_id")}
            for a in message.attachments or []
        ],
    }
    if body:
        data.update({"to": message.to, "cc": message.cc, "body": message.body})
    return data


def sender_dict(sender: MailSender) -> dict[str, Any]:
    return {
        "id": sender.id,
        "address": sender.address,
        "name": sender.name,
        "category": sender.category,
        "important": sender_is_important(sender),
        "important_override": sender.important if sender.decided_by == "user" else None,
        "decided_by": sender.decided_by,
        "message_count": sender.message_count,
        "last_seen": sender.last_seen.isoformat() if sender.last_seen else None,
    }


def _parse_when(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise MailError(f"Dates look like 2026-12-01, got {value!r}") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _conditions(
    *,
    account: str | None = None,
    category: str | None = None,
    sender: str | None = None,
    since: Any = None,
    until: Any = None,
    important: bool | None = None,
) -> list:
    conditions: list = []
    if account:
        conditions.append(MailMessage.account == account)
    if category:
        if category not in MAIL_CATEGORIES and category != "uncategorized":
            raise MailError(f"category must be one of {', '.join(MAIL_CATEGORIES)}")
        conditions.append(
            MailSender.category.is_(None) if category == "uncategorized" else MailSender.category == category
        )
    if sender:
        needle = f"%{sender.lower()}%"
        conditions.append(
            or_(func.lower(MailMessage.from_address).like(needle), func.lower(MailMessage.from_name).like(needle))
        )
    if (start := _parse_when(since)) is not None:
        conditions.append(MailMessage.date >= start)
    if (end := _parse_when(until)) is not None:
        conditions.append(MailMessage.date < end)
    if important is not None:
        rule = or_(
            MailSender.important.is_(True),
            and_(MailSender.important.is_(None), MailSender.category.in_(IMPORTANT_CATEGORIES)),
        )
        conditions.append(rule if important else ~rule)
    return conditions


async def list_messages(
    session: AsyncSession,
    *,
    limit: int = 30,
    before: Any = None,
    **filters: Any,
) -> list[dict[str, Any]]:
    conditions = _conditions(**filters)
    if (end := _parse_when(before)) is not None:
        conditions.append(MailMessage.date < end)
    rows = (
        await session.execute(
            select(MailMessage, MailSender)
            .outerjoin(MailSender, MailSender.id == MailMessage.sender_id)
            .where(*conditions)
            .order_by(MailMessage.date.desc().nulls_last())
            .limit(max(1, min(limit, 200)))
        )
    ).all()
    return [message_dict(m, s) for m, s in rows]


async def search_messages(
    session: AsyncSession, query: str, *, limit: int = 15, **filters: Any
) -> list[dict[str, Any]]:
    """Hybrid search: meaning (embeddings) + words, fused (RRF)."""
    from app.services import embeddings

    query = query.strip()
    if not query:
        return await list_messages(session, limit=limit, **filters)
    conditions = _conditions(**filters)
    base = select(MailMessage, MailSender).outerjoin(MailSender, MailSender.id == MailMessage.sender_id)
    candidates = max(40, limit * 3)
    tsquery = func.websearch_to_tsquery("simple", query)
    fts = (
        await session.execute(
            base.where(MailMessage.search_vector.op("@@")(tsquery), *conditions)
            .order_by(func.ts_rank(MailMessage.search_vector, tsquery).desc())
            .limit(candidates)
        )
    ).all()
    vector_rows: list = []
    try:
        embedder = embeddings.get_embedder()
        vector = await asyncio.to_thread(embedder.embed_query, query)
        distance = MailMessage.embedding.cosine_distance(vector)
        vector_rows = (
            await session.execute(
                base.where(MailMessage.embedding.is_not(None), *conditions).order_by(distance).limit(candidates)
            )
        ).all()
    except embeddings.EmbeddingError:
        pass
    scores: dict[int, float] = {}
    rows: dict[int, tuple] = {}
    for ranking in (vector_rows, fts):
        for rank, row in enumerate(ranking):
            rows[row[0].id] = row
            scores[row[0].id] = scores.get(row[0].id, 0.0) + 1 / (60 + rank + 1)
    best = sorted(scores, key=lambda key: scores[key], reverse=True)[:limit]
    return [message_dict(*rows[key]) for key in best]


async def get_message(session: AsyncSession, message_id: Any) -> dict[str, Any]:
    try:
        wanted = int(message_id)
    except (TypeError, ValueError) as exc:
        raise MailError(f"No mail with id {message_id}", 404) from exc
    row = (
        await session.execute(
            select(MailMessage, MailSender)
            .outerjoin(MailSender, MailSender.id == MailMessage.sender_id)
            .where(MailMessage.id == wanted)
        )
    ).first()
    if row is None:
        raise MailError(f"No mail with id {message_id}", 404)
    return message_dict(row[0], row[1], body=True)


async def overview(session: AsyncSession) -> dict[str, Any]:
    """Per mailbox sync status, mail per category, the biggest senders."""
    configs = {c.name: c for c in account_configs()}
    accounts = []
    for row in (await session.execute(select(MailAccount).order_by(MailAccount.name))).scalars():
        stored = (
            await session.execute(select(func.count(MailMessage.id)).where(MailMessage.account == row.name))
        ).scalar_one()
        accounts.append(
            {
                "name": row.name,
                "address": row.address,
                "configured": row.name in configs,
                "stored": stored,
                "on_server": row.server_count,
                "complete": row.backfill_done,
                "last_sync_at": row.last_sync_at.isoformat() if row.last_sync_at else None,
                "error": row.last_error,
            }
        )
    for name, config in configs.items():
        if not any(a["name"] == name for a in accounts):
            accounts.append({"name": name, "address": config.address, "configured": True, "stored": 0,
                             "on_server": None, "complete": False, "last_sync_at": None, "error": None})
    per_category = {
        (category or "uncategorized"): count
        for category, count in (
            await session.execute(
                select(MailSender.category, func.count(MailMessage.id))
                .select_from(MailMessage)
                .outerjoin(MailSender, MailSender.id == MailMessage.sender_id)
                .group_by(MailSender.category)
            )
        ).all()
    }
    top = (
        await session.execute(select(MailSender).order_by(MailSender.message_count.desc()).limit(15))
    ).scalars()
    unembedded = (
        await session.execute(select(func.count(MailMessage.id)).where(MailMessage.embedding.is_(None)))
    ).scalar_one()
    uncategorized = (
        await session.execute(select(func.count(MailSender.id)).where(MailSender.decided_by.is_(None)))
    ).scalar_one()
    return {
        "accounts": accounts,
        "categories": per_category,
        "top_senders": [sender_dict(s) for s in top],
        "still_indexing": unembedded,
        "senders_to_sort": uncategorized,
    }


async def list_senders(
    session: AsyncSession, *, category: str | None = None, query: str | None = None, limit: int = 100
) -> list[dict[str, Any]]:
    stmt = select(MailSender)
    if category:
        stmt = stmt.where(MailSender.category.is_(None) if category == "uncategorized" else MailSender.category == category)
    if query:
        needle = f"%{query.lower()}%"
        stmt = stmt.where(or_(MailSender.address.like(needle), func.lower(MailSender.name).like(needle)))
    stmt = stmt.order_by(MailSender.message_count.desc()).limit(max(1, min(limit, 500)))
    return [sender_dict(s) for s in (await session.execute(stmt)).scalars()]


async def update_sender(session: AsyncSession, ident: Any, category: Any = None, important: Any = None) -> MailSender:
    sender = None
    if isinstance(ident, int) or str(ident).isdigit():
        sender = await session.get(MailSender, int(ident))
    if sender is None:
        sender = (
            await session.execute(select(MailSender).where(MailSender.address == str(ident or "").strip().lower()))
        ).scalar_one_or_none()
    if sender is None:
        raise MailError(f"No sender {ident!r}", 404)
    if category not in (None, ""):
        category = str(category).strip().lower()
        if category not in MAIL_CATEGORIES:
            raise MailError(f"category must be one of {', '.join(MAIL_CATEGORIES)}")
        sender.category = category
    if important is not None:
        sender.important = bool(important)
    sender.decided_by = "user"
    await session.commit()
    await session.refresh(sender)
    return sender


async def briefing_facts(session: AsyncSession) -> dict[str, Any]:
    """Important mail of the last day, for the morning briefing."""
    since = datetime.now(UTC) - timedelta(days=1)
    rows = await list_messages(session, limit=8, since=since.isoformat(), important=True)
    return {
        "important_mail_last_24h": [
            {"from": m["from_name"] or m["from_address"], "subject": m["subject"]} for m in rows
        ]
    }


# --- tools --------------------------------------------------------------------------------


def _wrap(exc: MailError) -> ToolError:
    return ToolError(str(exc))


FILTERS = {
    "account": {"type": "string", "description": "Mailbox name"},
    "category": {"type": "string", "enum": [*MAIL_CATEGORIES, "uncategorized"]},
    "sender": {"type": "string", "description": "Part of the sender's name or address"},
    "since": {"type": "string", "description": "YYYY-MM-DD"},
    "until": {"type": "string", "description": "YYYY-MM-DD (exclusive)"},
}


def _filters(args: dict[str, Any]) -> dict[str, Any]:
    return {k: args.get(k) for k in FILTERS if args.get(k) not in (None, "")}


async def _search_mail(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            results = await search_messages(
                session, str(args.get("query") or ""), limit=int(args.get("limit") or 10), **_filters(args)
            )
        except MailError as exc:
            raise _wrap(exc) from exc
    return {"messages": results}


async def _recent_mail(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    days = int(args.get("days") or 2)
    since = (datetime.now(UTC) - timedelta(days=days)).isoformat()
    async with ctx.session_factory() as session:
        try:
            filters = {**_filters(args), "since": args.get("since") or since}
            important = args.get("important_only")
            return {
                "messages": await list_messages(
                    session, limit=int(args.get("limit") or 25),
                    important=True if important else None, **filters,
                )
            }
        except MailError as exc:
            raise _wrap(exc) from exc


async def _read_mail(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            message = await get_message(session, args.get("id"))
        except MailError as exc:
            raise _wrap(exc) from exc
    body = message.get("body") or ""
    if len(body) > 8000:
        message["body"] = body[:8000] + "\n[…cut off]"
    return message


async def _mail_overview(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        return await overview(session)


async def _mail_senders(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        return {
            "senders": await list_senders(
                session, category=args.get("category"), query=args.get("query"), limit=int(args.get("limit") or 50)
            )
        }


async def _set_sender(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    async with ctx.session_factory() as session:
        try:
            sender = await update_sender(session, args.get("sender"), args.get("category"), args.get("important"))
        except MailError as exc:
            raise _wrap(exc) from exc
        return {"updated": sender_dict(sender)}


register(
    Tool(
        name="search_mail",
        description=(
            "Search all downloaded mail (every mailbox, all years) by meaning and words. "
            "Filters: account, category (per sender), sender, since/until. Returns ids; "
            "read_mail gives the full text."
        ),
        parameters=obj(
            {"query": {"type": "string"}, **FILTERS, "limit": {"type": "integer"}},
            ["query"],
        ),
        run=_search_mail,
        label="Searching mail…",
    )
)

register(
    Tool(
        name="recent_mail",
        description="Mail of the last few days (default 2), newest first; important_only for what matters.",
        parameters=obj(
            {"days": {"type": "integer"}, "important_only": {"type": "boolean"}, **FILTERS, "limit": {"type": "integer"}}
        ),
        run=_recent_mail,
        label="Reading recent mail…",
    )
)

register(
    Tool(
        name="read_mail",
        description="One mail in full: headers, text and attachments (with the file id when it was filed).",
        parameters=obj({"id": {"type": "integer"}}, ["id"]),
        run=_read_mail,
        label="Reading the mail…",
    )
)

register(
    Tool(
        name="mail_overview",
        description=(
            "Mailboxes (downloaded vs on the server, errors), mail per category and the "
            "biggest senders — for questions like 'what fills my mailbox?'."
        ),
        parameters=obj({}),
        run=_mail_overview,
        label="Looking at the mailboxes…",
    )
)

register(
    Tool(
        name="mail_senders",
        description="Senders with their category, whether their new mail notifies, and how much mail they sent.",
        parameters=obj(
            {"category": {"type": "string", "enum": [*MAIL_CATEGORIES, "uncategorized"]},
             "query": {"type": "string"}, "limit": {"type": "integer"}}
        ),
        run=_mail_senders,
        label="Reading senders…",
    )
)

register(
    Tool(
        name="set_mail_sender",
        description=(
            "Change a sender's category and/or whether new mail from them notifies "
            "(important). The user's choice is kept."
        ),
        parameters=obj(
            {"sender": {"type": "string", "description": "Address or sender id"},
             "category": {"type": "string", "enum": list(MAIL_CATEGORIES)},
             "important": {"type": "boolean"}},
            ["sender"],
        ),
        run=_set_sender,
        confirm=True,
        summarize=lambda a: f"Mail sender {a.get('sender')}: {a.get('category') or ''} {'' if a.get('important') is None else ('notify' if a.get('important') else 'no notifications')}".strip(),
        label="Updating the sender…",
    )
)
