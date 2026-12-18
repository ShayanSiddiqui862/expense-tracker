from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.database as database
from app.config import settings
from app.models import ProcessedMessage, SourceType
from app.schemas import (
    OutboundMessageRecord,
    SimulateMessageRequest,
    SimulateMessageResponse,
    TriggerOverdueRequest,
    TriggerOverdueResponse,
)
from app.services import overdue_service, state_machine, whatsapp

router = APIRouter(tags=["simulator"])


def _ensure_simulator_enabled() -> None:
    if not settings.DEV_SIMULATION_MODE:
        raise HTTPException(status_code=404, detail="Simulator disabled")


@router.post("/dev/simulate", response_model=SimulateMessageResponse)
async def simulate_incoming_message(
    req: SimulateMessageRequest,
    db: Session = Depends(database.get_db),
) -> SimulateMessageResponse:
    """Simulate an inbound WhatsApp message locally and return captured outbound replies."""
    _ensure_simulator_enabled()

    wamid = req.wamid or f"sim-{uuid4().hex}"

    if db.get(ProcessedMessage, wamid) is not None:
        return SimulateMessageResponse(
            status="ok",
            wamid=wamid,
            duplicate=True,
            outbound_messages=[],
        )

    db.add(ProcessedMessage(wamid=wamid))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return SimulateMessageResponse(
            status="ok",
            wamid=wamid,
            duplicate=True,
            outbound_messages=[],
        )

    start_idx = len(whatsapp.get_outbox())
    await state_machine.handle_incoming_message(
        db,
        sender_phone=req.phone_number,
        wamid=wamid,
        text=req.text,
        source_type=SourceType(req.media_type),
        media_local_path=req.media_path,
        sender_name=req.sender_name,
    )
    new_outbox = [
        OutboundMessageRecord.model_validate(item)
        for item in whatsapp.get_outbox()[start_idx:]
    ]

    return SimulateMessageResponse(
        status="ok",
        wamid=wamid,
        duplicate=False,
        outbound_messages=new_outbox,
    )


@router.post("/dev/trigger-overdue-check", response_model=TriggerOverdueResponse)
async def trigger_overdue_check(
    req: TriggerOverdueRequest = Body(default_factory=TriggerOverdueRequest),
    db: Session = Depends(database.get_db),
) -> TriggerOverdueResponse:
    """Trigger the 24-hour overdue escalation sweep, optionally simulating hours ahead."""
    _ensure_simulator_enabled()

    target_now = database.utc_now() + timedelta(hours=req.simulate_hours_ahead)
    start_idx = len(whatsapp.get_outbox())
    alerts = await overdue_service.notify_overdue_drafts(db, now_utc=target_now)
    new_outbox = [
        OutboundMessageRecord.model_validate(item)
        for item in whatsapp.get_outbox()[start_idx:]
    ]

    return TriggerOverdueResponse(
        checked_at_utc=target_now,
        alerts_count=len(alerts),
        alerts=alerts,
        outbound_messages=new_outbox,
    )
