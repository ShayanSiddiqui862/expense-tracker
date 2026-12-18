from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from sqlalchemy.orm import Session, joinedload

from app.config import settings
from app.database import local_today, utc_now
from app.models import ExpenseEntry, ExpenseStatus, SyncTrigger, User, UserRole
from app.services import excel_service, rbac, whatsapp

_EXACT_COMMANDS = {
    "daily update",
    "pending status",
    "sync now",
    "update excel",
    "list users",
}
_PREFIX_COMMANDS = (
    "get sheet",
    "add user",
    "remove user",
)


def _normalize_command(text: str | None) -> str:
    return " ".join((text or "").strip().split()).lower()


def is_manager_or_admin_command(text: str | None) -> bool:
    """Return True if text matches any deterministic manager or admin command."""
    lower = _normalize_command(text)
    if not lower:
        return False
    if lower in _EXACT_COMMANDS:
        return True
    for prefix in _PREFIX_COMMANDS:
        if lower == prefix or lower.startswith(f"{prefix} "):
            return True
    return False


def _format_entry_display(entry: ExpenseEntry) -> str:
    if entry.amount is not None:
        return f"{entry.amount:.2f} {entry.currency}"
    raw = (entry.raw_input or "").strip()
    return raw[:80] if raw else "Amount missing"


async def handle_command(db: Session, user: User, text: str) -> None:
    """Execute deterministic zero-token manager or admin commands."""
    from app.services.state_machine import get_missing_fields

    cleaned = " ".join((text or "").strip().split())
    lower = cleaned.lower()

    if lower == "daily update":
        today = local_today()
        validated_today: list[ExpenseEntry] = (
            db.query(ExpenseEntry)
            .filter(
                ExpenseEntry.status == ExpenseStatus.validated,
                ExpenseEntry.expense_date == today,
            )
            .order_by(ExpenseEntry.id.asc())
            .all()
        )

        totals: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal("0.00"))
        for entry in validated_today:
            proj = (entry.project or "Unassigned").strip() or "Unassigned"
            amt = entry.amount if entry.amount is not None else Decimal("0.00")
            totals[(proj, entry.currency)] += amt

        unsynced_count = (
            db.query(ExpenseEntry)
            .filter(
                ExpenseEntry.status == ExpenseStatus.validated,
                ExpenseEntry.synced_to_excel.is_(False),
            )
            .count()
        )

        pending_drafts: list[ExpenseEntry] = (
            db.query(ExpenseEntry)
            .join(User, ExpenseEntry.user_id == User.id)
            .options(joinedload(ExpenseEntry.user))
            .filter(ExpenseEntry.status == ExpenseStatus.awaiting_details)
            .order_by(ExpenseEntry.created_at.asc(), ExpenseEntry.id.asc())
            .all()
        )

        lines = [
            f"Daily Expense Update ({today.isoformat()})",
            f"Validated Today: {len(validated_today)} entry(s) | Pending Sync: {unsynced_count}",
        ]
        if totals:
            lines.append("Totals by Project:")
            for (proj, curr) in sorted(totals.keys()):
                lines.append(f"- {proj}: {totals[(proj, curr)]:.2f} {curr}")
        else:
            lines.append("Totals by Project: None today")

        lines.append(f"Incomplete / Overdue Drafts ({len(pending_drafts)}):")
        if pending_drafts:
            for draft in pending_drafts:
                missing = ", ".join(get_missing_fields(draft))
                u = draft.user
                lines.append(
                    f"- {u.full_name} (+{u.phone_number}): {_format_entry_display(draft)} | Missing: {missing}"
                )
        else:
            lines.append("- None")

        await whatsapp.send_text(user.phone_number, "\n".join(lines))
        return

    if lower == "pending status":
        pending_drafts = (
            db.query(ExpenseEntry)
            .join(User, ExpenseEntry.user_id == User.id)
            .options(joinedload(ExpenseEntry.user))
            .filter(ExpenseEntry.status == ExpenseStatus.awaiting_details)
            .order_by(ExpenseEntry.created_at.asc(), ExpenseEntry.id.asc())
            .all()
        )
        if not pending_drafts:
            await whatsapp.send_text(user.phone_number, "No pending expense drafts.")
            return

        now_utc = utc_now()
        lines = [f"Pending Expense Drafts ({len(pending_drafts)}):"]
        for draft in pending_drafts:
            u = draft.user
            age_hours = max(0.0, (now_utc - draft.created_at).total_seconds() / 3600.0)
            missing = ", ".join(get_missing_fields(draft))
            lines.append(
                f"- {u.full_name} (+{u.phone_number}): {_format_entry_display(draft)} | "
                f"Age: {age_hours:.1f}h | Missing: {missing}"
            )
        await whatsapp.send_text(user.phone_number, "\n".join(lines))
        return

    if lower in {"sync now", "update excel"}:
        result = await excel_service.sync_pending_entries(
            db,
            triggered_by=SyncTrigger.manager_manual,
            triggered_by_phone=user.phone_number,
        )
        rows_synced = int(result.get("rows_synced", 0))
        files: list[str] = list(result.get("files") or [])

        if rows_synced == 0 or not files:
            await whatsapp.send_text(
                user.phone_number,
                "0 pending validated entries to sync.",
            )
            return

        file_names = ", ".join(Path(f).name for f in files)
        await whatsapp.send_text(
            user.phone_number,
            f"Synced {rows_synced} validated entry(s) to {file_names}.",
        )
        for file_path in files:
            await whatsapp.upload_and_send_document(
                user.phone_number,
                file_path,
                caption=f"Updated {Path(file_path).name}",
            )
        return

    if lower == "get sheet" or lower.startswith("get sheet "):
        arg = cleaned[len("get sheet") :].strip()
        if not arg:
            yyyy_mm = local_today().strftime("%Y-%m")
        else:
            m = re.fullmatch(r"(\d{4})[-_](\d{2})", arg)
            if not m or not (1 <= int(m.group(2)) <= 12):
                await whatsapp.send_text(
                    user.phone_number,
                    "Usage: get sheet [YYYY-MM]",
                )
                return
            yyyy_mm = f"{m.group(1)}-{m.group(2)}"

        target = Path(settings.EXPORTS_DIR) / f"Expenses_{yyyy_mm.replace('-', '_')}.xlsx"
        if not target.is_file():
            yr, mo = (int(part) for part in yyyy_mm.split("-"))
            rebuilt = await excel_service.build_month_sheet_from_db(db, yr, mo)
            if rebuilt is not None:
                target = rebuilt
        if target.is_file():
            await whatsapp.upload_and_send_document(
                user.phone_number,
                target,
                caption=f"Expense sheet for {yyyy_mm}",
            )
        else:
            await whatsapp.send_text(
                user.phone_number,
                f"No Excel sheet found for {yyyy_mm}.",
            )
        return

    # Admin-only commands below
    if lower == "add user" or lower.startswith("add user "):
        if user.role != UserRole.admin:
            await whatsapp.send_text(user.phone_number, "Access denied: Admin role required.")
            return

        parts = cleaned.split(None, 4)
        if len(parts) < 5:
            await whatsapp.send_text(
                user.phone_number,
                "Usage: add user <phone> <employee|manager|admin> <full name>",
            )
            return

        _, _, raw_phone, raw_role, full_name = parts
        role_lower = raw_role.strip().lower()
        if role_lower not in {"employee", "manager", "admin"}:
            await whatsapp.send_text(
                user.phone_number,
                "Invalid role. Allowed roles: employee, manager, admin.",
            )
            return

        try:
            norm_phone = rbac.normalize_phone(raw_phone)
        except ValueError:
            await whatsapp.send_text(
                user.phone_number,
                "Invalid phone number. Provide an E.164 number (7-15 digits).",
            )
            return

        clean_name = full_name.strip()
        if not clean_name:
            await whatsapp.send_text(
                user.phone_number,
                "Usage: add user <phone> <employee|manager|admin> <full name>",
            )
            return

        existing = db.query(User).filter(User.phone_number == norm_phone).first()
        if existing is not None:
            existing.full_name = clean_name[:120]
            existing.role = UserRole(role_lower)
            existing.is_active = True
        else:
            db.add(
                User(
                    phone_number=norm_phone,
                    full_name=clean_name[:120],
                    role=UserRole(role_lower),
                    is_active=True,
                )
            )
        db.commit()
        await whatsapp.send_text(
            user.phone_number,
            f"User saved: {clean_name} (+{norm_phone}) as {role_lower}.",
        )
        return

    if lower == "remove user" or lower.startswith("remove user "):
        if user.role != UserRole.admin:
            await whatsapp.send_text(user.phone_number, "Access denied: Admin role required.")
            return

        parts = cleaned.split()
        if len(parts) != 3:
            await whatsapp.send_text(user.phone_number, "Usage: remove user <phone>")
            return

        try:
            norm_phone = rbac.normalize_phone(parts[2])
        except ValueError:
            await whatsapp.send_text(
                user.phone_number,
                "Invalid phone number. Provide an E.164 number (7-15 digits).",
            )
            return

        if norm_phone == user.phone_number:
            await whatsapp.send_text(
                user.phone_number,
                "Cannot deactivate your own admin account.",
            )
            return

        target_user = db.query(User).filter(User.phone_number == norm_phone).first()
        if target_user is None:
            await whatsapp.send_text(
                user.phone_number,
                f"User not found for +{norm_phone}.",
            )
            return

        target_user.is_active = False
        db.commit()
        await whatsapp.send_text(
            user.phone_number,
            f"User deactivated: {target_user.full_name} (+{norm_phone}).",
        )
        return

    if lower == "list users":
        if user.role != UserRole.admin:
            await whatsapp.send_text(user.phone_number, "Access denied: Admin role required.")
            return

        users = db.query(User).order_by(User.id.asc()).all()
        if not users:
            await whatsapp.send_text(user.phone_number, "No users registered.")
            return

        lines = [f"Registered Users ({len(users)}):"]
        for u in users:
            status_label = "active" if u.is_active else "inactive"
            lines.append(
                f"- {u.full_name} (+{u.phone_number}) | {u.role.value} | {status_label}"
            )
        await whatsapp.send_text(user.phone_number, "\n".join(lines))
        return
