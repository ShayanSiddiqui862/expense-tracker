from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
from typing import Any

import fitz
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api import webhook
from app.config import settings
from app.models import ExpenseEntry, ExpenseStatus, SourceType, User, UserRole
from app.schemas import FollowUpDetails
from app.services import llm_extractor, state_machine, whatsapp
from tests.conftest import LLMSpy, ROOT_DIR


def test_state_machine_has_zero_excel_service_imports() -> None:
    source = (ROOT_DIR / "app" / "services" / "state_machine.py").read_text(
        encoding="utf-8"
    )
    assert "excel_service" not in source


@pytest.mark.parametrize(
    ("raw_text", "expected_amount", "expected_currency"),
    [
        ("450$", Decimal("450.00"), "USD"),
        ("$450.50", Decimal("450.50"), "USD"),
        ("450 USD", Decimal("450.00"), "USD"),
        ("PKR 15000", Decimal("15000.00"), "PKR"),
        ("1,250.75 EUR", Decimal("1250.75"), "EUR"),
        ("€50", Decimal("50.00"), "EUR"),
        ("£120", Decimal("120.00"), "GBP"),
    ],
)
def test_bare_amount_regex_formats(
    raw_text: str,
    expected_amount: Decimal,
    expected_currency: str,
) -> None:
    parsed = state_machine.parse_bare_amount(raw_text, "USD")
    assert parsed == (expected_amount, expected_currency)


def test_bare_amount_rejects_non_positive_and_prose() -> None:
    assert state_machine.parse_bare_amount("0$", "USD") is None
    assert state_machine.parse_bare_amount("-50$", "USD") is None
    assert state_machine.parse_bare_amount("Paid 450$ for cables", "USD") is None


@pytest.mark.asyncio
async def test_450_dollar_zero_token_flow_and_numbered_followup(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
    isolated_env: dict[str, Any],
) -> None:
    emp = seed_users["employee"]
    exports_dir: Path = isolated_env["exports_dir"]

    # Step 1: Employee sends "450$" -> 0 LLM calls, awaiting_details, zero Excel files.
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-450-1",
        text="450$",
    )

    assert llm_spy.call_count == 0
    assert list(exports_dir.glob("*.xlsx")) == []

    entry = db_session.query(ExpenseEntry).filter(ExpenseEntry.user_id == emp.id).one()
    assert entry.amount == Decimal("450.00")
    assert entry.currency == "USD"
    assert entry.status == ExpenseStatus.awaiting_details
    assert entry.synced_to_excel is False
    assert state_machine.get_missing_fields(entry) == ["Project", "Purpose", "Category"]

    outbox = whatsapp.get_outbox()
    assert len(outbox) == 1
    prompt_body = outbox[0]["body"] or ""
    assert "450.00 USD" in prompt_body
    assert "1. Project:" in prompt_body
    assert "2. Purpose:" in prompt_body
    assert "3. Category:" in prompt_body

    # Step 2: Employee sends numbered follow-up -> validated, synced_to_excel=False, still 0 Excel files.
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-450-2",
        text="1. Project A\n2. Site cables\n3. Civil",
    )

    assert llm_spy.call_count == 0
    assert list(exports_dir.glob("*.xlsx")) == []

    db_session.refresh(entry)
    assert entry.project == "Project A"
    assert entry.purpose == "Site cables"
    assert entry.subpart == "Civil"
    assert entry.status == ExpenseStatus.validated
    assert entry.synced_to_excel is False
    assert state_machine.get_missing_fields(entry) == []

    confirm_body = whatsapp.get_outbox()[0]["body"] or ""
    assert "Validated: 450.00 USD" in confirm_body
    assert "Project A" in confirm_body


@pytest.mark.asyncio
async def test_partial_followup_and_commas_in_labeled_values(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
) -> None:
    emp = seed_users["employee"]

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-part-1",
        text="120$",
    )
    whatsapp.clear_outbox()

    # Partial labeled reply saves Project and re-asks ONLY Purpose and Category.
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-part-2",
        text="Project: Alpha",
    )
    assert llm_spy.call_count == 0

    entry = db_session.query(ExpenseEntry).filter(ExpenseEntry.user_id == emp.id).one()
    assert entry.project == "Alpha"
    assert entry.status == ExpenseStatus.awaiting_details
    assert state_machine.get_missing_fields(entry) == ["Purpose", "Category"]

    reask_body = whatsapp.get_outbox()[0]["body"] or ""
    assert "1. Purpose:" in reask_body
    assert "2. Category:" in reask_body
    assert "Project:" not in reask_body

    # Commas inside labeled values must be preserved intact.
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-part-3",
        text="Purpose: Cables, clips\nCategory: Electrical",
    )
    assert llm_spy.call_count == 0
    db_session.refresh(entry)
    assert entry.purpose == "Cables, clips"
    assert entry.subpart == "Electrical"
    assert entry.status == ExpenseStatus.validated


@pytest.mark.asyncio
async def test_cancel_discards_active_draft_and_handles_no_draft(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
) -> None:
    emp = seed_users["employee"]

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-cancel-none",
        text="cancel",
    )
    assert "No pending expense draft" in (whatsapp.get_outbox()[0]["body"] or "")

    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-cancel-1",
        text="450$",
    )
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-cancel-2",
        text="cancel",
    )

    assert llm_spy.call_count == 0
    entry = db_session.query(ExpenseEntry).filter(ExpenseEntry.user_id == emp.id).one()
    assert entry.status == ExpenseStatus.cancelled
    assert "cancelled" in (whatsapp.get_outbox()[0]["body"] or "").lower()


@pytest.mark.asyncio
async def test_empty_or_all_null_extraction_does_not_create_blank_draft(
    db_session: Session,
    seed_users: dict[str, User],
) -> None:
    emp = seed_users["employee"]

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-chatter-1",
        text="hello good morning",
    )

    assert db_session.query(ExpenseEntry).count() == 0
    outbox = whatsapp.get_outbox()
    assert len(outbox) == 1
    body = outbox[0]["body"] or ""
    assert body == state_machine.OFF_TOPIC_REPLY_MESSAGE
    assert "expense tracking" in body.lower()


@pytest.mark.asyncio
async def test_multi_item_pdf_stages_sequential_items(
    db_session: Session,
    seed_users: dict[str, User],
    tmp_path: Path,
) -> None:
    emp = seed_users["employee"]

    pdf_path = tmp_path / "statement.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text(
        (72, 72),
        "100.00 USD\n250.00 USD\n75.50 USD\n",
    )
    doc.save(str(pdf_path))
    doc.close()

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-pdf-1",
        source_type=SourceType.pdf,
        media_local_path=str(pdf_path),
    )

    entries = (
        db_session.query(ExpenseEntry)
        .filter(ExpenseEntry.user_id == emp.id)
        .order_by(ExpenseEntry.id.asc())
        .all()
    )
    assert len(entries) == 3
    assert all(e.status == ExpenseStatus.awaiting_details for e in entries)
    assert all(e.source_type == SourceType.pdf for e in entries)

    first_prompt = whatsapp.get_outbox()[-1]["body"] or ""
    assert "[Item 1 of 3]" in first_prompt

    # Complete item 1 -> next pending item prompted sequentially.
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-pdf-2",
        text="1. Alpha\n2. Hardware\n3. Core",
    )
    db_session.refresh(entries[0])
    assert entries[0].status == ExpenseStatus.validated
    outbox_after_1 = "\n".join(m.get("body") or "" for m in whatsapp.get_outbox())
    assert "Validated:" in outbox_after_1
    assert "250.00 USD" in outbox_after_1

    # Cancel item 2 -> item 3 prompted.
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-pdf-3",
        text="cancel",
    )
    db_session.refresh(entries[1])
    assert entries[1].status == ExpenseStatus.cancelled
    outbox_after_2 = "\n".join(m.get("body") or "" for m in whatsapp.get_outbox())
    assert "75.50 USD" in outbox_after_2

    # Complete item 3 -> zero awaiting_details remaining.
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-pdf-4",
        text="1. Beta\n2. Shipping\n3. Logistics",
    )
    db_session.refresh(entries[2])
    assert entries[2].status == ExpenseStatus.validated
    remaining = (
        db_session.query(ExpenseEntry)
        .filter(
            ExpenseEntry.user_id == emp.id,
            ExpenseEntry.status == ExpenseStatus.awaiting_details,
        )
        .count()
    )
    assert remaining == 0


def test_duplicate_wamid_ignored_on_simulator_and_webhook(
    client: TestClient,
    db_session: Session,
    seed_users: dict[str, User],
) -> None:
    emp = seed_users["employee"]
    emp_b = seed_users["employee_b"]

    # Simulator duplicate wamid
    resp1 = client.post(
        "/dev/simulate",
        json={
            "phone_number": emp.phone_number,
            "text": "450$",
            "wamid": "dup-sim-001",
        },
    )
    assert resp1.status_code == 200
    assert resp1.json()["duplicate"] is False
    assert len(resp1.json()["outbound_messages"]) == 1

    resp2 = client.post(
        "/dev/simulate",
        json={
            "phone_number": emp.phone_number,
            "text": "450$",
            "wamid": "dup-sim-001",
        },
    )
    assert resp2.status_code == 200
    assert resp2.json()["duplicate"] is True
    assert resp2.json()["outbound_messages"] == []

    # Webhook duplicate wamid (use employee_b who has no open draft)
    webhook_payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "entry-1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messages": [
                                {
                                    "id": "dup-wh-001",
                                    "from": emp_b.phone_number,
                                    "type": "text",
                                    "text": {"body": "125$"},
                                }
                            ]
                        },
                    }
                ],
            }
        ],
    }
    wh1 = client.post("/webhook", json=webhook_payload)
    wh2 = client.post("/webhook", json=webhook_payload)
    assert wh1.status_code == 200
    assert wh2.status_code == 200

    db_session.expire_all()
    assert db_session.query(ExpenseEntry).count() == 2


def test_parse_followup_reply_plain_newlines_and_commas() -> None:
    # Plain newline-separated matching all 3 missing fields
    assert state_machine.parse_followup_reply(
        "Norton\nCables wiring\nElectrical",
        ["Project", "Purpose", "Category"],
    ) == {
        "project": "Norton",
        "purpose": "Cables wiring",
        "category": "Electrical",
    }

    # Blank lines ignored and commas inside a line preserved when newlines match
    assert state_machine.parse_followup_reply(
        "Norton\n\nCables, clips\nElectrical\n",
        ["Project", "Purpose", "Category"],
    ) == {
        "project": "Norton",
        "purpose": "Cables, clips",
        "category": "Electrical",
    }

    # Plain comma-separated matching all 3 missing fields
    assert state_machine.parse_followup_reply(
        "Norton, Cables wiring, Electrical",
        ["Project", "Purpose", "Category"],
    ) == {
        "project": "Norton",
        "purpose": "Cables wiring",
        "category": "Electrical",
    }

    # Mapping to remaining subset of missing fields (2 fields)
    assert state_machine.parse_followup_reply(
        "Cables wiring\nElectrical",
        ["Purpose", "Category"],
    ) == {
        "purpose": "Cables wiring",
        "category": "Electrical",
    }
    assert state_machine.parse_followup_reply(
        "Cables wiring, Electrical",
        ["Purpose", "Category"],
    ) == {
        "purpose": "Cables wiring",
        "category": "Electrical",
    }

    # Count mismatches or empty comma items do NOT map deterministically
    assert (
        state_machine.parse_followup_reply(
            "Norton\nCables wiring",
            ["Project", "Purpose", "Category"],
        )
        == {}
    )
    assert (
        state_machine.parse_followup_reply(
            "Norton, Cables wiring",
            ["Project", "Purpose", "Category"],
        )
        == {}
    )
    assert (
        state_machine.parse_followup_reply(
            "Norton, , Electrical",
            ["Project", "Purpose", "Category"],
        )
        == {}
    )


@pytest.mark.asyncio
async def test_plain_newline_followup_zero_token_flow(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
) -> None:
    emp = seed_users["employee"]

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-nl-1",
        text="300$",
    )
    whatsapp.clear_outbox()

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-nl-2",
        text="Norton\nCables wiring\nElectrical",
    )

    assert llm_spy.call_count == 0
    entry = db_session.query(ExpenseEntry).filter(ExpenseEntry.user_id == emp.id).one()
    assert entry.project == "Norton"
    assert entry.purpose == "Cables wiring"
    assert entry.subpart == "Electrical"
    assert entry.status == ExpenseStatus.validated
    assert "Validated: 300.00 USD for Norton" in (whatsapp.get_outbox()[0]["body"] or "")


@pytest.mark.asyncio
async def test_comma_separated_followup_zero_token_flow_and_remaining_fields(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
) -> None:
    emp = seed_users["employee"]

    # Full 3-field comma-separated reply
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-csv-1",
        text="450$",
    )
    whatsapp.clear_outbox()

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-csv-2",
        text="Norton, Cables wiring, Electrical",
    )

    assert llm_spy.call_count == 0
    entry1 = (
        db_session.query(ExpenseEntry)
        .filter(ExpenseEntry.wamid == "wamid-csv-1")
        .one()
    )
    assert entry1.project == "Norton"
    assert entry1.purpose == "Cables wiring"
    assert entry1.subpart == "Electrical"
    assert entry1.status == ExpenseStatus.validated

    # Remaining 2-field comma-separated reply after Project is already filled
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-csv-3",
        text="220$",
    )
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-csv-4",
        text="Project: Solar Grid",
    )
    whatsapp.clear_outbox()

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-csv-5",
        text="Inverter cables, Electrical",
    )

    assert llm_spy.call_count == 0
    entry2 = (
        db_session.query(ExpenseEntry)
        .filter(ExpenseEntry.wamid == "wamid-csv-3")
        .one()
    )
    assert entry2.project == "Solar Grid"
    assert entry2.purpose == "Inverter cables"
    assert entry2.subpart == "Electrical"
    assert entry2.status == ExpenseStatus.validated


@pytest.mark.asyncio
async def test_freeform_natural_language_followup_gemini_structured_fallback(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emp = seed_users["employee"]
    monkeypatch.setattr(settings, "LLM_PROVIDER", "gemini")

    captured_calls: list[dict[str, Any]] = []

    def _fake_gemini(contents: object, response_schema: type[Any], system_instruction: str):
        captured_calls.append(
            {
                "contents": contents,
                "response_schema": response_schema,
                "system_instruction": system_instruction,
            }
        )
        return FollowUpDetails(
            project="Norton",
            purpose="Cables wiring",
            category="Electrical",
        )

    monkeypatch.setattr(llm_extractor, "_gemini_generate_sync", _fake_gemini)

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-nl-llm-1",
        text="450$",
    )
    assert llm_spy.call_count == 0
    whatsapp.clear_outbox()

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-nl-llm-2",
        text="Spent this on the Norton site for cables wiring in the electrical section",
    )

    assert llm_spy.calls == ["extract_follow_up"]
    assert len(captured_calls) == 1
    assert captured_calls[0]["response_schema"] is FollowUpDetails

    entry = db_session.query(ExpenseEntry).filter(ExpenseEntry.user_id == emp.id).one()
    assert entry.project == "Norton"
    assert entry.purpose == "Cables wiring"
    assert entry.subpart == "Electrical"
    assert entry.status == ExpenseStatus.validated
    assert "Validated: 450.00 USD for Norton" in (whatsapp.get_outbox()[0]["body"] or "")


@pytest.mark.asyncio
async def test_freeform_partial_followup_openai_merges_and_reasks_only_remaining(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emp = seed_users["employee"]
    monkeypatch.setattr(settings, "LLM_PROVIDER", "openai")

    captured_calls: list[dict[str, Any]] = []

    async def _fake_openai(messages: list[dict[str, object]], response_schema: type[Any]):
        captured_calls.append(
            {
                "messages": messages,
                "response_schema": response_schema,
            }
        )
        return FollowUpDetails(
            project="Norton",
            purpose="Cables wiring",
            category=None,
        )

    monkeypatch.setattr(llm_extractor, "_openai_parse_async", _fake_openai)

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-oa-1",
        text="180$",
    )
    whatsapp.clear_outbox()

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-oa-2",
        text="This was for Norton to cover cables wiring",
    )

    assert llm_spy.calls == ["extract_follow_up"]
    assert len(captured_calls) == 1
    assert captured_calls[0]["response_schema"] is FollowUpDetails

    entry = db_session.query(ExpenseEntry).filter(ExpenseEntry.user_id == emp.id).one()
    assert entry.project == "Norton"
    assert entry.purpose == "Cables wiring"
    assert entry.subpart is None
    assert entry.status == ExpenseStatus.awaiting_details
    assert state_machine.get_missing_fields(entry) == ["Category"]

    reask_body = whatsapp.get_outbox()[0]["body"] or ""
    assert "1. Category:" in reask_body
    assert "Project:" not in reask_body
    assert "Purpose:" not in reask_body

    # Completing the single remaining field validates with zero additional LLM calls
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-oa-3",
        text="Electrical",
    )
    assert llm_spy.call_count == 1
    db_session.refresh(entry)
    assert entry.subpart == "Electrical"
    assert entry.status == ExpenseStatus.validated


@pytest.mark.asyncio
async def test_mixed_labeled_and_freeform_followup_merges_without_overwriting(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emp = seed_users["employee"]
    monkeypatch.setattr(settings, "LLM_PROVIDER", "gemini")

    def _fake_gemini(contents: object, response_schema: type[Any], system_instruction: str):
        assert response_schema is FollowUpDetails
        # Even if the LLM returns a different project, existing deterministic value is preserved
        return FollowUpDetails(
            project="Ignored Project",
            purpose="Cables wiring",
            category="Electrical",
        )

    monkeypatch.setattr(llm_extractor, "_gemini_generate_sync", _fake_gemini)

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-mix-1",
        text="95$",
    )
    whatsapp.clear_outbox()

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-mix-2",
        text="Project: Norton\nBought cables wiring for the electrical team",
    )

    assert llm_spy.calls == ["extract_follow_up"]
    entry = db_session.query(ExpenseEntry).filter(ExpenseEntry.user_id == emp.id).one()
    assert entry.project == "Norton"
    assert entry.purpose == "Cables wiring"
    assert entry.subpart == "Electrical"
    assert entry.status == ExpenseStatus.validated


@pytest.mark.asyncio
async def test_256_concurrent_users_isolated_and_completed(
    db_session: Session,
    llm_spy: LLMSpy,
) -> None:
    """256 distinct employees messaging simultaneously all get isolated drafts and replies."""
    users = [
        User(
            phone_number=f"92310{idx:07d}",
            full_name=f"Employee {idx}",
            role=UserRole.employee,
            is_active=True,
        )
        for idx in range(256)
    ]
    db_session.add_all(users)
    db_session.commit()

    # Wave 1: All 256 users submit distinct bare amounts at the exact same time.
    await asyncio.gather(
        *[
            webhook._bg_process_message(
                sender_phone=u.phone_number,
                wamid=f"wamid-256-a-{idx}",
                text=f"{100 + idx}$",
                source_type=SourceType.text,
                media_id=None,
                unsupported=False,
            )
            for idx, u in enumerate(users)
        ]
    )

    outbox_wave1 = whatsapp.get_outbox()
    assert len(outbox_wave1) == 256
    assert {m["to_phone"] for m in outbox_wave1} == {u.phone_number for u in users}
    assert all("3. Category:" in (m["body"] or "") for m in outbox_wave1)

    # Wave 2: All 256 users reply with plain newline details simultaneously.
    whatsapp.clear_outbox()
    await asyncio.gather(
        *[
            webhook._bg_process_message(
                sender_phone=u.phone_number,
                wamid=f"wamid-256-b-{idx}",
                text=f"Proj-{idx}\nPurpose-{idx}\nElectrical",
                source_type=SourceType.text,
                media_id=None,
                unsupported=False,
            )
            for idx, u in enumerate(users)
        ]
    )

    assert llm_spy.call_count == 0
    outbox_wave2 = whatsapp.get_outbox()
    assert len(outbox_wave2) == 256
    assert {m["to_phone"] for m in outbox_wave2} == {u.phone_number for u in users}

    db_session.expire_all()
    entries = db_session.query(ExpenseEntry).all()
    assert len(entries) == 256
    assert all(e.status == ExpenseStatus.validated for e in entries)
    by_user_id = {e.user_id: e for e in entries}
    for idx, u in enumerate(users):
        entry = by_user_id[u.id]
        assert entry.amount == Decimal(f"{100 + idx}.00")
        assert entry.project == f"Proj-{idx}"
        assert entry.purpose == f"Purpose-{idx}"
        assert entry.subpart == "Electrical"


@pytest.mark.asyncio
async def test_same_sender_rapid_messages_serialized_in_order(
    db_session: Session,
    seed_users: dict[str, User],
) -> None:
    """Two rapid messages from the same sender are serialized by the per-sender lock."""
    emp = seed_users["employee"]

    t1 = asyncio.create_task(
        webhook._bg_process_message(
            sender_phone=emp.phone_number,
            wamid="wamid-seq-1",
            text="250$",
            source_type=SourceType.text,
            media_id=None,
            unsupported=False,
        )
    )
    t2 = asyncio.create_task(
        webhook._bg_process_message(
            sender_phone=emp.phone_number,
            wamid="wamid-seq-2",
            text="Norton\nCables wiring\nElectrical",
            source_type=SourceType.text,
            media_id=None,
            unsupported=False,
        )
    )
    await asyncio.gather(t1, t2)

    db_session.expire_all()
    entry = db_session.query(ExpenseEntry).filter(ExpenseEntry.user_id == emp.id).one()
    assert entry.amount == Decimal("250.00")
    assert entry.project == "Norton"
    assert entry.purpose == "Cables wiring"
    assert entry.subpart == "Electrical"
    assert entry.status == ExpenseStatus.validated


@pytest.mark.parametrize(
    ("raw_text", "expected_amount", "expected_currency"),
    [
        ("450Rs", Decimal("450.00"), "PKR"),
        ("450 Rs.", Decimal("450.00"), "PKR"),
        ("Rs450", Decimal("450.00"), "PKR"),
        ("Rs. 1,250", Decimal("1250.00"), "PKR"),
        ("450 rupees", Decimal("450.00"), "PKR"),
        ("450PKR", Decimal("450.00"), "PKR"),
        ("₹1,500", Decimal("1500.00"), "INR"),
        ("500₹", Decimal("500.00"), "INR"),
        ("450AED", Decimal("450.00"), "AED"),
        ("450 dirhams", Decimal("450.00"), "AED"),
        ("450SAR", Decimal("450.00"), "SAR"),
        ("CA$200.50", Decimal("200.50"), "CAD"),
        ("R$90", Decimal("90.00"), "BRL"),
        ("5000¥", Decimal("5000.00"), "JPY"),
        ("450 TRY", Decimal("450.00"), "TRY"),
    ],
)
def test_extended_multicurrency_bare_amounts(
    raw_text: str,
    expected_amount: Decimal,
    expected_currency: str,
) -> None:
    assert state_machine.parse_bare_amount(raw_text, "USD") == (
        expected_amount,
        expected_currency,
    )


@pytest.mark.asyncio
async def test_oneshot_comma_and_newline_expenses_with_changed_currencies(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
) -> None:
    emp = seed_users["employee"]

    # Exact screenshot case: attached currency + comma-separated project, purpose, category
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-oneshot-1",
        text="450Rs,Norton , wiring, electrical",
    )
    assert llm_spy.call_count == 0
    entry1 = (
        db_session.query(ExpenseEntry)
        .filter(ExpenseEntry.wamid == "wamid-oneshot-1")
        .one()
    )
    assert entry1.amount == Decimal("450.00")
    assert entry1.currency == "PKR"
    assert entry1.project == "Norton"
    assert entry1.purpose == "wiring"
    assert entry1.subpart == "electrical"
    assert entry1.status == ExpenseStatus.validated
    assert "Validated: 450.00 PKR for Norton (wiring / electrical)" in (
        whatsapp.get_outbox()[0]["body"] or ""
    )

    # Newline-separated one-shot with INR symbol
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-oneshot-2",
        text="₹1200\nSolar Grid\nInverter repair\nElectrical",
    )
    assert llm_spy.call_count == 0
    entry2 = (
        db_session.query(ExpenseEntry)
        .filter(ExpenseEntry.wamid == "wamid-oneshot-2")
        .one()
    )
    assert entry2.amount == Decimal("1200.00")
    assert entry2.currency == "INR"
    assert entry2.project == "Solar Grid"
    assert entry2.purpose == "Inverter repair"
    assert entry2.subpart == "Electrical"
    assert entry2.status == ExpenseStatus.validated

    # Partial one-shot (3 parts: Amount, Project, Purpose) -> asks ONLY for Category
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-oneshot-3",
        text="450AED, Norton, wiring",
    )
    assert llm_spy.call_count == 0
    entry3 = (
        db_session.query(ExpenseEntry)
        .filter(ExpenseEntry.wamid == "wamid-oneshot-3")
        .one()
    )
    assert entry3.amount == Decimal("450.00")
    assert entry3.currency == "AED"
    assert entry3.project == "Norton"
    assert entry3.purpose == "wiring"
    assert entry3.subpart is None
    assert entry3.status == ExpenseStatus.awaiting_details
    reask = whatsapp.get_outbox()[0]["body"] or ""
    assert "1. Category:" in reask
    assert "Project:" not in reask
    assert "Purpose:" not in reask


@pytest.mark.asyncio
async def test_prose_expense_with_attached_currency_extracts_cleanly(
    db_session: Session,
    seed_users: dict[str, User],
) -> None:
    emp = seed_users["employee"]

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-prose-rs-1",
        text="Paid 450Rs for Norton to buy wiring under electrical",
    )
    entry = (
        db_session.query(ExpenseEntry)
        .filter(ExpenseEntry.wamid == "wamid-prose-rs-1")
        .one()
    )
    assert entry.amount == Decimal("450.00")
    assert entry.currency == "PKR"
    assert entry.project == "Norton"
    assert entry.purpose == "wiring"
    assert entry.subpart == "electrical"
    assert entry.status == ExpenseStatus.validated


@pytest.mark.parametrize(
    "raw_message",
    [
        "450Rs, Norton, wiring, Electrical",
        "450Rs, Electrical, wiring , Norton",
        "450Rs, wiring, Electrical, Norton",
        "450Rs, wiring, Norton, Electrical",
        "450Rs, Norton, Electrical, wiring",
        "450Rs, Electrical, Norton, wiring",
        "Norton, 450Rs, wiring, Electrical",
        "Electrical, wiring, Norton, 450Rs",
        "450Rs\nElectrical\nwiring\nNorton",
    ],
)
def test_parse_structured_expense_handles_all_field_orders(raw_message: str) -> None:
    parsed = state_machine.parse_structured_expense(raw_message, "USD")
    assert parsed == {
        "amount": Decimal("450.00"),
        "currency": "PKR",
        "project": "Norton",
        "purpose": "wiring",
        "category": "Electrical",
    }


@pytest.mark.asyncio
async def test_shuffled_oneshot_and_followup_place_fields_in_right_columns(
    db_session: Session,
    seed_users: dict[str, User],
) -> None:
    emp = seed_users["employee"]

    # Exact screenshot case: shuffled order "450Rs, Electrical, wiring , Norton"
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-shuf-1",
        text="450Rs, Electrical, wiring , Norton",
    )
    entry1 = (
        db_session.query(ExpenseEntry)
        .filter(ExpenseEntry.wamid == "wamid-shuf-1")
        .one()
    )
    assert entry1.amount == Decimal("450.00")
    assert entry1.currency == "PKR"
    assert entry1.project == "Norton"
    assert entry1.purpose == "wiring"
    assert entry1.subpart == "Electrical"
    assert entry1.status == ExpenseStatus.validated
    assert "Validated: 450.00 PKR for Norton (wiring / Electrical)" in (
        whatsapp.get_outbox()[0]["body"] or ""
    )

    # Partial one-shot with Project + Category (Purpose omitted) asks ONLY Purpose
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-shuf-2",
        text="450Rs, Norton, Electrical",
    )
    entry2 = (
        db_session.query(ExpenseEntry)
        .filter(ExpenseEntry.wamid == "wamid-shuf-2")
        .one()
    )
    assert entry2.project == "Norton"
    assert entry2.subpart == "Electrical"
    assert entry2.purpose is None
    assert state_machine.get_missing_fields(entry2) == ["Purpose"]

    # Cancel draft 2 and verify shuffled follow-up reply "Electrical, wiring, Norton"
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-shuf-cancel",
        text="cancel",
    )
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-shuf-3",
        text="600Rs",
    )
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-shuf-4",
        text="Electrical, wiring, Norton",
    )
    entry3 = (
        db_session.query(ExpenseEntry)
        .filter(ExpenseEntry.wamid == "wamid-shuf-3")
        .one()
    )
    assert entry3.project == "Norton"
    assert entry3.purpose == "wiring"
    assert entry3.subpart == "Electrical"
    assert entry3.status == ExpenseStatus.validated


@pytest.mark.asyncio
async def test_unlabeled_oneshot_uses_llm_when_configured_and_falls_back_on_error(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    emp = seed_users["employee"]
    monkeypatch.setattr(settings, "LLM_PROVIDER", "gemini")

    # 1. Seed a validated entry so known_projects contains "Norton"
    db_session.add(
        ExpenseEntry(
            user_id=emp.id,
            wamid="wamid-seed-proj",
            amount=Decimal("100.00"),
            currency="PKR",
            project="Norton",
            purpose="clips",
            subpart="Electrical",
            status=ExpenseStatus.validated,
        )
    )
    db_session.commit()

    seen_prompts: list[str] = []

    def _fake_gemini(contents: object, response_schema: type[Any], system_instruction: str):
        seen_prompts.append(str(contents))
        return llm_extractor.ExtractedBatch(
            items=[
                llm_extractor.ExtractedExpense(
                    amount=Decimal("450.00"),
                    currency="PKR",
                    project="Norton",
                    purpose="wiring",
                    category="Electrical",
                )
            ]
        )

    monkeypatch.setattr(llm_extractor, "_gemini_generate_sync", _fake_gemini)

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-gem-order-1",
        text="450Rs, Electrical, wiring , Norton",
    )
    assert llm_spy.calls == ["extract_from_text"]
    assert len(seen_prompts) == 1
    assert "Norton" in seen_prompts[0]
    e1 = (
        db_session.query(ExpenseEntry)
        .filter(ExpenseEntry.wamid == "wamid-gem-order-1")
        .one()
    )
    assert e1.project == "Norton"
    assert e1.purpose == "wiring"
    assert e1.subpart == "Electrical"
    assert e1.status == ExpenseStatus.validated

    # 2. If Gemini raises an error, graceful fallback still classifies shuffled fields properly
    def _failing_gemini(*args, **kwargs):
        raise RuntimeError("model unavailable")

    monkeypatch.setattr(llm_extractor, "_gemini_generate_sync", _failing_gemini)
    whatsapp.clear_outbox()

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-gem-order-2",
        text="450Rs, Electrical, wiring , Norton",
    )
    e2 = (
        db_session.query(ExpenseEntry)
        .filter(ExpenseEntry.wamid == "wamid-gem-order-2")
        .one()
    )
    assert e2.project == "Norton"
    assert e2.purpose == "wiring"
    assert e2.subpart == "Electrical"
    assert e2.status == ExpenseStatus.validated
