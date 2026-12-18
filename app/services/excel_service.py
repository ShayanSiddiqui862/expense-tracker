from __future__ import annotations

import asyncio
import calendar
import os
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any
from uuid import uuid4
from weakref import WeakKeyDictionary

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet
from sqlalchemy.orm import Session, joinedload

from app.config import settings
from app.database import utc_now
from app.models import ExpenseEntry, ExpenseStatus, SyncLog, SyncTrigger

_excel_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    WeakKeyDictionary()
)

TRANSACTIONS_HEADERS = [
    "Entry ID",
    "Date",
    "Employee",
    "Phone",
    "Project",
    "Purpose",
    "Category",
    "Currency",
    "Amount",
    "Source",
    "Logged At",
]
SUMMARY_HEADERS = ["Project", "Entry Count", "Total Amount"]

HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
HEADER_FILL = PatternFill(start_color="1E2666", end_color="1E2666", fill_type="solid")
DATA_FONT = Font(name="Calibri", size=11)


def get_excel_lock() -> asyncio.Lock:
    """Return a per-running-event-loop asyncio.Lock for Excel file writes."""
    loop = asyncio.get_running_loop()
    lock = _excel_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _excel_locks[loop] = lock
    return lock


def _style_worksheet(ws: Worksheet) -> None:
    """Apply standard Calibri styling, navy header, freeze panes, and column widths."""
    for cell in ws[1]:
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL

    for row in ws.iter_rows(min_row=2, max_row=ws.max_row, max_col=ws.max_column):
        for cell in row:
            cell.font = DATA_FONT

    ws.freeze_panes = "A2"

    for col_idx in range(1, ws.max_column + 1):
        col_letter = get_column_letter(col_idx)
        max_len = 0
        for row_idx in range(1, ws.max_row + 1):
            val = ws.cell(row=row_idx, column=col_idx).value
            length = len(str(val if val is not None else ""))
            if length > max_len:
                max_len = length
        width = max(12, min(45, max_len + 4))
        ws.column_dimensions[col_letter].width = width


def _prepare_transactions_sheet(wb: Workbook) -> Worksheet:
    """Ensure the Transactions sheet exists with expected headers and no default Sheet."""
    if "Transactions" in wb.sheetnames:
        tx_ws = wb["Transactions"]
    elif "Sheet" in wb.sheetnames:
        tx_ws = wb["Sheet"]
        tx_ws.title = "Transactions"
    else:
        tx_ws = wb.create_sheet(title="Transactions", index=0)

    if "Sheet" in wb.sheetnames and wb["Sheet"] is not tx_ws:
        del wb["Sheet"]

    if tx_ws.max_row == 0 or (
        tx_ws.max_row == 1
        and all(tx_ws.cell(row=1, column=i).value is None for i in range(1, len(TRANSACTIONS_HEADERS) + 1))
    ):
        for col_idx, header in enumerate(TRANSACTIONS_HEADERS, start=1):
            tx_ws.cell(row=1, column=col_idx, value=header)
    else:
        for col_idx, header in enumerate(TRANSACTIONS_HEADERS, start=1):
            if tx_ws.cell(row=1, column=col_idx).value != header:
                tx_ws.cell(row=1, column=col_idx, value=header)

    return tx_ws


def _rebuild_project_summary(wb: Workbook, tx_ws: Worksheet) -> Worksheet:
    """Rebuild Project Summary sheet with COUNTIF and SUMIF formulas."""
    if "Project Summary" in wb.sheetnames:
        del wb["Project Summary"]
    summary_ws = wb.create_sheet(title="Project Summary")

    for col_idx, header in enumerate(SUMMARY_HEADERS, start=1):
        summary_ws.cell(row=1, column=col_idx, value=header)

    projects: set[str] = set()
    for row_idx in range(2, tx_ws.max_row + 1):
        proj_val = tx_ws.cell(row=row_idx, column=5).value
        if proj_val is not None:
            proj_str = str(proj_val).strip()
            if proj_str:
                projects.add(proj_str)

    max_tx_row = max(tx_ws.max_row, 2)
    for row_idx, project_name in enumerate(sorted(projects), start=2):
        summary_ws.cell(row=row_idx, column=1, value=project_name)
        summary_ws.cell(
            row=row_idx,
            column=2,
            value=f"=COUNTIF(Transactions!$E$2:$E${max_tx_row}, A{row_idx})",
        )
        total_cell = summary_ws.cell(
            row=row_idx,
            column=3,
            value=f"=SUMIF(Transactions!$E$2:$E${max_tx_row}, A{row_idx}, Transactions!$I$2:$I${max_tx_row})",
        )
        total_cell.number_format = "#,##0.00"

    return summary_ws


def _write_month_workbook(target: Path, entries: list[ExpenseEntry]) -> None:
    """Load/create monthly workbook, append entries idempotently, style, and atomic-save."""
    target.parent.mkdir(parents=True, exist_ok=True)
    wb = load_workbook(target) if target.exists() else Workbook()
    temp_path = target.with_name(f".{target.stem}.{uuid4().hex}.tmp.xlsx")

    try:
        tx_ws = _prepare_transactions_sheet(wb)

        existing_ids: set[int] = set()
        for row_idx in range(2, tx_ws.max_row + 1):
            raw_id = tx_ws.cell(row=row_idx, column=1).value
            if raw_id is not None:
                try:
                    existing_ids.add(int(raw_id))
                except (TypeError, ValueError):
                    pass

        for entry in entries:
            if entry.id in existing_ids:
                continue
            user = entry.user
            amount_val = float(entry.amount) if entry.amount is not None else 0.0
            row_values = [
                entry.id,
                entry.expense_date.isoformat(),
                user.full_name if user else "",
                f"+{user.phone_number}" if user else "",
                entry.project or "",
                entry.purpose or "",
                entry.subpart or "",
                entry.currency,
                amount_val,
                entry.source_type.value,
                entry.created_at.strftime("%Y-%m-%d %H:%M UTC"),
            ]
            tx_ws.append(row_values)
            existing_ids.add(entry.id)

        for row_idx in range(2, tx_ws.max_row + 1):
            tx_ws.cell(row=row_idx, column=9).number_format = "#,##0.00"

        summary_ws = _rebuild_project_summary(wb, tx_ws)

        _style_worksheet(tx_ws)
        _style_worksheet(summary_ws)

        wb.save(temp_path)
        wb.close()
        os.replace(temp_path, target)
    finally:
        try:
            wb.close()
        except Exception:
            pass
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)


def _month_date_bounds(year: int, month: int) -> tuple[date, date]:
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def _fetch_validated_month_entries(db: Session, year: int, month: int) -> list[ExpenseEntry]:
    start_date, end_date = _month_date_bounds(year, month)
    return (
        db.query(ExpenseEntry)
        .options(joinedload(ExpenseEntry.user))
        .filter(
            ExpenseEntry.status == ExpenseStatus.validated,
            ExpenseEntry.expense_date >= start_date,
            ExpenseEntry.expense_date <= end_date,
        )
        .order_by(ExpenseEntry.expense_date.asc(), ExpenseEntry.id.asc())
        .all()
    )


async def build_month_sheet_from_db(
    db: Session,
    year: int,
    month: int,
    exports_dir: str | Path | None = None,
) -> Path | None:
    """Rebuild Expenses_YYYY_MM.xlsx from validated DB rows when local disk cache is empty."""
    async with get_excel_lock():
        entries = _fetch_validated_month_entries(db, year, month)
        if not entries:
            return None
        base_dir = Path(exports_dir if exports_dir is not None else settings.EXPORTS_DIR)
        target = base_dir / f"Expenses_{year:04d}_{month:02d}.xlsx"
        _write_month_workbook(target, entries)
        return target


async def sync_pending_entries(
    db: Session,
    triggered_by: SyncTrigger,
    triggered_by_phone: str | None = None,
    exports_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Batch-sync all validated, unsynced ExpenseEntry rows into monthly Excel workbooks."""
    async with get_excel_lock():
        entries: list[ExpenseEntry] = (
            db.query(ExpenseEntry)
            .options(joinedload(ExpenseEntry.user))
            .filter(
                ExpenseEntry.status == ExpenseStatus.validated,
                ExpenseEntry.synced_to_excel.is_(False),
            )
            .order_by(ExpenseEntry.expense_date.asc(), ExpenseEntry.id.asc())
            .all()
        )

        grouped: dict[str, list[ExpenseEntry]] = defaultdict(list)
        for entry in entries:
            grouped[entry.expense_date.strftime("%Y_%m")].append(entry)

        base_dir = Path(exports_dir if exports_dir is not None else settings.EXPORTS_DIR)
        written_paths: list[Path] = []
        filenames: list[str] = []

        for yyyy_mm in sorted(grouped.keys()):
            month_entries = grouped[yyyy_mm]
            target = base_dir / f"Expenses_{yyyy_mm}.xlsx"
            if not target.exists():
                year_str, month_str = yyyy_mm.split("_")
                month_entries = _fetch_validated_month_entries(
                    db, int(year_str), int(month_str)
                )
            _write_month_workbook(target, month_entries)
            written_paths.append(target)
            filenames.append(target.name)

        now_utc = utc_now()
        for entry in entries:
            entry.synced_to_excel = True
            entry.synced_at = now_utc

        sync_log = SyncLog(
            triggered_by=triggered_by,
            triggered_by_phone=triggered_by_phone,
            rows_synced=len(entries),
            excel_filename=", ".join(filenames) if filenames else "none",
            executed_at=now_utc,
        )
        db.add(sync_log)
        db.commit()

        return {
            "rows_synced": len(entries),
            "files": [str(p) for p in written_paths],
        }
