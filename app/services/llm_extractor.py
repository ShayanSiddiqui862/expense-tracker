from __future__ import annotations

import asyncio
import base64
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import TypeVar

from pydantic import BaseModel

from app.config import settings
from app.database import local_today
from app.schemas import ExtractedBatch, ExtractedExpense, FollowUpDetails

T = TypeVar("T", bound=BaseModel)

_TEXT_SYSTEM_PROMPT = (
    "You are a stateless financial extraction parser. Extract every expense item "
    "present in the user text into the required JSON schema. Use null for missing "
    "fields; never invent project, purpose, or category values.\n"
    "Field definitions (values may appear in ANY order—classify by meaning, not position):\n"
    "- project: proper name of the client, site, building, or project (e.g. Norton, Solar Grid, Alpha).\n"
    "- purpose: specific item, material, or work paid for (e.g. wiring, inverter cables, cement, taxi).\n"
    "- category: broad expense department or category (e.g. Electrical, Civil, Plumbing, Travel, Logistics, Hardware, Food, Fuel, Maintenance, Office Supplies).\n"
    "If the message is not about an expense (e.g., greetings, small talk, or unrelated questions), "
    "return an empty items list []."
)

_IMAGE_SYSTEM_PROMPT = (
    "You are a stateless receipt/invoice parser. Extract every expense line or "
    "receipt total present in the image into the required JSON schema. Use null "
    "for missing fields; never invent project, purpose, or category values."
)

_FOLLOWUP_SYSTEM_PROMPT = (
    "You are a stateless expense detail extractor. Given an employee's free-form "
    "follow-up reply and the list of missing expense fields, extract any provided "
    "values into the required JSON schema. Values may appear in ANY order—classify "
    "each value by meaning (project = site/client/project name, purpose = specific "
    "item/work paid for, category = broad department/category like Electrical, Civil, "
    "Travel, Hardware). Never invent or guess unmentioned fields; leave them as null."
)

_SYMBOL_CURRENCY: dict[str, str] = {
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "₹": "INR",
    "¥": "JPY",
    "₩": "KRW",
    "₺": "TRY",
    "₽": "RUB",
    "฿": "THB",
    "₱": "PHP",
    "₪": "ILS",
    "₦": "NGN",
    "₴": "UAH",
    "₫": "VND",
    "R$": "BRL",
    "CA$": "CAD",
    "C$": "CAD",
    "AU$": "AUD",
    "A$": "AUD",
    "NZ$": "NZD",
    "HK$": "HKD",
    "SG$": "SGD",
    "S$": "SGD",
}

_CURRENCY_ALIASES: dict[str, str] = {
    "RS": "PKR",
    "RUPEE": "PKR",
    "RUPEES": "PKR",
    "DOLLAR": "USD",
    "DOLLARS": "USD",
    "BUCK": "USD",
    "BUCKS": "USD",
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
    "YEN": "JPY",
    "YUAN": "CNY",
    "RMB": "CNY",
    "TAKA": "BDT",
    "TK": "BDT",
}

_CURRENCY_CODES = (
    "USD|EUR|GBP|PKR|INR|AED|SAR|CAD|AUD|JPY|CNY|CHF|MYR|SGD|QAR|OMR|KWD|BHD|"
    "BDT|LKR|NPR|ZAR|EGP|NGN|KES|NZD|HKD|TWD|THB|IDR|PHP|VND|KRW|MXN|BRL|PLN|"
    "SEK|NOK|DKK|RUB|UAH|ILS|JOD|IQD|AFN|RS|RUPEES?|DHS?|DIRHAMS?|RIYALS?|"
    "DOLLARS?|EUROS?|POUNDS?|BUCKS?|YEN|YUAN|RMB|TAKA|TK"
)
_CURR_SYMBOLS = r"CA\$|AU\$|NZ\$|HK\$|SG\$|R\$|C\$|A\$|S\$|[$€£₹¥₩₺₽฿₱₪₦₴₫]"

_UPPERCASE_ONLY_ISO: set[str] = {
    "ALL", "AMD", "ANG", "AOA", "ARS", "AWG", "AZN", "BAM", "BBD", "BGN",
    "BIF", "BMD", "BND", "BOB", "BSD", "BTN", "BWP", "BYN", "BZD", "CDF",
    "CLP", "COP", "CRC", "CUP", "CVE", "CZK", "DJF", "DOP", "DZD", "ERN",
    "ETB", "FJD", "FKP", "GEL", "GHS", "GIP", "GMD", "GNF", "GTQ", "GYD",
    "HNL", "HRK", "HTG", "HUF", "IRR", "ISK", "JMD", "KGS", "KHR", "KMF",
    "KPW", "KYD", "KZT", "LAK", "LBP", "LRD", "LSL", "LYD", "MAD", "MDL",
    "MGA", "MKD", "MMK", "MNT", "MOP", "MRU", "MUR", "MVR", "MWK", "MZN",
    "NAD", "NIO", "PAB", "PEN", "PGK", "PYG", "RON", "RSD", "RWF", "SBD",
    "SCR", "SDG", "SHP", "SLE", "SLL", "SOS", "SRD", "SSP", "STN", "SYP",
    "SZL", "TJS", "TMT", "TND", "TOP", "TRY", "TTD", "TZS", "UGX", "UYU",
    "UZS", "VES", "VUV", "WST", "XAF", "XCD", "XOF", "XPF", "YER", "ZMW",
    "ZWL",
}

_UPPERCASE_ISO_PAT = "|".join(sorted(_UPPERCASE_ONLY_ISO))

_AMOUNT_PATTERNS: list[re.Pattern[str]] = [
    # Currency symbol/code before number (with or without space): $450.50, Rs450, Rs. 500, PKR 15,000, ₹500
    re.compile(
        rf"(?P<curr>{_CURR_SYMBOLS}|(?<![A-Za-z])(?:{_CURRENCY_CODES})\.?)\s*(?P<amt>\d[\d,]*(?:\.\d{{1,2}})?)(?!\d)",
        re.IGNORECASE,
    ),
    # Number before currency symbol/code (with or without space): 450$, 450Rs, 450.50 USD, 15,000 PKR, 500₹
    re.compile(
        rf"(?<![\d.])(?P<amt>\d[\d,]*(?:\.\d{{1,2}})?)\s*(?P<curr>{_CURR_SYMBOLS}|(?:{_CURRENCY_CODES})\.?(?![A-Za-z]))",
        re.IGNORECASE,
    ),
    # Case-sensitive ALL-CAPS fallback for remaining ISO 4217 codes (e.g. 450 TRY, TRY 450)
    re.compile(
        rf"(?<![A-Za-z])(?P<curr>{_UPPERCASE_ISO_PAT})\s*(?P<amt>\d[\d,]*(?:\.\d{{1,2}})?)(?!\d)"
    ),
    re.compile(
        rf"(?<![\d.])(?P<amt>\d[\d,]*(?:\.\d{{1,2}})?)\s*(?P<curr>{_UPPERCASE_ISO_PAT})(?![A-Za-z])"
    ),
]

_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")

_HEADER_LINE_RE = re.compile(
    r"^(?:date|description|merchant|amount|total|balance|statement|item|qty)\b",
    re.IGNORECASE,
)


def _normalize_currency_token(token: str | None, fallback: str) -> str:
    if not token:
        return fallback.upper()
    cleaned = token.strip().rstrip(".").upper()
    if cleaned in _SYMBOL_CURRENCY:
        return _SYMBOL_CURRENCY[cleaned]
    if cleaned in {"RS", "RUPEE", "RUPEES"}:
        return "INR" if fallback.upper() == "INR" else "PKR"
    if cleaned in _CURRENCY_ALIASES:
        return _CURRENCY_ALIASES[cleaned]
    return cleaned or fallback.upper()


def _extract_amount_currency(
    text: str,
    default_currency: str,
    allow_bare_number: bool = False,
) -> tuple[Decimal | None, str | None]:
    for pat in _AMOUNT_PATTERNS:
        m = pat.search(text)
        if m:
            raw_amt = m.group("amt").replace(",", "")
            try:
                dec = Decimal(raw_amt).quantize(Decimal("0.01"))
            except (InvalidOperation, ValueError):
                continue
            if dec > 0:
                curr = _normalize_currency_token(m.group("curr"), default_currency)
                return dec, curr

    if allow_bare_number:
        # Avoid matching dates like 2026-12-01 by stripping ISO dates first
        scrubbed = _ISO_DATE_RE.sub(" ", text)
        bare = re.search(r"\b(\d[\d,]*(?:\.\d{1,2})?)\b", scrubbed)
        if bare:
            raw_amt = bare.group(1).replace(",", "")
            try:
                dec = Decimal(raw_amt).quantize(Decimal("0.01"))
                if dec > 0:
                    return dec, default_currency.upper()
            except (InvalidOperation, ValueError):
                pass

    return None, None


def _extract_date(text: str) -> date | None:
    m = _ISO_DATE_RE.search(text)
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _extract_labeled_fields(text: str) -> dict[str, str]:
    found: dict[str, str] = {}
    segments = re.split(
        r"[\n;]+|,\s*(?=(?:project|purpose|category|subpart|amount)\s*[:\-])",
        text,
        flags=re.IGNORECASE,
    )
    for seg in segments:
        m = re.match(
            r"^\s*(project|purpose|category|subpart|amount)\s*[:\-]\s*(.+?)\s*$",
            seg,
            flags=re.IGNORECASE,
        )
        if m:
            key = m.group(1).lower()
            if key == "subpart":
                key = "category"
            val = m.group(2).strip()
            if val:
                found[key] = val
    return found


def _extract_prose_clues(text: str) -> dict[str, str]:
    clues: dict[str, str] = {}
    # Match prose prepositions: "for <project> to <purpose> under <category>"
    m_proj_is = re.search(
        r"\bproject\s+is\s+([A-Za-z0-9][A-Za-z0-9 _-]{0,60}?)"
        r"(?=\s+(?:to|for|under|and|purpose|category|subpart)\b|[.,;]|$)",
        text,
        re.IGNORECASE,
    )
    if m_proj_is:
        clues["project"] = m_proj_is.group(1).strip()
    else:
        m_for = re.search(
            r"\bfor\s+([A-Za-z0-9][A-Za-z0-9 _-]{0,60}?)"
            r"(?=\s+(?:to|under|purpose|category|subpart|on|at|with)\b|[.,;]|$)",
            text,
            re.IGNORECASE,
        )
        if m_for:
            clues["project"] = m_for.group(1).strip()
        else:
            m_proj = re.search(
                r"\bproject\s+([A-Za-z0-9][A-Za-z0-9 _-]{0,60}?)"
                r"(?=\s+(?:to|for|under|and|purpose|category|subpart)\b|[.,;]|$)",
                text,
                re.IGNORECASE,
            )
            if m_proj:
                clues["project"] = m_proj.group(1).strip()

    m_purp = re.search(
        r"\bpurpose\s+(?:is\s+)?([A-Za-z0-9][A-Za-z0-9 ,_-]{0,80}?)"
        r"(?=\s+(?:under|and\s+(?:category|subpart)|category|subpart)\b|[.;]|$)",
        text,
        re.IGNORECASE,
    )
    if m_purp:
        clues["purpose"] = m_purp.group(1).strip()
    else:
        m_to = re.search(
            r"\bto\s+(?:buy|purchase|pay\s+for|get)?\s*([A-Za-z0-9][A-Za-z0-9 ,_-]{0,80}?)"
            r"(?=\s+(?:under|for|category|subpart)\b|[.;]|$)",
            text,
            re.IGNORECASE,
        )
        if m_to:
            clues["purpose"] = m_to.group(1).strip()

    m_cat = re.search(
        r"\b(?:under|(?:category|subpart)(?:\s+is)?)\s+([A-Za-z0-9][A-Za-z0-9 _-]{0,60}?)"
        r"(?=[.,;]|$)",
        text,
        re.IGNORECASE,
    )
    if m_cat:
        clues["category"] = m_cat.group(1).strip()

    return clues


def _mock_parse_single_text(
    text: str,
    default_currency: str,
    allow_bare_number: bool = False,
) -> ExtractedExpense | None:
    labels = _extract_labeled_fields(text)
    clues = _extract_prose_clues(text)

    amount, currency = _extract_amount_currency(
        labels.get("amount", text),
        default_currency=default_currency,
        allow_bare_number=allow_bare_number or ("amount" in labels),
    )
    exp_date = _extract_date(text)

    project = labels.get("project") or clues.get("project")
    purpose = labels.get("purpose") or clues.get("purpose")
    category = labels.get("category") or clues.get("category")

    # If statement line has date + amount + middle description, capture purpose
    if amount is not None and not (project or purpose or category):
        stripped = _ISO_DATE_RE.sub("", text)
        for pat in _AMOUNT_PATTERNS:
            stripped = pat.sub("", stripped)
        stripped = re.sub(r"\b\d[\d,]*(?:\.\d{1,2})?\b", "", stripped)
        desc = re.sub(r"[|\t]+", " ", stripped).strip(" -:,")
        if desc and len(desc) >= 3:
            purpose = desc[:255]

    if amount is None and not any([project, purpose, category]):
        return None

    return ExtractedExpense(
        amount=amount,
        currency=currency or (default_currency.upper() if amount is not None else None),
        expense_date=exp_date,
        project=project,
        purpose=purpose,
        category=category,
    )


def _mock_extract_from_text(text: str, default_currency: str) -> ExtractedBatch:
    cleaned = (text or "").strip()
    if not cleaned:
        return ExtractedBatch(items=[])

    raw_lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    candidate_lines = [
        line for line in raw_lines if not _HEADER_LINE_RE.match(line)
    ]

    if len(candidate_lines) > 1:
        # Check if multiple lines look like individual transaction rows
        line_items: list[ExtractedExpense] = []
        for line in candidate_lines:
            item = _mock_parse_single_text(
                line, default_currency=default_currency, allow_bare_number=True
            )
            if item is not None and item.amount is not None:
                line_items.append(item)
        if len(line_items) >= 2:
            return ExtractedBatch(items=line_items)

    single = _mock_parse_single_text(
        cleaned, default_currency=default_currency, allow_bare_number=False
    )
    if single is None:
        return ExtractedBatch(items=[])
    return ExtractedBatch(items=[single])


def _mock_extract_from_image(
    image_bytes: bytes,
    default_currency: str,
) -> ExtractedBatch:
    if not image_bytes:
        return ExtractedBatch(items=[])
    return ExtractedBatch(
        items=[
            ExtractedExpense(
                amount=Decimal("100.00"),
                currency=default_currency.upper(),
                expense_date=local_today(),
                project=None,
                purpose=None,
                category=None,
            )
        ]
    )


def _mock_extract_follow_up(
    text: str,
    missing_fields: list[str],
    default_currency: str,
) -> ExtractedExpense:
    cleaned = (text or "").strip()
    if not cleaned:
        return ExtractedExpense()

    labels = _extract_labeled_fields(cleaned)

    amount: Decimal | None = None
    currency: str | None = None
    if "Amount" in missing_fields or "amount" in labels:
        amount, currency = _extract_amount_currency(
            labels.get("amount", cleaned),
            default_currency=default_currency,
            allow_bare_number=("Amount" in missing_fields or "amount" in labels),
        )

    project = labels.get("project")
    purpose = labels.get("purpose")
    category = labels.get("category")

    # Comma-separated phrases mapped to missing_fields when no labels or prose connectors exist
    has_prose_connectors = bool(
        re.search(r"\b(?:for|to|under|is)\b", cleaned, re.IGNORECASE)
    )
    if (
        not labels
        and not has_prose_connectors
        and "," in cleaned
    ):
        parts = [p.strip() for p in cleaned.split(",") if p.strip()]
        if parts:
            for idx, field in enumerate(missing_fields):
                if idx >= len(parts):
                    break
                val = parts[idx]
                if field == "Amount" and amount is None:
                    a, c = _extract_amount_currency(
                        val, default_currency=default_currency, allow_bare_number=True
                    )
                    amount, currency = a, c
                elif field == "Project" and project is None:
                    project = val
                elif field == "Purpose" and purpose is None:
                    purpose = val
                elif field in ("Category", "Subpart") and category is None:
                    category = val

    clues = _extract_prose_clues(cleaned) if not labels else {}
    project = project or clues.get("project")
    purpose = purpose or clues.get("purpose")
    category = category or clues.get("category")

    return ExtractedExpense(
        amount=amount,
        currency=currency,
        project=project,
        purpose=purpose,
        category=category,
    )


def _gemini_generate_sync(
    contents: object,
    response_schema: type[T],
    system_instruction: str,
) -> T:
    from google import genai
    from google.genai import errors as genai_errors
    from google.genai import types

    client = genai.Client(
        api_key=settings.GEMINI_API_KEY,
        http_options=types.HttpOptions(timeout=30_000),
    )
    models_to_try = [settings.GEMINI_MODEL]
    fallback = (getattr(settings, "GEMINI_FALLBACK_MODEL", "") or "").strip()
    if fallback and fallback not in models_to_try:
        models_to_try.append(fallback)

    last_exc: Exception | None = None
    for idx, model_name in enumerate(models_to_try):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=0.0,
                    response_mime_type="application/json",
                    response_schema=response_schema,
                ),
            )
            if getattr(response, "parsed", None) is not None:
                parsed = response.parsed
                if isinstance(parsed, response_schema):
                    return parsed
                return response_schema.model_validate(parsed)
            return response_schema.model_validate_json(response.text)
        except genai_errors.APIError as exc:
            last_exc = exc
            is_retryable = exc.code in {429, 503, 504}
            if is_retryable and idx + 1 < len(models_to_try):
                continue
            raise
    assert last_exc is not None
    raise last_exc


async def _openai_parse_async(
    messages: list[dict[str, object]],
    response_schema: type[T],
) -> T:
    from openai import AsyncOpenAI

    client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
    completion = await client.beta.chat.completions.parse(
        model=settings.OPENAI_MODEL,
        messages=messages,  # type: ignore[arg-type]
        temperature=0.0,
        response_format=response_schema,
    )
    parsed = completion.choices[0].message.parsed
    if parsed is None:
        content = completion.choices[0].message.content or "{}"
        return response_schema.model_validate_json(content)
    return parsed


async def extract_from_text(
    text: str,
    default_currency: str | None = None,
    known_projects: list[str] | None = None,
) -> ExtractedBatch:
    """Stateless single-shot extraction from unstructured text."""
    curr = (default_currency or settings.DEFAULT_CURRENCY).upper()
    provider = settings.LLM_PROVIDER

    if provider == "mock":
        return _mock_extract_from_text(text, curr)

    project_hint = (
        f"Known existing projects (if one matches): {', '.join(known_projects)}\n"
        if known_projects
        else ""
    )
    user_prompt = (
        f"Default currency (only if an amount lacks an explicit currency): {curr}\n"
        f"{project_hint}"
        f"Text:\n{text}"
    )

    if provider == "gemini":
        return await asyncio.to_thread(
            _gemini_generate_sync,
            user_prompt,
            ExtractedBatch,
            _TEXT_SYSTEM_PROMPT,
        )

    if provider == "openai":
        return await _openai_parse_async(
            [
                {"role": "system", "content": _TEXT_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            ExtractedBatch,
        )

    raise ValueError(f"Unsupported LLM_PROVIDER: {provider}")


async def extract_from_image(
    image_bytes: bytes,
    mime_type: str = "image/jpeg",
    default_currency: str | None = None,
) -> ExtractedBatch:
    """Stateless single-shot extraction from a receipt or statement image."""
    curr = (default_currency or settings.DEFAULT_CURRENCY).upper()
    provider = settings.LLM_PROVIDER

    if provider == "mock":
        return _mock_extract_from_image(image_bytes, curr)

    instruction = (
        f"Default currency (only if receipt lacks an explicit currency): {curr}. "
        "Extract all expense items from this image."
    )

    if provider == "gemini":
        from google.genai import types

        image_part = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)
        return await asyncio.to_thread(
            _gemini_generate_sync,
            [instruction, image_part],
            ExtractedBatch,
            _IMAGE_SYSTEM_PROMPT,
        )

    if provider == "openai":
        b64 = base64.b64encode(image_bytes).decode("ascii")
        data_uri = f"data:{mime_type};base64,{b64}"
        return await _openai_parse_async(
            [
                {"role": "system", "content": _IMAGE_SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": instruction},
                        {"type": "image_url", "image_url": {"url": data_uri}},
                    ],
                },
            ],
            ExtractedBatch,
        )

    raise ValueError(f"Unsupported LLM_PROVIDER: {provider}")


async def extract_follow_up(
    text: str,
    missing_fields: list[str],
    known_projects: list[str] | None = None,
) -> ExtractedExpense:
    """Stateless single-shot extraction from an unstructured follow-up reply."""
    provider = settings.LLM_PROVIDER
    default_curr = settings.DEFAULT_CURRENCY.upper()

    if provider == "mock":
        return _mock_extract_follow_up(text, missing_fields, default_curr)

    needs_amount = any(field.lower() == "amount" for field in missing_fields)
    response_schema: type[BaseModel] = (
        ExtractedExpense if needs_amount else FollowUpDetails
    )
    project_hint = (
        f"Known existing projects (if one matches): {', '.join(known_projects)}\n"
        if known_projects
        else ""
    )

    if needs_amount:
        user_prompt = (
            f"Missing fields to fill: {', '.join(missing_fields)}\n"
            f"Default currency if amount provided without currency: {default_curr}\n"
            f"{project_hint}"
            f"Reply:\n{text}"
        )
    else:
        user_prompt = (
            f"Missing fields to fill: {', '.join(missing_fields)}\n"
            f"{project_hint}"
            "Extract any values provided for project, purpose, and category. "
            "Return null for fields not mentioned.\n"
            f"Reply:\n{text}"
        )

    if provider == "gemini":
        raw = await asyncio.to_thread(
            _gemini_generate_sync,
            user_prompt,
            response_schema,
            _FOLLOWUP_SYSTEM_PROMPT,
        )
    elif provider == "openai":
        raw = await _openai_parse_async(
            [
                {"role": "system", "content": _FOLLOWUP_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            response_schema,
        )
    else:
        raise ValueError(f"Unsupported LLM_PROVIDER: {provider}")

    if isinstance(raw, FollowUpDetails):
        return ExtractedExpense(
            project=raw.project,
            purpose=raw.purpose,
            category=raw.category,
        )
    if isinstance(raw, ExtractedExpense):
        return raw
    return ExtractedExpense.model_validate(raw.model_dump())
