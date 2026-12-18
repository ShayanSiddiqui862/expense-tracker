from __future__ import annotations

import os
from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    DATABASE_URL: str = "sqlite:///./data/expenses.db"

    LLM_PROVIDER: Literal["gemini", "openai", "mock"] = "mock"
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"
    GEMINI_FALLBACK_MODEL: str = "gemini-3.1-flash-lite"
    OPENAI_API_KEY: str = ""
    OPENAI_MODEL: str = "gpt-4o-mini"

    WHATSAPP_ACCESS_TOKEN: str = ""
    WHATSAPP_PHONE_NUMBER_ID: str = ""
    WHATSAPP_VERIFY_TOKEN: str = "change-me-verify-token"
    WHATSAPP_APP_SECRET: str = ""
    WHATSAPP_API_VERSION: str = "v21.0"
    WHATSAPP_DAILY_TEMPLATE_NAME: str = "daily_expense_summary"
    WHATSAPP_OVERDUE_TEMPLATE_NAME: str = "overdue_expense_alert"
    WHATSAPP_TEMPLATE_LANGUAGE: str = "en_US"

    INITIAL_ADMIN_PHONE: str = "923000000000"
    INITIAL_ADMIN_NAME: str = "System Admin"

    DEFAULT_CURRENCY: str = "USD"
    BATCH_SYNC_HOUR: int = 23
    BATCH_SYNC_MINUTE: int = 55
    OVERDUE_THRESHOLD_HOURS: float = 24.0
    OVERDUE_CHECK_INTERVAL_MINUTES: int = 60
    TIMEZONE: str = "UTC"
    MAX_PDF_PAGES: int = 5

    DATA_DIR: str = "./data"
    EXPORTS_DIR: str = "./exports"

    UNREGISTERED_REPLY_ENABLED: bool = False
    EMPLOYEE_INVITE_CODE: str = ""
    CRON_SECRET: str = ""
    DRY_RUN_WHATSAPP: bool = True
    DEV_SIMULATION_MODE: bool = True

    @property
    def is_serverless(self) -> bool:
        """True when running inside Vercel's serverless runtime."""
        return bool(os.environ.get("VERCEL"))

    @field_validator("DEFAULT_CURRENCY", mode="before")
    @classmethod
    def _normalize_currency(cls, value: object) -> str:
        if value is None:
            return "USD"
        cleaned = str(value).strip().upper()
        return cleaned or "USD"

    @model_validator(mode="after")
    def _adjust_serverless_dirs(self) -> "Settings":
        if self.is_serverless:
            if self.DATA_DIR in {"./data", "data"}:
                self.DATA_DIR = "/tmp/data"
            if self.EXPORTS_DIR in {"./exports", "exports"}:
                self.EXPORTS_DIR = "/tmp/exports"
        return self


settings = Settings()
