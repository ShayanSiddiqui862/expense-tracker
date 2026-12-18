from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import openpyxl
import pymupdf
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from sqlalchemy.orm import Session

import app.database as database
from app.config import settings
from app.models import ExpenseEntry, ExpenseStatus, SourceType, SyncTrigger, User
from app.services import excel_service, media_parser, overdue_service, state_machine, whatsapp
from tests.conftest import LLMSpy


def _sign_payload(raw_body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


# ---------------------------------------------------------------------------
# 1. Webhook & Security Boundary Probes
# ---------------------------------------------------------------------------


def test_webhook_hmac_security_and_malformed_json(
    client: TestClient,
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emp = seed_users["employee"]
    secret = "challenger-webhook-secret"
    monkeypatch.setattr(settings, "DEV_SIMULATION_MODE", False)
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", secret)

    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "ent-sec-1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messages": [
                                {
                                    "id": "wh-valid-hmac-1",
                                    "from": emp.phone_number,
                                    "type": "text",
                                    "text": {"body": "450$"},
                                }
                            ]
                        },
                    }
                ],
            }
        ],
    }
    raw_body = json.dumps(payload).encode("utf-8")

    # Missing or invalid signature -> 403
    r_missing = client.post(
        "/webhook",
        content=raw_body,
        headers={"Content-Type": "application/json"},
    )
    assert r_missing.status_code == 403

    r_invalid = client.post(
        "/webhook",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": "sha256=deadbeef",
        },
    )
    assert r_invalid.status_code == 403

    # Empty secret fails closed -> 403
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", "")
    r_empty_secret = client.post(
        "/webhook",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _sign_payload(raw_body, ""),
        },
    )
    assert r_empty_secret.status_code == 403
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", secret)

    # Malformed JSON with valid HMAC -> 422
    bad_json = b"{not-valid-json"
    r_malformed = client.post(
        "/webhook",
        content=bad_json,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _sign_payload(bad_json, secret),
        },
    )
    assert r_malformed.status_code == 422

    # Valid HMAC -> 200 and background execution creates entry at 0 LLM calls
    r_valid = client.post(
        "/webhook",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _sign_payload(raw_body, secret),
        },
    )
    assert r_valid.status_code == 200
    assert llm_spy.call_count == 0
    db_session.expire_all()
    assert db_session.query(ExpenseEntry).count() == 1

    # Duplicate wamid under POST /webhook -> idempotent skip
    whatsapp.clear_outbox()
    r_dup = client.post(
        "/webhook",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _sign_payload(raw_body, secret),
        },
    )
    assert r_dup.status_code == 200
    assert whatsapp.get_outbox() == []
    db_session.expire_all()
    assert db_session.query(ExpenseEntry).count() == 1


@pytest.mark.parametrize(
    ("msg_type", "extra"),
    [
        (
            "document",
            {
                "document": {
                    "id": "doc-xlsx-1",
                    "mime_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "filename": "expenses.xlsx",
                }
            },
        ),
        ("audio", {}),
        ("sticker", {}),
    ],
)
def test_webhook_unsupported_types_rbac_first_zero_llm(
    client: TestClient,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
    msg_type: str,
    extra: dict[str, Any],
) -> None:
    emp = seed_users["employee"]

    # Unregistered phone -> RBAC rejects silently with 0 outbound messages and 0 LLM calls
    whatsapp.clear_outbox()
    unreg_payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "ent-u",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messages": [
                                {
                                    "id": f"unsup-unreg-{msg_type}",
                                    "from": "923009998888",
                                    "type": msg_type,
                                    **extra,
                                }
                            ]
                        },
                    }
                ],
            }
        ],
    }
    r_unreg = client.post("/webhook", json=unreg_payload)
    assert r_unreg.status_code == 200
    assert whatsapp.get_outbox() == []
    assert llm_spy.call_count == 0

    # Active employee -> static unsupported message and 0 LLM calls
    whatsapp.clear_outbox()
    active_payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "ent-a",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messages": [
                                {
                                    "id": f"unsup-act-{msg_type}",
                                    "from": emp.phone_number,
                                    "type": msg_type,
                                    **extra,
                                }
                            ]
                        },
                    }
                ],
            }
        ],
    }
    r_act = client.post("/webhook", json=active_payload)
    assert r_act.status_code == 200
    assert llm_spy.call_count == 0
    outbox = whatsapp.get_outbox()
    assert len(outbox) == 1
    assert "Unsupported message type" in (outbox[0]["body"] or "")


# ---------------------------------------------------------------------------
# 2. State Machine & Regex Edge Cases
# ---------------------------------------------------------------------------


def test_bare_amount_boundaries_and_prose_rejection() -> None:
    assert state_machine.parse_bare_amount("0$", "USD") is None
    assert state_machine.parse_bare_amount("-50$", "USD") is None
    assert state_machine.parse_bare_amount("450$ for lunch", "USD") is None
    assert state_machine.parse_bare_amount("1,250.75 EUR", "USD") == (
        Decimal("1250.75"),
        "EUR",
    )
    assert state_machine.parse_bare_amount("PKR 15,000", "USD") == (
        Decimal("15000.00"),
        "PKR",
    )


def test_followup_commas_and_inline_numbered() -> None:
    assert state_machine.parse_followup_reply(
        "Purpose: Cables, clips, tape",
        ["Project", "Purpose", "Category"],
    ) == {"purpose": "Cables, clips, tape"}

    assert state_machine.parse_followup_reply(
        "1) Alpha 2) Cables 3) Civil",
        ["Project", "Purpose", "Category"],
    ) == {"project": "Alpha", "purpose": "Cables", "category": "Civil"}


def test_regression_numbered_followup_with_decimal_numbers_preserved() -> None:
    """Regression: decimal/version tokens like '2.5' or '2.0' inside item values must not split or overwrite items."""
    parsed_inline = state_machine.parse_followup_reply(
        "1) Phase 2.5 Alpha 2) Cables 3) Civil",
        ["Project", "Purpose", "Category"],
    )
    assert parsed_inline == {
        "project": "Phase 2.5 Alpha",
        "purpose": "Cables",
        "category": "Civil",
    }

    parsed_multiline = state_machine.parse_followup_reply(
        "1. Alpha\n2. Version 2.0 update\n3. Civil",
        ["Project", "Purpose", "Category"],
    )
    assert parsed_multiline == {
        "project": "Alpha",
        "purpose": "Version 2.0 update",
        "category": "Civil",
    }


def test_regression_comma_separated_numbered_labeled_followup() -> None:
    """Regression: comma-separated numbered+labeled reply ('1. Project: ..., 2. Purpose: ..., 3. Category: ...') must split all labels."""
    parsed = state_machine.parse_followup_reply(
        "1. Project: Alpha, 2. Purpose: Cables, 3. Category: Civil",
        ["Project", "Purpose", "Category"],
    )
    assert parsed == {
        "project": "Alpha",
        "purpose": "Cables",
        "category": "Civil",
    }
    # Legacy Subpart label remains accepted as an alias for Category
    parsed_legacy = state_machine.parse_followup_reply(
        "1. Project: Alpha, 2. Purpose: Cables, 3. Subpart: Civil",
        ["Project", "Purpose", "Category"],
    )
    assert parsed_legacy == {
        "project": "Alpha",
        "purpose": "Cables",
        "category": "Civil",
    }


@pytest.mark.asyncio
async def test_scanned_pdf_page_cap_and_partial_followup_cancel_mid_queue(
    db_session: Session,
    seed_users: dict[str, User],
    tmp_path: Path,
) -> None:
    emp = seed_users["employee"]

    # Build an 8-page image-only PDF (exceeds MAX_PDF_PAGES=5)
    pdf_path = tmp_path / "scanned_8.pdf"
    doc = pymupdf.open()
    for _ in range(8):
        img = Image.new("RGB", (1600, 1200), color=(240, 240, 240))
        draw = ImageDraw.Draw(img)
        draw.rectangle([40, 40, 400, 220], fill=(30, 50, 140))
        buf = BytesIO()
        img.save(buf, format="PNG")
        page = doc.new_page(width=612, height=792)
        page.insert_image(page.rect, stream=buf.getvalue())
    doc.save(str(pdf_path))
    doc.close()

    extracted_text, rendered_jpegs = media_parser.parse_pdf(pdf_path)
    assert extracted_text == ""
    assert len(rendered_jpegs) == settings.MAX_PDF_PAGES
    for jb in rendered_jpegs:
        with Image.open(BytesIO(jb)) as im:
            assert im.format == "JPEG"
            assert max(im.size) <= 1024

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-scan-queue-1",
        source_type=SourceType.pdf,
        media_local_path=str(pdf_path),
    )
    entries = (
        db_session.query(ExpenseEntry)
        .filter(ExpenseEntry.user_id == emp.id)
        .order_by(ExpenseEntry.id.asc())
        .all()
    )
    assert len(entries) == 5
    assert "[Item 1 of 5]" in (whatsapp.get_outbox()[-1]["body"] or "")

    # Partial follow-up on Item 1
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-scan-queue-2",
        text="Project: Alpha",
    )
    db_session.refresh(entries[0])
    assert entries[0].project == "Alpha"
    assert entries[0].status == ExpenseStatus.awaiting_details
    reask = whatsapp.get_outbox()[-1]["body"] or ""
    assert "[Item 1 of 5]" in reask
    assert "1. Purpose:" in reask
    assert "Project:" not in reask

    # Cancel Item 1 mid-queue -> advances to Item 2 as [Item 1 of 4]
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-scan-queue-3",
        text="cancel",
    )
    db_session.refresh(entries[0])
    assert entries[0].status == ExpenseStatus.cancelled
    bodies = [m["body"] or "" for m in whatsapp.get_outbox()]
    assert len(bodies) == 2
    assert "Entry cancelled." in bodies[0]
    assert "[Item 1 of 4]" in bodies[1]


# ---------------------------------------------------------------------------
# 3. Excel & Concurrency Probes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_excel_concurrent_gather_and_failed_write_cleanup(
    db_session: Session,
    seed_users: dict[str, User],
    isolated_env: dict[str, Any],
) -> None:
    emp = seed_users["employee"]
    exports_dir: Path = isolated_env["exports_dir"]
    target_date = date(2026, 6, 15)

    for idx in range(5):
        db_session.add(
            ExpenseEntry(
                user_id=emp.id,
                wamid=f"wamid-conc-{idx}",
                amount=Decimal("100.00") + idx,
                currency="USD",
                expense_date=target_date,
                project="ProjA" if idx % 2 == 0 else "ProjB",
                purpose="Hardware",
                subpart="Core",
                source_type=SourceType.text,
                status=ExpenseStatus.validated,
                synced_to_excel=False,
            )
        )
    db_session.commit()

    # Concurrent asyncio.gather across 4 separate DB sessions
    sessions = [database.SessionLocal() for _ in range(4)]
    try:
        results = await asyncio.gather(
            *[
                excel_service.sync_pending_entries(
                    sess, triggered_by=SyncTrigger.manager_manual
                )
                for sess in sessions
            ]
        )
    finally:
        for sess in sessions:
            sess.close()

    assert sum(r["rows_synced"] for r in results) == 5
    xlsx_path = exports_dir / "Expenses_2026_06.xlsx"
    assert xlsx_path.exists()
    assert list(exports_dir.glob("*.tmp.xlsx")) == []

    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    try:
        tx_ws = wb["Transactions"]
        ids = [tx_ws.cell(row=r, column=1).value for r in range(2, tx_ws.max_row + 1)]
        assert len(ids) == 5
        assert len(set(ids)) == 5

        sum_ws = wb["Project Summary"]
        assert sum_ws["B2"].value == "=COUNTIF(Transactions!$E$2:$E$6, A2)"
        assert (
            sum_ws["C2"].value
            == "=SUMIF(Transactions!$E$2:$E$6, A2, Transactions!$I$2:$I$6)"
        )
    finally:
        wb.close()

    # Failed atomic replace must leave zero orphan .tmp.xlsx and keep synced_to_excel=False
    fail_entry = ExpenseEntry(
        user_id=emp.id,
        wamid="wamid-conc-fail",
        amount=Decimal("55.00"),
        currency="USD",
        expense_date=target_date,
        project="ProjA",
        purpose="Wire",
        subpart="Core",
        source_type=SourceType.text,
        status=ExpenseStatus.validated,
        synced_to_excel=False,
    )
    db_session.add(fail_entry)
    db_session.commit()

    with patch("app.services.excel_service.os.replace", side_effect=PermissionError("locked")):
        with pytest.raises(PermissionError):
            await excel_service.sync_pending_entries(
                db_session, triggered_by=SyncTrigger.manager_manual
            )

    db_session.refresh(fail_entry)
    assert fail_entry.synced_to_excel is False
    assert list(exports_dir.glob("*.tmp.xlsx")) == []


# ---------------------------------------------------------------------------
# 4. Overdue Timezone & Boundary Probes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_overdue_exact_24h_boundary_tz_aware_and_inactive_ignored(
    db_session: Session,
    seed_users: dict[str, User],
) -> None:
    emp = seed_users["employee"]
    emp_b = seed_users["employee_b"]
    emp_b.is_active = False

    t0 = datetime(2026, 7, 1, 12, 0, 0)
    active_draft = ExpenseEntry(
        user_id=emp.id,
        wamid="wamid-od-exact-1",
        amount=Decimal("100.00"),
        currency="USD",
        status=ExpenseStatus.awaiting_details,
        created_at=t0,
    )
    inactive_draft = ExpenseEntry(
        user_id=emp_b.id,
        wamid="wamid-od-exact-2",
        amount=Decimal("200.00"),
        currency="USD",
        status=ExpenseStatus.awaiting_details,
        created_at=t0 - timedelta(hours=48),
    )
    db_session.add_all([active_draft, inactive_draft])
    db_session.commit()

    # 1 second before 24h -> 0 alerts
    before = await overdue_service.notify_overdue_drafts(
        db_session, now_utc=t0 + timedelta(hours=24) - timedelta(seconds=1)
    )
    assert before == []

    # Exact 24h boundary passed as tz-aware +05:00 datetime (17:00+05:00 == 12:00 UTC)
    now_aware = datetime(2026, 7, 2, 17, 0, 0, tzinfo=ZoneInfo("Asia/Karachi"))
    alerts = await overdue_service.notify_overdue_drafts(
        db_session, now_utc=now_aware
    )
    assert len(alerts) == 1
    assert alerts[0]["entry_id"] == active_draft.id

    db_session.refresh(active_draft)
    db_session.refresh(inactive_draft)
    assert active_draft.overdue_notified_at == datetime(2026, 7, 2, 12, 0, 0)
    assert inactive_draft.overdue_notified_at is None

    # Re-sweep idempotency
    resweep = await overdue_service.notify_overdue_drafts(
        db_session, now_utc=t0 + timedelta(hours=30)
    )
    assert resweep == []
