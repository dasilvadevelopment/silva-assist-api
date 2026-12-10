"""Push registration, the daily briefing and the spending overview."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import database
from app.core.config import get_settings
from app.core.database import get_db
from app.models.assistant import PushDevice
from app.services import insights, planner, push

router = APIRouter(tags=["notifications"])


class PushConfig(BaseModel):
    vapid_public_key: str
    channels: list[str]
    ntfy_topic_configured: bool
    devices: int


class PushRegistration(BaseModel):
    endpoint: str = Field(min_length=8, max_length=2000)
    p256dh: str = Field(min_length=10, max_length=200)
    auth: str = Field(min_length=4, max_length=100)
    channels: dict[str, bool] | None = None


class PushDeviceOut(BaseModel):
    id: uuid.UUID
    device: str | None
    channels: dict[str, bool]
    created_at: datetime
    last_success_at: datetime | None


class ChannelsPatch(BaseModel):
    endpoint: str
    channels: dict[str, bool]


def _device_out(device: PushDevice) -> PushDeviceOut:
    return PushDeviceOut(
        id=device.id,
        device=device.device,
        channels={c: (device.channels or {}).get(c, True) for c in push.CHANNELS},
        created_at=device.created_at,
        last_success_at=device.last_success_at,
    )


@router.get("/api/push/config", response_model=PushConfig)
async def push_config(session: AsyncSession = Depends(get_db)) -> PushConfig:
    """What the app needs to register for Silva's notifications."""
    public, _ = await push.vapid_keys(session)
    settings = get_settings()
    devices = (await session.execute(select(func.count(PushDevice.id)))).scalar_one()
    return PushConfig(
        vapid_public_key=public,
        channels=list(push.CHANNELS),
        ntfy_topic_configured=bool(settings.ntfy_url and settings.ntfy_topic),
        devices=devices,
    )


@router.post("/api/push/register", response_model=PushDeviceOut)
async def register_device(
    body: PushRegistration, request: Request, session: AsyncSession = Depends(get_db)
) -> PushDeviceOut:
    """Store (or refresh) the phone's UnifiedPush endpoint."""
    token = getattr(request.state, "token", None)
    label = getattr(token, "device", None)
    device = (
        await session.execute(select(PushDevice).where(PushDevice.endpoint == body.endpoint))
    ).scalar_one_or_none()
    if device is None:
        device = PushDevice(
            endpoint=body.endpoint,
            p256dh=body.p256dh,
            auth=body.auth,
            device=label,
            channels=body.channels or {},
            failures=0,
        )
        session.add(device)
    else:
        device.p256dh, device.auth, device.failures = body.p256dh, body.auth, 0
        if label:
            device.device = label
        if body.channels is not None:
            device.channels = body.channels
    await session.commit()
    await session.refresh(device)
    return _device_out(device)


@router.patch("/api/push/channels", response_model=PushDeviceOut)
async def set_channels(body: ChannelsPatch, session: AsyncSession = Depends(get_db)) -> PushDeviceOut:
    device = (
        await session.execute(select(PushDevice).where(PushDevice.endpoint == body.endpoint))
    ).scalar_one_or_none()
    if device is None:
        raise HTTPException(status_code=404, detail="This device is not registered")
    device.channels = {**(device.channels or {}), **body.channels}
    await session.commit()
    return _device_out(device)


@router.get("/api/push/devices", response_model=list[PushDeviceOut])
async def list_devices(
    endpoint: str | None = Query(None, description="Only the device with this endpoint"),
    session: AsyncSession = Depends(get_db),
) -> list[PushDeviceOut]:
    query = select(PushDevice).order_by(PushDevice.created_at)
    if endpoint:
        query = query.where(PushDevice.endpoint == endpoint)
    rows = await session.execute(query)
    return [_device_out(d) for d in rows.scalars()]


@router.post("/api/push/unregister", status_code=204)
async def unregister(body: ChannelsPatch, session: AsyncSession = Depends(get_db)) -> None:
    device = (
        await session.execute(select(PushDevice).where(PushDevice.endpoint == body.endpoint))
    ).scalar_one_or_none()
    if device is not None:
        await session.delete(device)
        await session.commit()


@router.post("/api/push/test")
async def test_notification(channel: str = Query("Reminders")) -> dict[str, int]:
    if channel not in push.CHANNELS:
        raise HTTPException(status_code=422, detail=f"channel must be one of {push.CHANNELS}")
    delivered = await push.notify(
        database.async_session_factory,
        push.Notification(
            key=f"test:{uuid.uuid4()}",
            title="Silva",
            body=f"Test notification ({channel}) — it works!",
            channel=channel,
            url="silva://settings",
        ),
        force=True,
    )
    if delivered == 0:
        raise HTTPException(
            status_code=409,
            detail="No device received it — register the app (Settings → Notifications) "
            "or set NTFY_URL / NTFY_TOPIC",
        )
    return {"delivered": delivered}


@router.get("/api/briefing")
async def get_briefing(refresh: bool = False) -> dict[str, Any]:
    """Today's briefing (written once a day by the LLM, then kept)."""
    return await insights.build_briefing(database.async_session_factory, refresh=refresh)


@router.get("/api/spending")
async def get_spending(
    months: int = Query(6, ge=1, le=24),
    category: str | None = Query(None, max_length=330),
    month: str | None = Query(None, pattern=r"^\d{4}-\d{2}$", description="Last month shown"),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    end = date.fromisoformat(f"{month}-01") if month else None
    return await insights.spending(session, months, category, end)


@router.post("/api/todos/{uid}/snooze")
async def snooze_todo(uid: str, minutes: int = Query(60, ge=5, le=60 * 24 * 7)) -> dict[str, Any]:
    """Move a todo's due time to now + ``minutes`` (its reminder fires again then)."""
    new_due = datetime.now(planner.tz()).replace(second=0, microsecond=0) + timedelta(minutes=minutes)
    try:
        return (await planner.call("update_todo", uid, due=new_due)).to_dict()
    except planner.PlannerError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
