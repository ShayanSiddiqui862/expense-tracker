from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

# Set safe offline defaults before importing app modules.
os.environ.setdefault("LLM_PROVIDER", "mock")
os.environ.setdefault("DRY_RUN_WHATSAPP", "true")
os.environ.setdefault("DEV_SIMULATION_MODE", "true")

import app.database as database  # noqa: E402
from app.config import settings  # noqa: E402
from app.main import app  # noqa: E402
from app.models import User, UserRole  # noqa: E402
from app.services import llm_extractor, whatsapp  # noqa: E402


@dataclass
class LLMSpy:
    calls: list[str] = field(default_factory=list)

    @property
    def call_count(self) -> int:
        return len(self.calls)

    def reset(self) -> None:
        self.calls.clear()


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate SQLite DB, DATA_DIR, EXPORTS_DIR, settings, and WhatsApp outbox per test."""
    db_path = tmp_path / "test_expenses.db"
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

    monkeypatch.setattr(database, "engine", test_engine)
    monkeypatch.setattr(database, "SessionLocal", TestSessionLocal)

    monkeypatch.setattr(settings, "DATABASE_URL", db_url)
    monkeypatch.setattr(settings, "DATA_DIR", str(data_dir))
    monkeypatch.setattr(settings, "EXPORTS_DIR", str(exports_dir))
    monkeypatch.setattr(settings, "LLM_PROVIDER", "mock")
    monkeypatch.setattr(settings, "DRY_RUN_WHATSAPP", True)
    monkeypatch.setattr(settings, "DEV_SIMULATION_MODE", True)
    monkeypatch.setattr(settings, "UNREGISTERED_REPLY_ENABLED", False)
    monkeypatch.setattr(settings, "EMPLOYEE_INVITE_CODE", "")
    monkeypatch.setattr(settings, "OVERDUE_THRESHOLD_HOURS", 24.0)
    monkeypatch.setattr(settings, "DEFAULT_CURRENCY", "USD")
    monkeypatch.setattr(settings, "TIMEZONE", "UTC")
    monkeypatch.setattr(settings, "INITIAL_ADMIN_PHONE", "923000000000")
    monkeypatch.setattr(settings, "INITIAL_ADMIN_NAME", "System Admin")

    def _override_get_db():
        db = TestSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[database.get_db] = _override_get_db
    whatsapp.clear_outbox()
    database.init_db(target_engine=test_engine)

    try:
        yield {
            "db_path": db_path,
            "data_dir": data_dir,
            "exports_dir": exports_dir,
            "engine": test_engine,
            "session_local": TestSessionLocal,
        }
    finally:
        app.dependency_overrides.clear()
        whatsapp.clear_outbox()
        test_engine.dispose()


@pytest.fixture()
def db_session(isolated_env: dict[str, Any]) -> Session:
    db = database.SessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture()
def client(isolated_env: dict[str, Any]):
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def seed_users(db_session: Session) -> dict[str, User]:
    admin = (
        db_session.query(User)
        .filter(User.phone_number == "923000000000")
        .first()
    )
    assert admin is not None

    manager = User(
        phone_number="923001111111",
        full_name="Alice Manager",
        role=UserRole.manager,
        is_active=True,
    )
    employee = User(
        phone_number="923002222222",
        full_name="Bob Employee",
        role=UserRole.employee,
        is_active=True,
    )
    employee_b = User(
        phone_number="923003333333",
        full_name="Charlie Employee",
        role=UserRole.employee,
        is_active=True,
    )
    db_session.add_all([manager, employee, employee_b])
    db_session.commit()
    for user in (manager, employee, employee_b):
        db_session.refresh(user)

    return {
        "admin": admin,
        "manager": manager,
        "employee": employee,
        "employee_b": employee_b,
    }


@pytest.fixture()
def llm_spy(monkeypatch: pytest.MonkeyPatch) -> LLMSpy:
    spy = LLMSpy()
    orig_text = llm_extractor.extract_from_text
    orig_image = llm_extractor.extract_from_image
    orig_followup = llm_extractor.extract_follow_up

    async def _wrapped_text(*args, **kwargs):
        spy.calls.append("extract_from_text")
        return await orig_text(*args, **kwargs)

    async def _wrapped_image(*args, **kwargs):
        spy.calls.append("extract_from_image")
        return await orig_image(*args, **kwargs)

    async def _wrapped_followup(*args, **kwargs):
        spy.calls.append("extract_follow_up")
        return await orig_followup(*args, **kwargs)

    monkeypatch.setattr(llm_extractor, "extract_from_text", _wrapped_text)
    monkeypatch.setattr(llm_extractor, "extract_from_image", _wrapped_image)
    monkeypatch.setattr(llm_extractor, "extract_follow_up", _wrapped_followup)
    return spy
