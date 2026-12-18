from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
from weakref import WeakKeyDictionary

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import PlainTextResponse
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.database as database
from app.config import settings
from app.models import ProcessedMessage, SourceType
from app.schemas import WebhookPayload
from app.services import rbac, state_machine, whatsapp

logger = logging.getLogger(__name__)

router = APIRouter(tags=["webhook"])

# Bound concurrent background handlers below the DB pool cap (pool_size + max_overflow = 30)
# so bursts of 256+ simultaneous WhatsApp webhooks drain smoothly without pool exhaustion.
MAX_CONCURRENT_MESSAGES = 20

_semaphores: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    WeakKeyDictionary()
)
_user_locks: WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[str, tuple[asyncio.Lock, int]]
] = WeakKeyDictionary()


def _get_message_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _semaphores.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(MAX_CONCURRENT_MESSAGES)
        _semaphores[loop] = sem
    return sem


@asynccontextmanager
async def _acquire_sender_lock(sender_phone: str) -> AsyncIterator[None]:
    """Serialize messages from the same sender while letting different senders run in parallel."""
    try:
        key = rbac.normalize_phone(sender_phone)
    except ValueError:
        key = (sender_phone or "").strip()

    loop = asyncio.get_running_loop()
    locks = _user_locks.setdefault(loop, {})
    lock, waiters = locks.get(key, (asyncio.Lock(), 0))
    locks[key] = (lock, waiters + 1)
    try:
        async with lock:
            yield
    finally:
        cur_lock, cur_waiters = locks[key]
        if cur_waiters <= 1:
            locks.pop(key, None)
        else:
            locks[key] = (cur_lock, cur_waiters - 1)


async def _bg_process_message(
    *,
    sender_phone: str,
    wamid: str,
    text: str | None,
    source_type: SourceType,
    media_id: str | None,
    unsupported: bool,
    sender_name: str | None = None,
) -> None:
    """Process an accepted webhook message in a fresh database session with bounded concurrency."""
    sem = _get_message_semaphore()
    async with _acquire_sender_lock(sender_phone):
        async with sem:
            db = database.SessionLocal()
            try:
                await state_machine.handle_incoming_message(
                    db,
                    sender_phone=sender_phone,
                    wamid=wamid,
                    text=text,
                    source_type=source_type,
                    media_id=media_id,
                    unsupported=unsupported,
                    sender_name=sender_name,
                )
            except Exception:
                logger.exception(
                    "Unhandled error processing webhook message wamid=%s", wamid
                )
            finally:
                db.close()


@router.get("/webhook")
async def verify_webhook(
    mode: str | None = Query(default=None, alias="hub.mode"),
    verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    challenge: str | None = Query(default=None, alias="hub.challenge"),
) -> PlainTextResponse:
    """Meta WhatsApp Cloud API webhook verification challenge."""
    if (
        mode == "subscribe"
        and verify_token == settings.WHATSAPP_VERIFY_TOKEN
        and challenge is not None
    ):
        return PlainTextResponse(challenge, status_code=200)
    raise HTTPException(status_code=403, detail="Verification failed")


@router.post("/webhook")
async def receive_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(database.get_db),
) -> dict[str, str]:
    """Verify Meta signature, deduplicate wamid, and enqueue background processing."""
    raw_body = await request.body()

    if not settings.DEV_SIMULATION_MODE:
        sig_header = request.headers.get("X-Hub-Signature-256")
        if not whatsapp.verify_webhook_signature(raw_body, sig_header):
            raise HTTPException(status_code=403, detail="Invalid signature")

    try:
        payload = WebhookPayload.model_validate_json(raw_body)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=jsonable_encoder(exc.errors()),
        ) from exc

    for entry in payload.entry:
        for change in entry.changes:
            contact_names: dict[str, str] = {}
            for contact in change.value.contacts:
                if not contact.wa_id or not contact.profile:
                    continue
                profile_name = (contact.profile.get("name") or "").strip()
                if not profile_name:
                    continue
                contact_names[contact.wa_id.strip()] = profile_name
                try:
                    contact_names[rbac.normalize_phone(contact.wa_id)] = profile_name
                except ValueError:
                    pass

            for msg in change.value.messages:
                db.add(ProcessedMessage(wamid=msg.id))
                try:
                    db.commit()
                except IntegrityError:
                    db.rollback()
                    continue

                source_type = SourceType.text
                text: str | None = None
                media_id: str | None = None
                unsupported = False

                if msg.type == "text":
                    source_type = SourceType.text
                    text = msg.text.body if msg.text else ""
                elif msg.type == "image" and msg.image is not None:
                    source_type = SourceType.image
                    media_id = msg.image.id
                    text = msg.image.caption
                elif msg.type == "document" and msg.document is not None:
                    mime = (msg.document.mime_type or "").split(";")[0].strip().lower()
                    filename = (msg.document.filename or "").strip().lower()
                    if mime == "application/pdf" or filename.endswith(".pdf"):
                        source_type = SourceType.pdf
                        media_id = msg.document.id
                        text = msg.document.caption
                    else:
                        unsupported = True
                else:
                    unsupported = True

                sender_name = contact_names.get(msg.from_phone.strip())
                if sender_name is None:
                    try:
                        sender_name = contact_names.get(rbac.normalize_phone(msg.from_phone))
                    except ValueError:
                        sender_name = None

                if settings.is_serverless:
                    await _bg_process_message(
                        sender_phone=msg.from_phone,
                        wamid=msg.id,
                        text=text,
                        source_type=source_type,
                        media_id=media_id,
                        unsupported=unsupported,
                        sender_name=sender_name,
                    )
                else:
                    background_tasks.add_task(
                        _bg_process_message,
                        sender_phone=msg.from_phone,
                        wamid=msg.id,
                        text=text,
                        source_type=source_type,
                        media_id=media_id,
                        unsupported=unsupported,
                        sender_name=sender_name,
                    )

    return {"status": "ok"}
