from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import ExpenseEntry, ExpenseStatus, SyncTrigger, User
from app.services import excel_service, overdue_service, state_machine, whatsapp
from tests.conftest import LLMSpy


@pytest.mark.asyncio
async def test_overdue_escalation_23h_24_1h_25h_and_kept_out_of_excel(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
    isolated_env: dict[str, Any],
) -> None:
    emp = seed_users["employee"]
    mgr = seed_users["manager"]
    admin = seed_users["admin"]
    exports_dir: Path = isolated_env["exports_dir"]

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-overdue-1",
        text="450$",
    )
    entry = db_session.query(ExpenseEntry).filter(ExpenseEntry.user_id == emp.id).one()
    assert entry.status == ExpenseStatus.awaiting_details
    assert entry.overdue_notified_at is None
    whatsapp.clear_outbox()

    # Sweep at +23h -> 0 alerts.
    alerts_23h = await overdue_service.notify_overdue_drafts(
        db_session,
        now_utc=entry.created_at + timedelta(hours=23),
    )
    assert alerts_23h == []
    assert whatsapp.get_outbox() == []
    db_session.refresh(entry)
    assert entry.overdue_notified_at is None

    # Sweep at +24.1h -> consolidated alert sent to active manager & admin, stamps overdue_notified_at.
    t_24_1 = entry.created_at + timedelta(hours=24.1)
    alerts_24_1 = await overdue_service.notify_overdue_drafts(
        db_session,
        now_utc=t_24_1,
    )
    assert len(alerts_24_1) == 1
    assert alerts_24_1[0]["missing_fields"] == ["Project", "Purpose", "Category"]

    outbox = whatsapp.get_outbox()
    recipients = {msg["to_phone"] for msg in outbox}
    assert recipients == {mgr.phone_number, admin.phone_number}

    for msg in outbox:
        body = msg["body"] or ""
        assert emp.full_name in body
        assert f"+{emp.phone_number}" in body
        assert "450.00 USD" in body
        assert "Project, Purpose, Category" in body
        assert "Held out of Excel" in body

    db_session.refresh(entry)
    assert entry.overdue_notified_at == t_24_1
    assert llm_spy.call_count == 0

    # Incomplete row must stay out of Excel even if batch sync runs.
    sync_result = await excel_service.sync_pending_entries(
        db_session,
        triggered_by=SyncTrigger.cron_24h,
    )
    assert sync_result["rows_synced"] == 0
    assert list(exports_dir.glob("*.xlsx")) == []

    # Second sweep at +25h -> 0 duplicate alerts.
    whatsapp.clear_outbox()
    alerts_25h = await overdue_service.notify_overdue_drafts(
        db_session,
        now_utc=entry.created_at + timedelta(hours=25),
    )
    assert alerts_25h == []
    assert whatsapp.get_outbox() == []


@pytest.mark.asyncio
async def test_partial_reply_overdue_alerts_only_remaining_missing_fields(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
) -> None:
    emp_b = seed_users["employee_b"]

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp_b.phone_number,
        wamid="wamid-partial-od-1",
        text="120$",
    )
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp_b.phone_number,
        wamid="wamid-partial-od-2",
        text="Project: Alpha",
    )
    entry = db_session.query(ExpenseEntry).filter(ExpenseEntry.user_id == emp_b.id).one()
    assert entry.project == "Alpha"
    assert entry.status == ExpenseStatus.awaiting_details
    whatsapp.clear_outbox()

    alerts = await overdue_service.notify_overdue_drafts(
        db_session,
        now_utc=entry.created_at + timedelta(hours=24.1),
    )
    assert len(alerts) == 1
    assert alerts[0]["missing_fields"] == ["Purpose", "Category"]

    body = whatsapp.get_outbox()[0]["body"] or ""
    assert emp_b.full_name in body
    assert f"+{emp_b.phone_number}" in body
    assert "120.00 USD" in body
    assert "Missing Details: Purpose, Category" in body
    assert llm_spy.call_count == 0


@pytest.mark.asyncio
async def test_overdue_does_not_stamp_when_zero_active_managers_or_admins(
    db_session: Session,
    seed_users: dict[str, User],
) -> None:
    emp = seed_users["employee"]
    mgr = seed_users["manager"]
    admin = seed_users["admin"]

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-nomgr-1",
        text="300$",
    )
    entry = db_session.query(ExpenseEntry).filter(ExpenseEntry.user_id == emp.id).one()

    mgr.is_active = False
    admin.is_active = False
    db_session.commit()
    whatsapp.clear_outbox()

    alerts = await overdue_service.notify_overdue_drafts(
        db_session,
        now_utc=entry.created_at + timedelta(hours=24.5),
    )
    assert alerts == []
    assert whatsapp.get_outbox() == []
    db_session.refresh(entry)
    assert entry.overdue_notified_at is None

    # Once a manager is active again, the sweep notifies and stamps.
    mgr.is_active = True
    db_session.commit()
    alerts_after = await overdue_service.notify_overdue_drafts(
        db_session,
        now_utc=entry.created_at + timedelta(hours=25),
    )
    assert len(alerts_after) == 1
    db_session.refresh(entry)
    assert entry.overdue_notified_at is not None


def test_dev_trigger_overdue_check_endpoint(
    client: TestClient,
    seed_users: dict[str, User],
) -> None:
    emp = seed_users["employee"]

    sim = client.post(
        "/dev/simulate",
        json={"phone_number": emp.phone_number, "text": "200$"},
    )
    assert sim.status_code == 200

    resp = client.post(
        "/dev/trigger-overdue-check",
        json={"simulate_hours_ahead": 25.0},
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["alerts_count"] == 1
    assert len(payload["outbound_messages"]) >= 1
    alert_body = payload["outbound_messages"][0]["body"]
    assert emp.full_name in alert_body
    assert "200.00 USD" in alert_body
