from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import ExpenseEntry, ExpenseStatus, User, UserRole
from app.services import rbac, state_machine, whatsapp
from tests.conftest import LLMSpy


def test_phone_normalization_and_validation() -> None:
    assert rbac.normalize_phone("+92 300-1234567") == "923001234567"
    assert rbac.normalize_phone("00923001234567") == "923001234567"
    assert rbac.normalize_phone("14155552671") == "14155552671"

    with pytest.raises(ValueError):
        rbac.normalize_phone("12345")
    with pytest.raises(ValueError):
        rbac.normalize_phone("1234567890123456")


@pytest.mark.asyncio
async def test_unregistered_and_inactive_numbers_blocked_with_zero_llm_calls(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone="+923009999999",
        wamid="wamid-unreg-1",
        text="450$",
    )
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone="+923009999999",
        wamid="wamid-unreg-2",
        text="Paid 75 USD for lunch",
    )

    assert llm_spy.call_count == 0
    assert db_session.query(ExpenseEntry).count() == 0
    assert whatsapp.get_outbox() == []

    # When UNREGISTERED_REPLY_ENABLED=True, send static denial without calling LLM.
    monkeypatch.setattr(settings, "UNREGISTERED_REPLY_ENABLED", True)
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone="+923009999999",
        wamid="wamid-unreg-3",
        text="Paid 75 USD for lunch",
    )
    assert llm_spy.call_count == 0
    outbox = whatsapp.get_outbox()
    assert len(outbox) == 1
    assert outbox[0]["body"] == state_machine.UNREGISTERED_REPLY_MESSAGE
    assert "expense tracking" in (outbox[0]["body"] or "").lower()
    assert "not currently registered" in (outbox[0]["body"] or "").lower()

    # Inactive existing user is also blocked at 0 LLM tokens.
    whatsapp.clear_outbox()
    emp = seed_users["employee"]
    emp.is_active = False
    db_session.commit()

    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid="wamid-inactive-1",
        text="Paid 50 USD for cables",
    )
    assert llm_spy.call_count == 0
    assert db_session.query(ExpenseEntry).count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [
        "daily update",
        "pending status",
        "sync now",
        "update excel",
        "get sheet",
        "add user +923008887777 employee New Guy",
        "remove user +923003333333",
        "list users",
    ],
)
async def test_employee_blocked_from_manager_and_admin_commands_zero_tokens(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
    command: str,
) -> None:
    emp = seed_users["employee"]
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=emp.phone_number,
        wamid=f"wamid-emp-cmd-{command}",
        text=command,
    )

    assert llm_spy.call_count == 0
    outbox = whatsapp.get_outbox()
    assert len(outbox) == 1
    assert "Access denied" in (outbox[0]["body"] or "")
    assert "Manager or Admin" in (outbox[0]["body"] or "")


@pytest.mark.asyncio
async def test_manager_allowed_expense_logging_and_manager_commands_but_blocked_from_admin(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
) -> None:
    mgr = seed_users["manager"]

    # Manager can log an expense using the zero-token flow.
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=mgr.phone_number,
        wamid="wamid-mgr-exp-1",
        text="100$",
    )
    assert llm_spy.call_count == 0
    entry = db_session.query(ExpenseEntry).filter(ExpenseEntry.user_id == mgr.id).one()
    assert entry.status == ExpenseStatus.awaiting_details

    # Complete the expense before issuing manager commands.
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=mgr.phone_number,
        wamid="wamid-mgr-exp-2",
        text="1. Alpha\n2. Site visit\n3. Travel",
    )
    db_session.refresh(entry)
    assert entry.status == ExpenseStatus.validated
    assert llm_spy.call_count == 0

    # Manager commands succeed at 0 LLM tokens.
    for idx, cmd in enumerate(("daily update", "pending status", "sync now"), start=1):
        whatsapp.clear_outbox()
        await state_machine.handle_incoming_message(
            db_session,
            sender_phone=mgr.phone_number,
            wamid=f"wamid-mgr-cmd-{idx}",
            text=cmd,
        )
        assert llm_spy.call_count == 0
        outbox = whatsapp.get_outbox()
        assert len(outbox) >= 1
        assert all("Access denied" not in (m.get("body") or "") for m in outbox)

    # Manager cannot run admin-only commands.
    for idx, admin_cmd in enumerate(
        (
            "add user +923007771111 employee Test User",
            "remove user +923002222222",
            "list users",
        ),
        start=1,
    ):
        whatsapp.clear_outbox()
        await state_machine.handle_incoming_message(
            db_session,
            sender_phone=mgr.phone_number,
            wamid=f"wamid-mgr-admin-{idx}",
            text=admin_cmd,
        )
        assert llm_spy.call_count == 0
        outbox = whatsapp.get_outbox()
        assert len(outbox) == 1
        assert "Admin role required" in (outbox[0]["body"] or "")


@pytest.mark.asyncio
async def test_admin_user_management_and_validation(
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
) -> None:
    admin = seed_users["admin"]

    # Add a new employee.
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=admin.phone_number,
        wamid="wamid-adm-add-1",
        text="add user +923005554444 employee Jane Doe",
    )
    new_user = (
        db_session.query(User)
        .filter(User.phone_number == "923005554444")
        .first()
    )
    assert new_user is not None
    assert new_user.full_name == "Jane Doe"
    assert new_user.role == UserRole.employee
    assert new_user.is_active is True

    # List users includes Jane Doe.
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=admin.phone_number,
        wamid="wamid-adm-list-1",
        text="list users",
    )
    list_body = whatsapp.get_outbox()[0]["body"] or ""
    assert "Jane Doe" in list_body
    assert "+923005554444" in list_body

    # Remove Jane Doe -> deactivated and blocked from future messages.
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=admin.phone_number,
        wamid="wamid-adm-rem-1",
        text="remove user +923005554444",
    )
    db_session.refresh(new_user)
    assert new_user.is_active is False

    # Validation checks: malformed, invalid role, invalid phone, self-removal, unknown user.
    cases = [
        ("add user 123", "Usage: add user"),
        ("add user +923006667777 superuser Bad Role", "Invalid role"),
        ("add user 123 employee Short Phone", "Invalid phone number"),
        (f"remove user +{admin.phone_number}", "Cannot deactivate your own admin account"),
        ("remove user +923007776666", "User not found"),
    ]
    for idx, (cmd, expected_fragment) in enumerate(cases, start=1):
        whatsapp.clear_outbox()
        await state_machine.handle_incoming_message(
            db_session,
            sender_phone=admin.phone_number,
            wamid=f"wamid-adm-val-{idx}",
            text=cmd,
        )
        body = whatsapp.get_outbox()[0]["body"] or ""
        assert expected_fragment in body

    assert llm_spy.call_count == 0


@pytest.mark.asyncio
async def test_employee_invite_code_self_registration_and_security_guards(
    client: TestClient,
    db_session: Session,
    seed_users: dict[str, User],
    llm_spy: LLMSpy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "EMPLOYEE_INVITE_CODE", "WA12342")
    monkeypatch.setattr(settings, "UNREGISTERED_REPLY_ENABLED", True)

    # 1. Wrong invite code -> blocked with polite reply, user NOT created, 0 LLM calls.
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone="+923008881111",
        wamid="wamid-join-bad",
        text="join WRONG999",
        sender_name="Stranger",
    )
    assert db_session.query(User).filter(User.phone_number == "923008881111").first() is None
    assert whatsapp.get_outbox()[0]["body"] == state_machine.UNREGISTERED_REPLY_MESSAGE

    # 2. Valid invite code via /webhook picks up WhatsApp profile name automatically.
    whatsapp.clear_outbox()
    webhook_join_payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "entry-join-1",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "contacts": [
                                {
                                    "wa_id": "923008882222",
                                    "profile": {"name": "Bilal Ahmed"},
                                }
                            ],
                            "messages": [
                                {
                                    "id": "wamid-join-ok-1",
                                    "from": "923008882222",
                                    "type": "text",
                                    "text": {"body": "join WA12342"},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
    resp = client.post("/webhook", json=webhook_join_payload)
    assert resp.status_code == 200
    db_session.expire_all()

    bilal = db_session.query(User).filter(User.phone_number == "923008882222").first()
    assert bilal is not None
    assert bilal.full_name == "Bilal Ahmed"
    assert bilal.role == UserRole.employee
    assert bilal.is_active is True
    assert "Welcome, Bilal Ahmed!" in (whatsapp.get_outbox()[-1]["body"] or "")

    # Bilal can immediately log an expense right after joining.
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone="923008882222",
        wamid="wamid-join-exp-1",
        text="450Rs, Norton, wiring, Electrical",
    )
    entry = db_session.query(ExpenseEntry).filter(ExpenseEntry.user_id == bilal.id).one()
    assert entry.status == ExpenseStatus.validated
    assert entry.project == "Norton"

    # 3. Case-insensitive join with explicit full name override.
    whatsapp.clear_outbox()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone="+923008883333",
        wamid="wamid-join-ok-2",
        text="join wa12342 Sara Khan",
        sender_name="WhatsApp Nick",
    )
    sara = db_session.query(User).filter(User.phone_number == "923008883333").first()
    assert sara is not None
    assert sara.full_name == "Sara Khan"
    assert sara.role == UserRole.employee

    # 4. Existing admin sending `join WA12342` is NOT downgraded.
    whatsapp.clear_outbox()
    admin = seed_users["admin"]
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=admin.phone_number,
        wamid="wamid-join-admin",
        text="join WA12342",
    )
    db_session.refresh(admin)
    assert admin.role == UserRole.admin
    assert "already registered" in (whatsapp.get_outbox()[0]["body"] or "").lower()

    # 5. Deactivated user CANNOT self-reactivate using the invite code.
    whatsapp.clear_outbox()
    bilal.is_active = False
    db_session.commit()
    await state_machine.handle_incoming_message(
        db_session,
        sender_phone=bilal.phone_number,
        wamid="wamid-join-deactivated",
        text="join WA12342",
    )
    db_session.refresh(bilal)
    assert bilal.is_active is False
    assert "deactivated" in (whatsapp.get_outbox()[0]["body"] or "").lower()

    assert llm_spy.call_count == 0
