from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

import app.database as database
from app.config import settings
from app.services import overdue_service, scheduler

router = APIRouter(prefix="/cron", tags=["cron"])


def _verify_cron_secret(
    request: Request,
    secret: str | None = Query(default=None),
) -> None:
    """Verify CRON_SECRET via Authorization: Bearer <secret> or ?secret=<secret>. Fails closed."""
    configured = (settings.CRON_SECRET or "").strip()
    if not configured:
        raise HTTPException(status_code=403, detail="Cron endpoints disabled")

    provided = ""
    auth_header = (request.headers.get("Authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        provided = auth_header[7:].strip()
    elif secret:
        provided = secret.strip()

    if not provided or not hmac.compare_digest(provided, configured):
        raise HTTPException(status_code=403, detail="Invalid cron secret")


@router.api_route("/overdue-sweep", methods=["GET", "POST"])
async def trigger_overdue_sweep(
    request: Request,
    secret: str | None = Query(default=None),
    db: Session = Depends(database.get_db),
) -> dict[str, Any]:
    """Run the 24-hour overdue draft escalation sweep (for Vercel Cron / external cron)."""
    _verify_cron_secret(request, secret)
    alerts = await overdue_service.notify_overdue_drafts(db)
    return {"status": "ok", "alerts_count": len(alerts)}


@router.api_route("/daily-sync", methods=["GET", "POST"])
async def trigger_daily_sync(
    request: Request,
    secret: str | None = Query(default=None),
) -> dict[str, Any]:
    """Run the daily Excel batch sync and dispatch to managers/admins."""
    _verify_cron_secret(request, secret)
    await scheduler.run_daily_batch_job()
    return {"status": "ok"}
