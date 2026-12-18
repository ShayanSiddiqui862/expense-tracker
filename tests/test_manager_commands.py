from __future__ import annotations

from pathlib import Path
from typing import Any

import openpyxl
import pytest
from sqlalchemy.orm import Session

from app.database import local_today
from app.models import ExpenseEntry, SyncLog, SyncTrigger, User
from app.services import state_machine, whatsapp
from tests.conftest import LLMSpy


@pytest.mark.asyncio
async def test_daily_update_pending_status_sync_now_and_get_sheet(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
    isolated_env: dict[str, Any],
) -> None:
    emp = seed_users["employee"]
    emp_b = seed_users["employee_b"]
    mgr = seed_users["manager"]
    exports_dir: Path = isolated_env["exports_dir"]

    # Sync now when 0 pending validated entries exist -> text notice, no document sent.
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=mgr.phone_number,
        wamid="wamid-mgr-empty-sync",
        text="sync now",
    )
    outbox_empty = whatsapp.get_outbox()
    assert len(outbox_empty) == 1
    assert outbox_empty[0]["message_type"] == "text"
    assert "0 pending validated entries" in (outbox_empty[0]["body"] or "")
    assert list(exports_dir.glob("*.xlsx")) == []
    assert llm_spy.call_count == 0

    # Stage 1 validated entry for Employee A and 1 incomplete entry for Employee B.
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-mc-a1",
        text="450$",
    )
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-mc-a2",
        text="1. Alpha\n2. Cables\n3. Civil",
    )
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp_b.phone_number,
        wamid="wamid-mc-b1",
        text="200$",
    )
    whatsapp.clear_outbox()

    # Manager calls `daily update` -> staged totals + incomplete draft details, 0 LLM tokens.
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=mgr.phone_number,
        wamid="wamid-mc-daily",
        text="daily update",
    )
    daily_body = whatsapp.get_outbox()[0]["body"] or ""
    assert "Alpha" in daily_body
    assert "450.00" in daily_body
    assert emp_b.full_name in daily_body
    assert f"+{emp_b.phone_number}" in daily_body
    assert "200.00 USD" in daily_body
    assert llm_spy.call_count == 0

    # Manager calls `pending status` -> lists Employee B's awaiting_details draft.
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=mgr.phone_number,
        wamid="wamid-mc-pending",
        text="pending status",
    )
    pending_body = whatsapp.get_outbox()[0]["body"] or ""
    assert emp_b.full_name in pending_body
    assert f"+{emp_b.phone_number}" in pending_body
    assert "200.00 USD" in pending_body
    assert "Project, Purpose, Category" in pending_body
    assert llm_spy.call_count == 0

    # Manager calls `sync now` -> generates .xlsx and dispatches document to manager.
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=mgr.phone_number,
        wamid="wamid-mc-sync",
        text="sync now",
    )
    assert llm_spy.call_count == 0

    outbox_sync = whatsapp.get_outbox()
    doc_msgs = [m for m in outbox_sync if m["message_type"] == "document"]
    assert len(doc_msgs) == 1
    assert doc_msgs[0]["to_phone"] == mgr.phone_number

    expected_name = f"Expenses_{local_today().strftime('%Y_%m')}.xlsx"
    xlsx_path = Path(doc_msgs[0]["file_path"])
    assert xlsx_path.name == expected_name
    assert xlsx_path.exists()

    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    try:
        tx_ws = wb["Transactions"]
        assert tx_ws.max_row == 2
        assert tx_ws.cell(row=2, column=3).value == emp.full_name
        assert tx_ws.cell(row=2, column=9).value == 450.0
    finally:
        wb.close()

    # Check SyncLog and synced_to_excel flags.
    sync_log = (
        db_session.query(SyncLog)
        .filter(SyncLog.rows_synced > 0)
        .order_by(SyncLog.id.desc())
        .one()
    )
    assert sync_log.triggered_by == SyncTrigger.manager_manual
    assert sync_log.triggered_by_phone == mgr.phone_number
    assert sync_log.rows_synced == 1

    emp_a_entry = db_session.query(ExpenseEntry).filter(ExpenseEntry.user_id == emp.id).one()
    emp_b_entry = db_session.query(ExpenseEntry).filter(ExpenseEntry.user_id == emp_b.id).one()
    assert emp_a_entry.synced_to_excel is True
    assert emp_b_entry.synced_to_excel is False

    # Manager calls `get sheet` -> sends current month's .xlsx.
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=mgr.phone_number,
        wamid="wamid-mc-getsheet-1",
        text="get sheet",
    )
    get_doc_msgs = [m for m in whatsapp.get_outbox() if m["message_type"] == "document"]
    assert len(get_doc_msgs) == 1
    assert Path(get_doc_msgs[0]["file_path"]) == xlsx_path

    # Manager calls `get sheet 1999-01` -> static missing-file response.
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=mgr.phone_number,
        wamid="wamid-mc-getsheet-2",
        text="get sheet 1999-01",
    )
    assert "No Excel sheet found for 1999-01." in (whatsapp.get_outbox()[0]["body"] or "")
    assert llm_spy.call_count == 0
