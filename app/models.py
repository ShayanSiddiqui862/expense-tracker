from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
try:
    from enum import StrEnum
except ImportError:  # Python 3.10 compatibility (e.g. default Hugging Face Gradio Space)
    from enum import Enum

    class StrEnum(str, Enum):
        def __str__(self) -> str:
            return str(self.value)

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Enum as SAEnum,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.database import local_today, utc_now


class Base(DeclarativeBase):
    pass


class UserRole(StrEnum):
    employee = "employee"
    manager = "manager"
    admin = "admin"


class SourceType(StrEnum):
    text = "text"
    image = "image"
    pdf = "pdf"


class ExpenseStatus(StrEnum):
    awaiting_details = "awaiting_details"
    validated = "validated"
    cancelled = "cancelled"


class SyncTrigger(StrEnum):
    cron_24h = "cron_24h"
    manager_manual = "manager_manual"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    phone_number: Mapped[str] = mapped_column(
        String(32), unique=True, index=True, nullable=False
    )
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    role: Mapped[UserRole] = mapped_column(
        SAEnum(UserRole, native_enum=False, length=20),
        nullable=False,
        default=UserRole.employee,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now
    )

    expenses: Mapped[list["ExpenseEntry"]] = relationship(back_populates="user")


class ProcessedMessage(Base):
    __tablename__ = "processed_messages"

    wamid: Mapped[str] = mapped_column(String(255), primary_key=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now
    )


class ExpenseEntry(Base):
    __tablename__ = "expense_entries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True, nullable=False
    )
    wamid: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="USD")
    expense_date: Mapped[date] = mapped_column(
        Date, nullable=False, default=local_today
    )
    project: Mapped[str | None] = mapped_column(String(120), nullable=True)
    purpose: Mapped[str | None] = mapped_column(String(255), nullable=True)
    subpart: Mapped[str | None] = mapped_column(String(120), nullable=True)
    source_type: Mapped[SourceType] = mapped_column(
        SAEnum(SourceType, native_enum=False, length=16),
        nullable=False,
        default=SourceType.text,
    )
    media_local_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    raw_input: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[ExpenseStatus] = mapped_column(
        SAEnum(ExpenseStatus, native_enum=False, length=32),
        nullable=False,
        default=ExpenseStatus.awaiting_details,
        index=True,
    )
    synced_to_excel: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, index=True
    )
    synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    overdue_notified_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now, onupdate=utc_now
    )

    user: Mapped["User"] = relationship(back_populates="expenses")


class SyncLog(Base):
    __tablename__ = "sync_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    triggered_by: Mapped[SyncTrigger] = mapped_column(
        SAEnum(SyncTrigger, native_enum=False, length=32), nullable=False
    )
    triggered_by_phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    rows_synced: Mapped[int] = mapped_column(Integer, nullable=False)
    excel_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    executed_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utc_now
    )
