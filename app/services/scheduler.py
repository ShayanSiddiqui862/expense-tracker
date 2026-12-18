from __future__ import annotations

import logging
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy.orm import joinedload

import app.database as database
from app.config import settings
from app.models import ExpenseEntry, ExpenseStatus, SyncTrigger, User
from app.services import excel_service, overdue_service, rbac, whatsapp

logger = logging.getLogger(__name__)

scheduler = AsyncIOScheduler()


def _resolve_timezone() -> ZoneInfo | str:
    try:
        return ZoneInfo(settings.TIMEZONE)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        logger.warning("Invalid TIMEZONE %r; falling back to UTC.", settings.TIMEZONE)
        return "UTC"


async def run_daily_batch_job() -> None:
    """Run overdue escalation, daily Excel batch sync, and manager summary dispatch."""
    db = database.SessionLocal()
    try:
        await overdue_service.notify_overdue_drafts(db)
        sync_result = await excel_service.sync_pending_entries(
            db, triggered_by=SyncTrigger.cron_24h
        )

        rows_synced = int(sync_result.get("rows_synced", 0))
        files = [Path(f).name for f in (sync_result.get("files") or [])]
        files_label = ", ".join(files) if files else "none"

        pending_drafts: list[ExpenseEntry] = (
            db.query(ExpenseEntry)
            .join(User, ExpenseEntry.user_id == User.id)
            .options(joinedload(ExpenseEntry.user))
            .filter(ExpenseEntry.status == ExpenseStatus.awaiting_details)
            .order_by(ExpenseEntry.created_at.asc(), ExpenseEntry.id.asc())
            .all()
        )

        lines = [
            f"Daily Expense Batch Summary ({database.local_today().isoformat()})",
            f"Synced to Excel: {rows_synced} entry(s) ({files_label})",
            f"Unresolved Pending Drafts: {len(pending_drafts)}",
        ]
        for draft in pending_drafts:
            u = draft.user
            amt_label = (
                f"{draft.amount:.2f} {draft.currency}"
                if draft.amount is not None
                else ((draft.raw_input or "")[:40].strip() or "Amount missing")
            )
            lines.append(f"- {u.full_name} (+{u.phone_number}): {amt_label}")

        summary_message = "\n".join(lines)
        managers = rbac.get_active_managers_and_admins(db)
        use_template = (
            not settings.DRY_RUN_WHATSAPP
            and bool((settings.WHATSAPP_DAILY_TEMPLATE_NAME or "").strip())
        )

        for mgr in managers:
            if use_template:
                await whatsapp.send_template(
                    mgr.phone_number,
                    settings.WHATSAPP_DAILY_TEMPLATE_NAME,
                    [summary_message],
                )
            else:
                await whatsapp.send_text(mgr.phone_number, summary_message)
    finally:
        db.close()


async def run_overdue_sweep_job() -> None:
    """Periodic sweep for unanswered awaiting_details drafts past threshold."""
    db = database.SessionLocal()
    try:
        await overdue_service.notify_overdue_drafts(db)
    finally:
        db.close()


def start_scheduler() -> None:
    """Configure and start APScheduler jobs if not already running."""
    tz = _resolve_timezone()
    scheduler.add_job(
        run_daily_batch_job,
        trigger=CronTrigger(
            hour=settings.BATCH_SYNC_HOUR,
            minute=settings.BATCH_SYNC_MINUTE,
            timezone=tz,
        ),
        id="daily_batch_sync",
        replace_existing=True,
    )
    scheduler.add_job(
        run_overdue_sweep_job,
        trigger=IntervalTrigger(minutes=settings.OVERDUE_CHECK_INTERVAL_MINUTES),
        id="overdue_sweep",
        replace_existing=True,
    )
    if not scheduler.running:
        scheduler.start()


def shutdown_scheduler() -> None:
    """Gracefully shut down APScheduler if running."""
    if scheduler.running:
        scheduler.shutdown(wait=False)
