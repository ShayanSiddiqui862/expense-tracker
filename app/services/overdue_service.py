from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session, joinedload

from app.config import settings
from app.database import to_naive_utc, utc_now
from app.models import ExpenseEntry, ExpenseStatus, User
from app.services import rbac, whatsapp
from app.services.state_machine import get_missing_fields

logger = logging.getLogger(__name__)


async def notify_overdue_drafts(
    db: Session,
    now_utc: datetime | None = None,
) -> list[dict[str, Any]]:
    """Find unanswered awaiting_details drafts past threshold and alert active managers/admins."""
    current_utc = to_naive_utc(now_utc) if now_utc is not None else utc_now()
    cutoff = current_utc - timedelta(hours=settings.OVERDUE_THRESHOLD_HOURS)

    overdue_entries: list[ExpenseEntry] = (
        db.query(ExpenseEntry)
        .join(User, ExpenseEntry.user_id == User.id)
        .options(joinedload(ExpenseEntry.user))
        .filter(
            ExpenseEntry.status == ExpenseStatus.awaiting_details,
            ExpenseEntry.created_at <= cutoff,
            ExpenseEntry.overdue_notified_at.is_(None),
            User.is_active.is_(True),
        )
        .order_by(ExpenseEntry.created_at.asc(), ExpenseEntry.id.asc())
        .all()
    )

    if not overdue_entries:
        return []

    managers = rbac.get_active_managers_and_admins(db)
    if not managers:
        logger.warning(
            "Found %d overdue expense draft(s), but no active managers/admins exist; skipping notification stamp.",
            len(overdue_entries),
        )
        return []

    alerts: list[dict[str, Any]] = []
    blocks: list[str] = []

    for entry in overdue_entries:
        user = entry.user
        missing = get_missing_fields(entry)
        entry_display = (
            f"{entry.amount:.2f} {entry.currency}"
            if entry.amount is not None
            else ((entry.raw_input or "")[:80].strip() or "Amount missing")
        )
        submitted_str = entry.created_at.strftime("%Y-%m-%d %H:%M UTC")

        blocks.append(
            "\n".join(
                [
                    "⚠️ Unanswered Expense Alert (24h+ Overdue)",
                    f"- Employee: {user.full_name} (+{user.phone_number})",
                    f"- Entry: {entry_display} (submitted {submitted_str})",
                    f"- Missing Details: {', '.join(missing)}",
                    "- Status: Held out of Excel until details are provided.",
                ]
            )
        )

        alerts.append(
            {
                "entry_id": entry.id,
                "employee_name": user.full_name,
                "employee_phone": user.phone_number,
                "entry_display": entry_display,
                "submitted_at": entry.created_at,
                "missing_fields": missing,
                "notified_at": current_utc,
            }
        )

    consolidated_message = "\n\n".join(blocks)
    use_template = (
        not settings.DRY_RUN_WHATSAPP
        and bool((settings.WHATSAPP_OVERDUE_TEMPLATE_NAME or "").strip())
    )

    for mgr in managers:
        if use_template:
            await whatsapp.send_template(
                mgr.phone_number,
                settings.WHATSAPP_OVERDUE_TEMPLATE_NAME,
                [consolidated_message],
            )
        else:
            await whatsapp.send_text(mgr.phone_number, consolidated_message)

    for entry in overdue_entries:
        entry.overdue_notified_at = current_utc

    db.commit()
    return alerts
