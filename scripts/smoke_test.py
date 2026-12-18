from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

import openpyxl
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

os.environ["LLM_PROVIDER"] = "mock"
os.environ["DRY_RUN_WHATSAPP"] = "true"
os.environ["DEV_SIMULATION_MODE"] = "true"

import app.database as database  # noqa: E402
from app.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.services import whatsapp  # noqa: E402


def _simulate(client: TestClient, phone: str, text: str) -> dict:
    resp = client.post(
        "/dev/simulate",
        json={"phone_number": phone, "text": text},
    )
    assert resp.status_code == 200, f"/dev/simulate failed: {resp.status_code} {resp.text}"
    return resp.json()


def main() -> None:
    tmp_dir = tempfile.TemporaryDirectory(prefix="expense_smoke_")
    tmp_path = Path(tmp_dir.name)
    db_path = tmp_path / "smoke.db"
    data_dir = tmp_path / "data"
    exports_dir = tmp_path / "exports"
    data_dir.mkdir(parents=True, exist_ok=True)
    exports_dir.mkdir(parents=True, exist_ok=True)

    db_url = f"sqlite:///{db_path.as_posix()}"
    test_engine = database.build_engine(db_url)
    TestSessionLocal = sessionmaker(
        autocommit=False,
        autoflush=False,
        bind=test_engine,
        expire_on_commit=False,
    )

    database.engine = test_engine
    database.SessionLocal = TestSessionLocal
    settings.DATABASE_URL = db_url
    settings.DATA_DIR = str(data_dir)
    settings.EXPORTS_DIR = str(exports_dir)
    settings.LLM_PROVIDER = "mock"
    settings.DRY_RUN_WHATSAPP = True
    settings.DEV_SIMULATION_MODE = True
    settings.TIMEZONE = "UTC"

    def _override_get_db():
        db = TestSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[database.get_db] = _override_get_db
    whatsapp.clear_outbox()

    try:
        with TestClient(app) as client:
            health = client.get("/health")
            assert health.status_code == 200 and health.json()["status"] == "ok"

            admin_phone = settings.INITIAL_ADMIN_PHONE
            manager_phone = "923001111111"
            emp_a_phone = "923002222222"
            emp_b_phone = "923003333333"

            # 1. Seed Manager, Employee A, and Employee B via Admin commands.
            _simulate(client, admin_phone, f"add user +{manager_phone} manager Alice Manager")
            _simulate(client, admin_phone, f"add user +{emp_a_phone} employee Employee A")
            _simulate(client, admin_phone, f"add user +{emp_b_phone} employee Employee B")

            # 2. Employee A sends "450$" and completes the 3 missing questions.
            a1 = _simulate(client, emp_a_phone, "450$")
            a1_body = a1["outbound_messages"][0]["body"]
            assert "450.00 USD" in a1_body
            assert "1. Project:" in a1_body

            a2 = _simulate(
                client,
                emp_a_phone,
                "1. Solar Grid\n2. Inverter cables\n3. Electrical",
            )
            a2_body = a2["outbound_messages"][0]["body"]
            assert "Validated: 450.00 USD" in a2_body

            # 3. Employee B sends "200$" and never replies.
            b1 = _simulate(client, emp_b_phone, "200$")
            assert "200.00 USD" in b1["outbound_messages"][0]["body"]

            # 4. Trigger overdue check at +25 hours.
            od_resp = client.post(
                "/dev/trigger-overdue-check",
                json={"simulate_hours_ahead": 25.0},
            )
            assert od_resp.status_code == 200, od_resp.text
            od_data = od_resp.json()
            assert od_data["alerts_count"] == 1
            alert_text = od_data["outbound_messages"][0]["body"]
            assert "Employee B" in alert_text
            assert f"+{emp_b_phone}" in alert_text
            assert "200.00 USD" in alert_text
            assert "Project, Purpose, Category" in alert_text

            print("=== Manager Escalation Alert (+25h) ===")
            print(alert_text)
            print("========================================")

            # 5. Manager runs "daily update" and "sync now".
            daily = _simulate(client, manager_phone, "daily update")
            daily_body = daily["outbound_messages"][0]["body"]
            assert "Solar Grid" in daily_body
            assert "Employee B" in daily_body

            sync = _simulate(client, manager_phone, "sync now")
            doc_msgs = [
                m for m in sync["outbound_messages"] if m["message_type"] == "document"
            ]
            assert len(doc_msgs) == 1, f"Expected document dispatch, got: {sync}"
            xlsx_path = Path(doc_msgs[0]["file_path"])
            assert xlsx_path.exists(), f"Missing Excel file at {xlsx_path}"

            wb = openpyxl.load_workbook(xlsx_path, data_only=False)
            try:
                assert wb.sheetnames == ["Transactions", "Project Summary"]
                tx_ws = wb["Transactions"]
                employees_in_sheet = [
                    tx_ws.cell(row=r, column=3).value for r in range(2, tx_ws.max_row + 1)
                ]
                amounts_in_sheet = [
                    tx_ws.cell(row=r, column=9).value for r in range(2, tx_ws.max_row + 1)
                ]
                assert "Employee A" in employees_in_sheet
                assert 450.0 in amounts_in_sheet
                assert "Employee B" not in employees_in_sheet
                assert 200.0 not in amounts_in_sheet

                sum_ws = wb["Project Summary"]
                assert str(sum_ws["B2"].value).startswith("=COUNTIF(")
                assert str(sum_ws["C2"].value).startswith("=SUMIF(")
            finally:
                wb.close()

            print(f"Smoke test PASSED. Generated workbook: {xlsx_path}")
    finally:
        app.dependency_overrides.clear()
        whatsapp.clear_outbox()
        test_engine.dispose()
        tmp_dir.cleanup()


if __name__ == "__main__":
    main()
