from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import openpyxl
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    ExpenseEntry,
    ExpenseStatus,
    SourceType,
    SyncLog,
    SyncTrigger,
    User,
)
from app.services import excel_service, state_machine, whatsapp


@pytest.mark.asyncio
async def test_excel_batch_sync_creates_styled_workbook_and_flips_db_flags(
    db_session: Session,
    seed_users: dict[str, User],
    isolated_env: dict[str, Any],
) -> None:
    emp = seed_users["employee"]
    emp_b = seed_users["employee_b"]
    exports_dir: Path = isolated_env["exports_dir"]
    target_date = date(2026, 5, 15)

    v1 = ExpenseEntry(
        user_id=emp.id,
        wamid="wamid-xls-1",
        amount=Decimal("450.00"),
        currency="USD",
        expense_date=target_date,
        project="Project Alpha",
        purpose="Site cables",
        subpart="Civil",
        source_type=SourceType.text,
        status=ExpenseStatus.validated,
        synced_to_excel=False,
    )
    v2 = ExpenseEntry(
        user_id=emp_b.id,
        wamid="wamid-xls-2",
        amount=Decimal("1250.50"),
        currency="USD",
        expense_date=target_date,
        project="Project Beta",
        purpose="Router",
        subpart="Network",
        source_type=SourceType.pdf,
        status=ExpenseStatus.validated,
        synced_to_excel=False,
    )
    incomplete = ExpenseEntry(
        user_id=emp_b.id,
        wamid="wamid-xls-3",
        amount=Decimal("200.00"),
        currency="USD",
        expense_date=target_date,
        source_type=SourceType.text,
        status=ExpenseStatus.awaiting_details,
        synced_to_excel=False,
    )
    cancelled = ExpenseEntry(
        user_id=emp.id,
        wamid="wamid-xls-4",
        amount=Decimal("99.00"),
        currency="USD",
        expense_date=target_date,
        project="CancelledProj",
        purpose="Old",
        subpart="Misc",
        source_type=SourceType.text,
        status=ExpenseStatus.cancelled,
        synced_to_excel=False,
    )
    db_session.add_all([v1, v2, incomplete, cancelled])
    db_session.commit()

    result = await excel_service.sync_pending_entries(
        db_session,
        triggered_by=SyncTrigger.cron_24h,
    )
    assert result["rows_synced"] == 2
    assert len(result["files"]) == 1

    xlsx_path = exports_dir / "Expenses_2026_05.xlsx"
    assert xlsx_path.exists()
    assert list(exports_dir.glob("*.tmp.xlsx")) == []

    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    try:
        assert wb.sheetnames == ["Transactions", "Project Summary"]
        assert "Sheet" not in wb.sheetnames

        tx_ws = wb["Transactions"]
        expected_headers = [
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
        assert [c.value for c in tx_ws[1]] == expected_headers
        assert tx_ws.max_row == 3

        exported_ids = {tx_ws.cell(row=r, column=1).value for r in range(2, tx_ws.max_row + 1)}
        assert exported_ids == {v1.id, v2.id}
        assert incomplete.id not in exported_ids
        assert cancelled.id not in exported_ids

        # Styling checks on both sheets.
        for ws in (tx_ws, wb["Project Summary"]):
            assert ws.freeze_panes == "A2"
            for cell in ws[1]:
                assert cell.font.name == "Calibri"
                assert cell.font.bold is True
                assert (cell.font.color.rgb or "").endswith("FFFFFF")
                assert cell.fill.fill_type == "solid"
                assert (cell.fill.start_color.rgb or "").endswith("1E2666")

        for r in range(2, tx_ws.max_row + 1):
            assert tx_ws.cell(row=r, column=1).font.name == "Calibri"
            assert tx_ws.cell(row=r, column=9).number_format == "#,##0.00"

        sum_ws = wb["Project Summary"]
        assert [c.value for c in sum_ws[1]] == ["Project", "Entry Count", "Total Amount"]
        assert sum_ws.max_row == 3
        assert sum_ws["A2"].value == "Project Alpha"
        assert sum_ws["A3"].value == "Project Beta"
        assert str(sum_ws["B2"].value).startswith("=COUNTIF(Transactions!$E$2:$E$3")
        assert str(sum_ws["C2"].value).startswith("=SUMIF(Transactions!$E$2:$E$3")
        assert sum_ws["C2"].number_format == "#,##0.00"
    finally:
        wb.close()

    # DB state assertions.
    db_session.refresh(v1)
    db_session.refresh(v2)
    db_session.refresh(incomplete)
    assert v1.synced_to_excel is True
    assert v1.synced_at is not None
    assert v2.synced_to_excel is True
    assert v2.synced_at is not None
    assert incomplete.synced_to_excel is False

    log = db_session.query(SyncLog).one()
    assert log.triggered_by == SyncTrigger.cron_24h
    assert log.rows_synced == 2
    assert "Expenses_2026_05.xlsx" in log.excel_filename

    # Re-running sync with no new validated entries is a clean no-op.
    second = await excel_service.sync_pending_entries(
        db_session,
        triggered_by=SyncTrigger.cron_24h,
    )
    assert second == {"rows_synced": 0, "files": []}

    # Adding a 3rd validated entry appends cleanly without duplicating rows 1-2.
    v3 = ExpenseEntry(
        user_id=emp.id,
        wamid="wamid-xls-5",
        amount=Decimal("80.00"),
        currency="USD",
        expense_date=target_date,
        project="Project Alpha",
        purpose="Tape",
        subpart="Civil",
        source_type=SourceType.text,
        status=ExpenseStatus.validated,
        synced_to_excel=False,
    )
    db_session.add(v3)
    db_session.commit()

    third = await excel_service.sync_pending_entries(
        db_session,
        triggered_by=SyncTrigger.manager_manual,
        triggered_by_phone=seed_users["manager"].phone_number,
    )
    assert third["rows_synced"] == 1

    wb2 = openpyxl.load_workbook(xlsx_path, data_only=False)
    try:
        assert wb2["Transactions"].max_row == 4
        assert str(wb2["Project Summary"]["C2"].value).startswith(
            "=SUMIF(Transactions!$E$2:$E$4"
        )
    finally:
        wb2.close()


@pytest.mark.asyncio
async def test_stateless_excel_rebuild_after_ephemeral_disk_wipe(
    db_session: Session,
    seed_users: dict[str, User],
    isolated_env: dict[str, Any],
) -> None:
    """Serverless cold starts with an empty /tmp/exports still produce complete monthly workbooks."""
    emp = seed_users["employee"]
    mgr = seed_users["manager"]
    exports_dir: Path = isolated_env["exports_dir"]
    target_date = date(2026, 8, 10)

    e1 = ExpenseEntry(
        user_id=emp.id,
        wamid="wamid-sl-1",
        amount=Decimal("100.00"),
        currency="USD",
        expense_date=target_date,
        project="Norton",
        purpose="Wiring",
        subpart="Electrical",
        source_type=SourceType.text,
        status=ExpenseStatus.validated,
        synced_to_excel=True,
    )
    e2 = ExpenseEntry(
        user_id=emp.id,
        wamid="wamid-sl-2",
        amount=Decimal("250.00"),
        currency="USD",
        expense_date=target_date,
        project="Norton",
        purpose="Cables",
        subpart="Electrical",
        source_type=SourceType.text,
        status=ExpenseStatus.validated,
        synced_to_excel=False,
    )
    db_session.add_all([e1, e2])
    db_session.commit()

    # Simulate ephemeral /tmp wipe: no .xlsx exists on disk yet.
    assert list(exports_dir.glob("*.xlsx")) == []

    # sync_pending_entries must hydrate BOTH e1 (already synced) and e2 (new) into the rebuilt sheet.
    res = await excel_service.sync_pending_entries(
        db_session, triggered_by=SyncTrigger.manager_manual
    )
    assert res["rows_synced"] == 1
    xlsx_path = exports_dir / "Expenses_2026_08.xlsx"
    assert xlsx_path.is_file()

    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    try:
        assert wb["Transactions"].max_row == 3  # header + e1 + e2
    finally:
        wb.close()

    # Wipe disk again and verify `get sheet 2026-08` rebuilds from DB and dispatches the document.
    xlsx_path.unlink()
    assert not xlsx_path.exists()
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=mgr.phone_number,
        wamid="wamid-sl-getsheet",
        text="get sheet 2026-08",
    )
    doc_msgs = [m for m in whatsapp.get_outbox() if m["message_type"] == "document"]
    assert len(doc_msgs) == 1
    assert xlsx_path.is_file()


def test_vercel_root_cron_endpoints_and_inline_webhook(
    client: TestClient,
    db_session: Session,
    seed_users: dict[str, User],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Root status endpoint
    r_root = client.get("/")
    assert r_root.status_code == 200
    assert r_root.json()["status"] == "ok"

    # Cron endpoints fail closed when CRON_SECRET is unset or wrong
    monkeypatch.setattr(settings, "CRON_SECRET", "")
    assert client.get("/cron/overdue-sweep").status_code == 403
    assert client.post("/cron/daily-sync").status_code == 403

    monkeypatch.setattr(settings, "CRON_SECRET", "super-cron-secret")
    assert client.get("/cron/overdue-sweep?secret=wrong").status_code == 403

    # Valid Bearer header and query param succeed
    r_od = client.get(
        "/cron/overdue-sweep",
        headers={"Authorization": "Bearer super-cron-secret"},
    )
    assert r_od.status_code == 200
    assert r_od.json()["status"] == "ok"

    r_daily = client.post("/cron/daily-sync?secret=super-cron-secret")
    assert r_daily.status_code == 200
    assert r_daily.json()["status"] == "ok"

    # Vercel serverless mode (VERCEL=1) executes webhook inline before returning 200
    monkeypatch.setenv("VERCEL", "1")
    emp = seed_users["employee"]
    whatsapp.clear_outbox()
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "entry-v-1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messages": [
                                {
                                    "id": "wamid-vercel-inline-1",
                                    "from": emp.phone_number,
                                    "type": "text",
                                    "text": {"body": "450Rs, Norton, wiring, Electrical"},
                                }
                            ]
                        },
                    }
                ],
            }
        ],
    }
    r_wh = client.post("/webhook", json=payload)
    assert r_wh.status_code == 200
    assert len(whatsapp.get_outbox()) == 1
    assert "Validated: 450.00 PKR for Norton" in (whatsapp.get_outbox()[0]["body"] or "")
