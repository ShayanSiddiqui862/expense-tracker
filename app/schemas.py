from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


_SCHEMA_CURRENCY_MAP: dict[str, str] = {
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "₹": "INR",
    "¥": "JPY",
    "₩": "KRW",
    "₺": "TRY",
    "₽": "RUB",
    "R$": "BRL",
    "CA$": "CAD",
    "C$": "CAD",
    "AU$": "AUD",
    "A$": "AUD",
    "NZ$": "NZD",
    "HK$": "HKD",
    "SG$": "SGD",
    "S$": "SGD",
    "RS": "PKR",
    "RUPEE": "PKR",
    "RUPEES": "PKR",
    "DOLLAR": "USD",
    "DOLLARS": "USD",
    "EURO": "EUR",
    "EUROS": "EUR",
    "POUND": "GBP",
    "POUNDS": "GBP",
    "DHS": "AED",
    "DH": "AED",
    "DIRHAM": "AED",
    "DIRHAMS": "AED",
    "RIYAL": "SAR",
    "RIYALS": "SAR",
}


class ExtractedExpense(BaseModel):
    amount: Decimal | None = None
    currency: str | None = None
    expense_date: date | None = None
    project: str | None = None
    purpose: str | None = None
    category: str | None = None

    @field_validator("amount", mode="before")
    @classmethod
    def _validate_amount(cls, value: Any) -> Decimal | None:
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, str):
            cleaned = value.strip().replace(",", "")
            if not cleaned:
                return None
            raw = cleaned
        else:
            raw = value

        try:
            dec = Decimal(str(raw))
        except (InvalidOperation, ValueError, TypeError):
            return None

        if not dec.is_finite():
            return None
        if dec < 0:
            raise ValueError("amount must be non-negative")
        return dec.quantize(Decimal("0.01"))

    @field_validator("currency", mode="before")
    @classmethod
    def _normalize_currency(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip().rstrip(".").upper()
        if not cleaned:
            return None
        return _SCHEMA_CURRENCY_MAP.get(cleaned, cleaned)

    @field_validator("expense_date", mode="before")
    @classmethod
    def _empty_date_to_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("project", "purpose", "category", mode="before")
    @classmethod
    def _strip_optional_text(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None


class ExtractedBatch(BaseModel):
    items: list[ExtractedExpense] = Field(default_factory=list)


class FollowUpDetails(BaseModel):
    project: str | None = None
    purpose: str | None = None
    category: str | None = None

    @field_validator("project", "purpose", "category", mode="before")
    @classmethod
    def _strip_optional_text(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None


class WebhookText(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    body: str = ""


class WebhookMedia(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str
    mime_type: str | None = None
    caption: str | None = None
    filename: str | None = None


class WebhookMessage(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str
    from_phone: str = Field(alias="from")
    timestamp: str | None = None
    type: str
    text: WebhookText | None = None
    image: WebhookMedia | None = None
    document: WebhookMedia | None = None


class WebhookContact(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    wa_id: str | None = None
    profile: dict[str, str] | None = None


class WebhookValue(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    messages: list[WebhookMessage] = Field(default_factory=list)
    contacts: list[WebhookContact] = Field(default_factory=list)


class WebhookChange(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    field: str = ""
    value: WebhookValue = Field(default_factory=WebhookValue)


class WebhookEntry(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    id: str = ""
    changes: list[WebhookChange] = Field(default_factory=list)


class WebhookPayload(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    object: str = ""
    entry: list[WebhookEntry] = Field(default_factory=list)


class SimulateMessageRequest(BaseModel):
    phone_number: str
    sender_name: str | None = None
    text: str | None = None
    media_type: Literal["text", "image", "pdf"] = "text"
    media_path: str | None = None
    wamid: str | None = None


class OutboundMessageRecord(BaseModel):
    to_phone: str
    message_type: Literal["text", "template", "document"]
    body: str | None = None
    template_name: str | None = None
    template_params: list[str] = Field(default_factory=list)
    file_path: str | None = None
    caption: str | None = None
    sent_at: datetime


class SimulateMessageResponse(BaseModel):
    status: str
    wamid: str
    duplicate: bool = False
    outbound_messages: list[OutboundMessageRecord]


class TriggerOverdueRequest(BaseModel):
    simulate_hours_ahead: float = 0.0


class TriggerOverdueResponse(BaseModel):
    checked_at_utc: datetime
    alerts_count: int
    alerts: list[dict[str, Any]]
    outbound_messages: list[OutboundMessageRecord]
