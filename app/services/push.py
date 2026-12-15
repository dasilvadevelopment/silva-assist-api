"""Silva's notifications: Web Push to the app (UnifiedPush) and/or an ntfy topic.

The app registers with UnifiedPush through the distributor on the phone
(the ntfy app) and sends its endpoint here. A notification is a small
JSON payload — ``{id, title, body, url, type}`` — that the app's push
service shows as a Silva notification in the channel named by ``type``
("Reminders", "Briefing", "Files"); tapping it opens ``url`` (a
``silva://`` deep link).

With ``NTFY_URL`` + ``NTFY_TOPIC`` set, the same notification also goes
to that plain ntfy topic (useful before the app build is installed).

Every notification has a ``key``; one that was sent before is skipped,
so a reminder never goes out twice.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import zlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.models.assistant import KeyValue, PushDevice, SentNotification

logger = logging.getLogger(__name__)

CHANNELS = ("Reminders", "Briefing", "Files", "Chat")
VAPID_KEY = "vapid"
#: A device whose pushes keep failing is dropped after this many tries.
MAX_FAILURES = 10


@dataclass
class Notification:
    key: str
    title: str
    body: str
    channel: str = "Reminders"
    #: Deep link opened on tap, e.g. "silva://plan?todo=<uid>".
    url: str | None = None
    #: Todo uid for reminders: the app adds "Done" and "Snooze 1h" buttons.
    todo: str | None = None

    def payload(self) -> dict[str, Any]:
        return {
            # Same key → same Android notification id (replaces, not stacks).
            "id": zlib.crc32(self.key.encode()) & 0x7FFFFFFF,
            "title": self.title,
            "body": self.body,
            "type": self.channel,
            **({"url": self.url} if self.url else {}),
            **({"todo": self.todo} if self.todo else {}),
        }


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def generate_vapid_keys() -> tuple[str, str]:
    """``(public, private)`` as base64url (uncompressed point / raw scalar)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    private = ec.generate_private_key(ec.SECP256R1())
    public = private.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    raw = private.private_numbers().private_value.to_bytes(32, "big")
    return _b64(public), _b64(raw)


async def vapid_keys(session: AsyncSession) -> tuple[str, str]:
    """The VAPID key pair: from the settings, or generated once and stored."""
    settings = get_settings()
    if settings.vapid_public_key and settings.vapid_private_key:
        return settings.vapid_public_key, settings.vapid_private_key
    stored = await session.get(KeyValue, VAPID_KEY)
    if stored is not None:
        return stored.value["public"], stored.value["private"]
    public, private = generate_vapid_keys()
    await session.execute(
        insert(KeyValue)
        .values(key=VAPID_KEY, value={"public": public, "private": private})
        .on_conflict_do_nothing()
    )
    await session.commit()
    stored = await session.get(KeyValue, VAPID_KEY, populate_existing=True)
    logger.info("Generated VAPID keys for push notifications")
    return stored.value["public"], stored.value["private"]


def _send_webpush(device: PushDevice, data: str, private_key: str) -> int:
    """Send one Web Push message; returns the HTTP status."""
    from pywebpush import WebPushException, webpush

    try:
        response = webpush(
            subscription_info={
                "endpoint": device.endpoint,
                "keys": {"p256dh": device.p256dh, "auth": device.auth},
            },
            data=data,
            vapid_private_key=private_key,
            vapid_claims={"sub": get_settings().vapid_subject},
            ttl=24 * 3600,
            timeout=15,
        )
        return int(getattr(response, "status_code", 201))
    except WebPushException as exc:
        status = getattr(exc.response, "status_code", None)
        logger.warning("Push to %s failed: %s", device.endpoint[:60], exc)
        return int(status or 0)


async def _send_ntfy(notification: Notification) -> bool:
    settings = get_settings()
    if not (settings.ntfy_url and settings.ntfy_topic):
        return False
    headers = {"Title": notification.title, "Tags": notification.channel.lower()}
    if notification.url:
        headers["Click"] = notification.url
    if settings.ntfy_token:
        headers["Authorization"] = f"Bearer {settings.ntfy_token}"
    # HTTP headers must be latin-1: put non-latin titles in the body instead.
    body = notification.body
    try:
        headers["Title"].encode("latin-1")
    except UnicodeEncodeError:
        body = f"{notification.title}\n{body}"
        headers.pop("Title")
    url = f"{settings.ntfy_url.rstrip('/')}/{settings.ntfy_topic}"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(url, content=body.encode(), headers=headers)
        response.raise_for_status()
        return True
    except httpx.HTTPError as exc:
        logger.warning("ntfy notification failed: %s", exc)
        return False


async def already_sent(session: AsyncSession, key: str) -> bool:
    return await session.get(SentNotification, key) is not None


async def notify(
    session_factory: async_sessionmaker[AsyncSession],
    notification: Notification,
    *,
    force: bool = False,
) -> int:
    """Send to every device with the channel on (and ntfy). Returns deliveries.

    Skipped when the key was sent before (unless ``force``). The key is
    only recorded after at least one delivery, so a failed reminder is
    retried on the next scheduler tick (until its grace period ends).
    """
    async with session_factory() as session:
        if not force and await already_sent(session, notification.key):
            return 0
        _, private_key = await vapid_keys(session)
        devices = list((await session.execute(select(PushDevice))).scalars())

    data = json.dumps(notification.payload(), ensure_ascii=False)
    delivered = 0
    for device in devices:
        if (device.channels or {}).get(notification.channel) is False:
            continue
        status = await asyncio.to_thread(_send_webpush, device, data, private_key)
        async with session_factory() as session:
            stored = await session.get(PushDevice, device.id)
            if stored is None:
                continue
            if 200 <= status < 300:
                delivered += 1
                stored.failures = 0
                stored.last_success_at = datetime.now(timezone.utc)
            elif status in (404, 410) or stored.failures + 1 >= MAX_FAILURES:
                logger.info("Dropping push device %s (status %s)", stored.device, status)
                await session.delete(stored)
            else:
                stored.failures += 1
            await session.commit()

    if await _send_ntfy(notification):
        delivered += 1

    if delivered:
        async with session_factory() as session:
            await session.execute(
                insert(SentNotification).values(key=notification.key).on_conflict_do_nothing()
            )
            await session.commit()
        logger.info("Notification %r sent (%d deliveries)", notification.key, delivered)
    return delivered


def configured_targets(devices: int) -> bool:
    settings = get_settings()
    return devices > 0 or bool(settings.ntfy_url and settings.ntfy_topic)
