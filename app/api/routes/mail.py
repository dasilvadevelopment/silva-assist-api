"""Mail for the app's Mail screen (read-only: nothing is changed on the
mail servers)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import async_session_factory, get_db
from app.models.mail import MAIL_CATEGORIES
from app.services import mail

router = APIRouter(tags=["mail"])


def _fail(exc: mail.MailError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=str(exc))


class SenderPatch(BaseModel):
    category: str | None = None
    important: bool | None = None


@router.get("/api/mail/overview")
async def overview(session: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    return {**await mail.overview(session), "category_names": list(MAIL_CATEGORIES)}


@router.get("/api/mail/messages")
async def messages(
    q: str = "",
    category: str | None = None,
    account: str | None = None,
    sender: str | None = None,
    important: bool | None = None,
    before: str | None = None,
    limit: int = 30,
    session: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    filters = {"category": category, "account": account, "sender": sender}
    try:
        if q.strip():
            return await mail.search_messages(session, q, limit=limit, important=important, **filters)
        return await mail.list_messages(session, limit=limit, before=before, important=important, **filters)
    except mail.MailError as exc:
        raise _fail(exc) from exc


@router.get("/api/mail/messages/{message_id}")
async def message(message_id: int, session: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    try:
        return await mail.get_message(session, message_id)
    except mail.MailError as exc:
        raise _fail(exc) from exc


@router.get("/api/mail/senders")
async def senders(
    category: str | None = None, q: str | None = None, limit: int = 100,
    session: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    return await mail.list_senders(session, category=category, query=q, limit=limit)


@router.patch("/api/mail/senders/{sender_id}")
async def update_sender(
    sender_id: int, body: SenderPatch, session: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    try:
        sender = await mail.update_sender(session, sender_id, body.category, body.important)
        return mail.sender_dict(sender)
    except mail.MailError as exc:
        raise _fail(exc) from exc


@router.post("/api/mail/sync", status_code=202)
async def sync_now() -> dict[str, str]:
    """Run a sync round now (instead of waiting for the next one)."""
    syncer = mail.get_syncer(async_session_factory)
    syncer.start()
    syncer.wake()
    return {"status": "started" if mail.account_configs() else "no mailboxes configured"}
