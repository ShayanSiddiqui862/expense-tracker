from __future__ import annotations

import hmac
import logging
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.database import local_today, utc_now
from app.models import ExpenseEntry, ExpenseStatus, SourceType, User, UserRole
from app.schemas import ExtractedBatch, ExtractedExpense
from app.services import llm_extractor, manager_commands, media_parser, rbac, whatsapp

logger = logging.getLogger(__name__)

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

_ISO_CURRENCIES: set[str] = {
    "AED", "AFN", "ALL", "AMD", "ANG", "AOA", "ARS", "AUD", "AWG", "AZN",
    "BAM", "BBD", "BDT", "BGN", "BHD", "BIF", "BMD", "BND", "BOB", "BRL",
    "BSD", "BTN", "BWP", "BYN", "BZD", "CAD", "CDF", "CHF", "CLP", "CNY",
    "COP", "CRC", "CUP", "CVE", "CZK", "DJF", "DKK", "DOP", "DZD", "EGP",
    "ERN", "ETB", "EUR", "FJD", "FKP", "GBP", "GEL", "GHS", "GIP", "GMD",
    "GNF", "GTQ", "GYD", "HKD", "HNL", "HRK", "HTG", "HUF", "IDR", "ILS",
    "INR", "IQD", "IRR", "ISK", "JMD", "JOD", "JPY", "KES", "KGS", "KHR",
    "KMF", "KPW", "KRW", "KWD", "KYD", "KZT", "LAK", "LBP", "LKR", "LRD",
    "LSL", "LYD", "MAD", "MDL", "MGA", "MKD", "MMK", "MNT", "MOP", "MRU",
    "MUR", "MVR", "MWK", "MXN", "MYR", "MZN", "NAD", "NGN", "NIO", "NOK",
    "NPR", "NZD", "OMR", "PAB", "PEN", "PGK", "PHP", "PKR", "PLN", "PYG",
    "QAR", "RON", "RSD", "RUB", "RWF", "SAR", "SBD", "SCR", "SDG", "SEK",
    "SGD", "SHP", "SLE", "SLL", "SOS", "SRD", "SSP", "STN", "SYP", "SZL",
    "THB", "TJS", "TMT", "TND", "TOP", "TRY", "TTD", "TWD", "TZS", "UAH",
    "UGX", "USD", "UYU", "UZS", "VES", "VND", "VUV", "WST", "XAF", "XCD",
    "XOF", "XPF", "YER", "ZAR", "ZMW", "ZWL",
}

_CURR_SYMBOL_RE = r"(?:CA\$|AU\$|NZ\$|HK\$|SG\$|R\$|C\$|A\$|S\$|[$€£₹¥₩₺₽฿₱₪₦₴₫])"
_CURR_TOKEN_RE = rf"(?:{_CURR_SYMBOL_RE}|[A-Za-z]{{2,8}}\.?)"
_NUMBER_RE = r"(?P<amt>-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)"
_BARE_PREFIX_RE = re.compile(
    rf"^\s*(?P<curr>{_CURR_TOKEN_RE})\s*{_NUMBER_RE}\s*$"
)
_BARE_SUFFIX_RE = re.compile(
    rf"^\s*{_NUMBER_RE}\s*(?P<curr>{_CURR_TOKEN_RE})\s*$"
)
_BARE_NUMBER_ONLY_RE = re.compile(rf"^\s*{_NUMBER_RE}\s*$")
_PROSE_HINT_RE = re.compile(r"\b(?:for|under|to\s+buy|to\s+pay|spent|paid)\b", re.IGNORECASE)

_KNOWN_CATEGORIES: set[str] = {
    "electrical", "electric", "civil", "mechanical", "plumbing", "hvac",
    "travel", "logistics", "shipping", "transport", "transportation",
    "hardware", "software", "it", "network", "networking", "telecom",
    "office", "office supplies", "stationery", "supplies", "food", "meals",
    "catering", "fuel", "petrol", "diesel", "maintenance", "repair", "repairs",
    "labor", "labour", "wages", "materials", "material", "misc", "miscellaneous",
    "admin", "administration", "utilities", "utility", "marketing", "safety",
    "tools", "equipment", "cleaning", "security", "furniture", "core",
    "construction", "carpentry", "painting", "roofing", "solar", "welding",
    "fabrication", "testing", "inspection", "rent", "rental", "accommodation",
    "hotel", "printing", "packaging", "delivery", "medical", "health",
    "training", "consulting", "legal", "finance", "insurance", "communications",
    "internet", "general", "other", "operations", "ops", "infrastructure", "infra",
}

_PURPOSE_HINT_WORDS: set[str] = {
    "wiring", "wire", "wires", "cable", "cables", "pipe", "pipes", "cement",
    "bricks", "sand", "steel", "paint", "bolts", "screws", "nails", "clips",
    "tape", "switch", "switches", "breaker", "breakers", "inverter", "battery",
    "batteries", "light", "lights", "bulb", "bulbs", "fan", "fans", "panel",
    "panels", "lunch", "dinner", "breakfast", "tea", "coffee", "snacks", "water",
    "taxi", "uber", "careem", "cab", "bus", "flight", "ticket", "tickets",
    "petrol", "diesel", "gas", "oil", "visit", "repair", "repairs", "install",
    "installation", "fixing", "maintenance", "cleaning", "printing", "delivery",
    "shipping", "buying", "purchase", "fee", "fees", "bill", "bills", "rent",
    "salary", "wages", "drill", "hammer", "gloves", "helmet", "boots", "router",
    "modem", "laptop", "mouse", "keyboard", "paper", "ink", "toner", "update",
    "upgrade", "conduit", "socket", "sockets", "adapter", "connector", "connectors",
}

_LABEL_DELIM_RE = re.compile(
    r"[\n;]+|,\s*(?=(?:\d+[.)]\s*)?(?:project|purpose|category|subpart|amount)\s*(?::|\s+-|-\s+))",
    flags=re.IGNORECASE,
)
_LABEL_MATCH_RE = re.compile(
    r"^\s*(?:\d+[.)]\s*)?(project|purpose|category|subpart|amount)\s*(?::|\s+-|-\s+)\s*(.+?)\s*$",
    flags=re.IGNORECASE,
)
_NUMBERED_ITEM_RE = re.compile(
    r"(?:^|[\s,;]+)(\d+)[.)](?:\s+|(?=[A-Za-z]))(.+?)(?=(?:[\s,;]+\d+[.)](?:\s+|(?=[A-Za-z])))|$)",
    flags=re.DOTALL,
)
_JOIN_CMD_RE = re.compile(r"^\s*join\s+(\S+)(?:\s+(.+?))?\s*$", re.IGNORECASE)

UNREGISTERED_REPLY_MESSAGE = (
    "Hello! This WhatsApp number is exclusively for internal company expense tracking "
    "and receipt logging. Your number is not currently registered for this service—"
    "please contact your administrator if you need access."
)

OFF_TOPIC_REPLY_MESSAGE = (
    "Hi! This assistant is dedicated to company expense tracking and receipt logging. "
    "I couldn't detect an expense in your message—please send an expense amount "
    "(e.g. 450 USD), a receipt photo, or a PDF invoice."
)


def _normalize_detail_key(field_name: str) -> str:
    key = field_name.strip().lower()
    if key == "subpart":
        return "category"
    return key


def get_missing_fields(entry: ExpenseEntry) -> list[str]:
    """Return ordered list of missing mandatory fields among Amount, Project, Purpose, Category."""
    missing: list[str] = []
    if entry.amount is None:
        missing.append("Amount")
    if not (entry.project and entry.project.strip()):
        missing.append("Project")
    if not (entry.purpose and entry.purpose.strip()):
        missing.append("Purpose")
    if not (entry.subpart and entry.subpart.strip()):
        missing.append("Category")
    return missing


def _normalize_currency_token(token: str | None, default_currency: str) -> str | None:
    if not token:
        return default_currency.upper()
    cleaned = token.strip().rstrip(".").upper()
    if cleaned in _SYMBOL_CURRENCY:
        return _SYMBOL_CURRENCY[cleaned]
    if cleaned in {"RS", "RUPEE", "RUPEES"}:
        return "INR" if default_currency.upper() == "INR" else "PKR"
    if cleaned in _CURRENCY_ALIASES:
        return _CURRENCY_ALIASES[cleaned]
    if cleaned in _ISO_CURRENCIES:
        return cleaned
    return None


def parse_bare_amount(
    text: str | None,
    default_currency: str | None = None,
) -> tuple[Decimal, str] | None:
    """Parse strictly bare monetary amounts (zero LLM tokens). Rejects <= 0 and prose."""
    if not text or not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped or "\n" in stripped:
        return None

    fallback_curr = (default_currency or settings.DEFAULT_CURRENCY).strip().upper() or "USD"

    curr_token: str | None = None
    raw_amt: str | None = None

    m_pre = _BARE_PREFIX_RE.match(stripped)
    if m_pre:
        curr_token = m_pre.group("curr")
        raw_amt = m_pre.group("amt")
    else:
        m_suf = _BARE_SUFFIX_RE.match(stripped)
        if m_suf:
            raw_amt = m_suf.group("amt")
            curr_token = m_suf.group("curr")
        else:
            m_num = _BARE_NUMBER_ONLY_RE.match(stripped)
            if m_num:
                raw_amt = m_num.group("amt")
                curr_token = None

    if raw_amt is None:
        return None

    currency = _normalize_currency_token(curr_token, fallback_curr)
    if currency is None:
        return None

    try:
        dec = Decimal(raw_amt.replace(",", "")).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None

    if not dec.is_finite() or dec <= Decimal("0.00"):
        return None

    return (dec, currency)


def _is_known_category(value: str) -> bool:
    return value.strip().lower() in _KNOWN_CATEGORIES


def _looks_like_purpose(value: str) -> bool:
    low = value.strip().lower()
    if not low:
        return False
    if low in _PURPOSE_HINT_WORDS:
        return True
    tokens = re.findall(r"[a-z]+", low)
    if any(tok in _PURPOSE_HINT_WORDS for tok in tokens):
        return True
    if len(tokens) == 1 and len(tokens[0]) > 4 and tokens[0].endswith("ing"):
        return True
    return False


def _classify_unlabeled_details(
    values: list[str],
    candidate_fields: list[str],
    known_projects: list[str] | None = None,
) -> dict[str, str]:
    """Classify unlabeled Project/Purpose/Category values by meaning regardless of input order."""
    slots = [_normalize_detail_key(f) for f in candidate_fields if f != "Amount"]
    remaining = [v.strip() for v in values if v.strip()]
    if not remaining or not slots:
        return {}

    known_proj_set = {p.strip().lower() for p in (known_projects or ()) if p and p.strip()}
    assigned: dict[str, str] = {}

    # 1. Match known existing DB project names first (unless the token is a known category).
    if "project" in slots and known_proj_set:
        proj_matches = [
            i
            for i, val in enumerate(remaining)
            if val.lower() in known_proj_set and not _is_known_category(val)
        ]
        if len(proj_matches) == 1:
            assigned["project"] = remaining.pop(proj_matches[0])
            slots.remove("project")

    # 2. Match known broad expense category terms (e.g., Electrical, Civil, Travel, Logistics).
    if "category" in slots and remaining:
        cat_matches = [
            i
            for i, val in enumerate(remaining)
            if _is_known_category(val) and val.lower() not in known_proj_set
        ]
        if cat_matches:
            # Prefer the last match so if both a specific work word and a category appear,
            # standard trailing category position is respected while swapped leading categories work too.
            chosen_idx = cat_matches[-1]
            assigned["category"] = remaining.pop(chosen_idx)
            slots.remove("category")

    # 3. Disambiguate Project vs Purpose when both slots remain.
    if "project" in slots and "purpose" in slots and len(remaining) == 2:
        a, b = remaining[0], remaining[1]
        a_purp = _looks_like_purpose(a)
        b_purp = _looks_like_purpose(b)
        a_cap = bool(a) and a[0].isupper()
        b_cap = bool(b) and b[0].isupper()

        if a_purp and not b_purp:
            assigned["purpose"] = a
            assigned["project"] = b
            remaining.clear()
            slots.remove("project")
            slots.remove("purpose")
        elif b_purp and not a_purp:
            assigned["project"] = a
            assigned["purpose"] = b
            remaining.clear()
            slots.remove("project")
            slots.remove("purpose")
        elif not a_cap and b_cap:
            assigned["purpose"] = a
            assigned["project"] = b
            remaining.clear()
            slots.remove("project")
            slots.remove("purpose")

    # 4. If only 1 remaining value and both project & purpose remain (e.g., partial 2-field input),
    # assign purpose if it clearly looks like a purpose word.
    if len(remaining) == 1 and "project" in slots and "purpose" in slots:
        only_val = remaining[0]
        if _looks_like_purpose(only_val):
            assigned["purpose"] = remaining.pop(0)
            slots.remove("purpose")

    # 5. Fill any remaining slots in canonical order.
    for slot, val in zip(slots, remaining):
        assigned[slot] = val

    return assigned


def _map_positional_values(
    values: list[str],
    missing_fields: list[str],
    known_projects: list[str] | None = None,
) -> dict[str, Any]:
    """Map plain values to missing_fields when counts match, fixing obvious swapped Category/Project/Purpose."""
    if not values or len(values) != len(missing_fields):
        return {}
    cleaned_vals = [v.strip() for v in values]
    if any(not v for v in cleaned_vals):
        return {}

    mapped: dict[str, Any] = {}
    detail_fields: list[str] = []
    detail_values: list[str] = []

    if "Amount" in missing_fields:
        amt_indices = [
            i
            for i, v in enumerate(cleaned_vals)
            if parse_bare_amount(v, settings.DEFAULT_CURRENCY) is not None
        ]
        if len(amt_indices) != 1:
            return {}
        amt_idx = amt_indices[0]
        parsed_amt = parse_bare_amount(cleaned_vals[amt_idx], settings.DEFAULT_CURRENCY)
        if parsed_amt is None:
            return {}
        mapped["amount"], mapped["currency"] = parsed_amt
        detail_fields = [f for f in missing_fields if f != "Amount"]
        detail_values = [v for i, v in enumerate(cleaned_vals) if i != amt_idx]
    else:
        detail_fields = list(missing_fields)
        detail_values = cleaned_vals

    if detail_fields:
        classified = _classify_unlabeled_details(
            detail_values,
            detail_fields,
            known_projects=known_projects,
        )
        mapped.update(classified)

    return mapped


def _parse_followup_deterministic(
    text: str,
    missing_fields: list[str],
    known_projects: list[str] | None = None,
) -> tuple[dict[str, Any], str]:
    """Deterministic zero-token follow-up parser returning (parsed_fields, unparsed_text)."""
    cleaned = (text or "").strip()
    if not cleaned or cleaned.lower() == "cancel":
        return {}, ""

    result: dict[str, Any] = {}

    # 1. Labeled fields (preserving commas inside field values)
    segments = [seg.strip() for seg in _LABEL_DELIM_RE.split(cleaned) if seg.strip()]
    unmatched_segments: list[str] = []
    for seg in segments:
        m = _LABEL_MATCH_RE.match(seg)
        if not m:
            unmatched_segments.append(seg)
            continue
        key = _normalize_detail_key(m.group(1))
        val = m.group(2).strip()
        if not val:
            unmatched_segments.append(seg)
            continue
        if key == "amount":
            parsed_amt = parse_bare_amount(val, settings.DEFAULT_CURRENCY)
            if parsed_amt is not None:
                result["amount"], result["currency"] = parsed_amt
            else:
                unmatched_segments.append(seg)
        else:
            result[key] = val

    if result:
        return result, "\n".join(unmatched_segments)

    # 2. Numbered lines or inline numbered items
    numbered_matches = list(_NUMBERED_ITEM_RE.finditer(cleaned))
    if numbered_matches:
        for m in numbered_matches:
            idx = int(m.group(1))
            val = m.group(2).strip().rstrip(",;").strip()
            if not val or idx < 1 or idx > len(missing_fields):
                continue
            target_field = missing_fields[idx - 1]
            if target_field == "Amount":
                parsed_amt = parse_bare_amount(val, settings.DEFAULT_CURRENCY)
                if parsed_amt is not None:
                    result["amount"], result["currency"] = parsed_amt
            else:
                result[_normalize_detail_key(target_field)] = val
        if result:
            leading_unparsed = cleaned[: numbered_matches[0].start()].strip()
            return result, leading_unparsed

    # 3. Plain newline-separated lines mapped when count matches missing_fields
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if len(lines) > 1 and len(lines) == len(missing_fields):
        mapped = _map_positional_values(lines, missing_fields, known_projects=known_projects)
        if mapped:
            return mapped, ""

    # 4. Plain comma-separated values mapped when count matches missing_fields
    if "\n" not in cleaned and "," in cleaned:
        parts = [part.strip() for part in cleaned.split(",")]
        if len(parts) > 1 and len(parts) == len(missing_fields) and all(parts):
            mapped = _map_positional_values(parts, missing_fields, known_projects=known_projects)
            if mapped:
                return mapped, ""

    # 5. Single missing field fast-path (single-line direct answer)
    if len(missing_fields) == 1 and "\n" not in cleaned:
        only_field = missing_fields[0]
        if only_field == "Amount":
            parsed_amt = parse_bare_amount(cleaned, settings.DEFAULT_CURRENCY)
            if parsed_amt is not None:
                result["amount"], result["currency"] = parsed_amt
                return result, ""
        else:
            result[_normalize_detail_key(only_field)] = cleaned
            return result, ""

    return {}, cleaned


def _parse_labeled_structured_expense(
    cleaned: str,
    fallback_curr: str,
) -> dict[str, Any] | None:
    """Parse strictly labeled single-message expenses (e.g. Amount: 450Rs, Category: Electrical, ...)."""
    segments = [seg.strip() for seg in _LABEL_DELIM_RE.split(cleaned) if seg.strip()]
    if not segments:
        return None
    labeled: dict[str, Any] = {}
    for seg in segments:
        m = _LABEL_MATCH_RE.match(seg)
        if not m:
            return None
        key = _normalize_detail_key(m.group(1))
        val = m.group(2).strip()
        if not val:
            return None
        if key == "amount":
            parsed_amt = parse_bare_amount(val, fallback_curr)
            if parsed_amt is None:
                return None
            labeled["amount"], labeled["currency"] = parsed_amt
        else:
            labeled[key] = val
    if labeled.get("amount") is not None:
        return labeled
    return None


def _parse_unlabeled_structured_parts(
    parts: list[str],
    fallback_curr: str,
    known_projects: list[str] | None = None,
) -> dict[str, Any] | None:
    """Parse 2..4 unlabeled parts where exactly one part is an amount (in any position)."""
    if not (2 <= len(parts) <= 4) or any(not p for p in parts):
        return None

    amt_matches: list[tuple[int, Decimal, str]] = []
    for idx, part in enumerate(parts):
        parsed_amt = parse_bare_amount(part, fallback_curr)
        if parsed_amt is not None:
            amt_matches.append((idx, parsed_amt[0], parsed_amt[1]))

    if len(amt_matches) != 1:
        return None

    amt_idx, amount_val, currency_val = amt_matches[0]
    other_parts = [p for i, p in enumerate(parts) if i != amt_idx]

    if (
        len(other_parts) == 1
        and len(other_parts[0].split()) > 3
        and _PROSE_HINT_RE.search(other_parts[0])
    ):
        return None

    classified = _classify_unlabeled_details(
        other_parts,
        ["Project", "Purpose", "Category"],
        known_projects=known_projects,
    )
    return {
        "amount": amount_val,
        "currency": currency_val,
        **classified,
    }


def parse_structured_expense(
    text: str | None,
    default_currency: str | None = None,
    known_projects: list[str] | None = None,
) -> dict[str, Any] | None:
    """Zero-token parser for single-message structured expenses (labeled, comma, or newline) in any order.

    Supports messages such as:
    - "450Rs, Norton, wiring, electrical"
    - "450Rs, Electrical, wiring, Norton"
    - "Electrical, wiring, Norton, 450Rs"
    - "450 USD\\nNorton\\nwiring\\nelectrical"
    - "Amount: 450Rs, Project: Norton, Purpose: wiring, Category: electrical"
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return None

    fallback_curr = (default_currency or settings.DEFAULT_CURRENCY).strip().upper() or "USD"

    # 1. Explicitly labeled single-message expense
    labeled = _parse_labeled_structured_expense(cleaned, fallback_curr)
    if labeled is not None:
        return labeled

    # 2. Plain newline-separated expense (2..4 lines; exactly one line is an amount in any position)
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if 2 <= len(lines) <= 4:
        parsed_lines = _parse_unlabeled_structured_parts(
            lines, fallback_curr, known_projects=known_projects
        )
        if parsed_lines is not None:
            return parsed_lines

    # 3. Plain comma-separated expense (single line, 2..4 non-empty parts; amount in any position)
    if "\n" not in cleaned and "," in cleaned:
        parts = [part.strip() for part in cleaned.split(",")]
        parsed_commas = _parse_unlabeled_structured_parts(
            parts, fallback_curr, known_projects=known_projects
        )
        if parsed_commas is not None:
            return parsed_commas

    return None


def parse_followup_reply(
    text: str,
    missing_fields: list[str],
    known_projects: list[str] | None = None,
) -> dict[str, Any]:
    """Deterministic zero-token follow-up parser for labeled, numbered, newline, comma, and single-field replies."""
    parsed, _ = _parse_followup_deterministic(
        text, missing_fields, known_projects=known_projects
    )
    return parsed


def format_missing_fields_prompt(
    entry: ExpenseEntry,
    item_pos: tuple[int, int] | None = None,
) -> str:
    """Format the deterministic missing-field prompt for an incomplete draft."""
    missing = get_missing_fields(entry)
    amount_label = (
        f"{entry.amount:.2f} {entry.currency}"
        if entry.amount is not None
        else "Pending Amount"
    )
    prefix = f"[Item {item_pos[0]} of {item_pos[1]}] " if item_pos else ""
    lines = [
        f"{prefix}Recorded: {amount_label} (Pending Details)",
        "Please reply with the missing information before I log this:",
    ]
    for idx, field_name in enumerate(missing, start=1):
        lines.append(f"{idx}. {field_name}:")
    lines.append('(Send "cancel" to discard this entry)')
    return "\n".join(lines)


def _get_pending_drafts(db: Session, user_id: int) -> list[ExpenseEntry]:
    return (
        db.query(ExpenseEntry)
        .filter(
            ExpenseEntry.user_id == user_id,
            ExpenseEntry.status == ExpenseStatus.awaiting_details,
        )
        .order_by(ExpenseEntry.created_at.asc(), ExpenseEntry.id.asc())
        .all()
    )


def _get_known_projects(db: Session, limit: int = 30) -> list[str]:
    """Return distinct non-empty project names already recorded in the database."""
    rows = (
        db.query(ExpenseEntry.project)
        .filter(
            ExpenseEntry.project.isnot(None),
            ExpenseEntry.project != "",
            ExpenseEntry.status == ExpenseStatus.validated,
        )
        .distinct()
        .limit(limit)
        .all()
    )
    return [str(r[0]).strip() for r in rows if r and r[0] and str(r[0]).strip()]


def _apply_parsed_fields(entry: ExpenseEntry, parsed: dict[str, Any]) -> None:
    if entry.amount is None and parsed.get("amount") is not None:
        amt = parsed["amount"]
        if isinstance(amt, Decimal) and amt > Decimal("0.00"):
            entry.amount = amt
            if parsed.get("currency"):
                entry.currency = str(parsed["currency"]).strip().upper()
    if not (entry.project and entry.project.strip()) and parsed.get("project"):
        entry.project = str(parsed["project"]).strip()[:120]
    if not (entry.purpose and entry.purpose.strip()) and parsed.get("purpose"):
        entry.purpose = str(parsed["purpose"]).strip()[:255]
    category_val = parsed.get("category") or parsed.get("subpart")
    if not (entry.subpart and entry.subpart.strip()) and category_val:
        entry.subpart = str(category_val).strip()[:120]
    entry.updated_at = utc_now()


def _extracted_to_dict(extracted: ExtractedExpense) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if extracted.amount is not None and extracted.amount > Decimal("0.00"):
        data["amount"] = extracted.amount
        if extracted.currency:
            data["currency"] = extracted.currency
    if extracted.project:
        data["project"] = extracted.project
    if extracted.purpose:
        data["purpose"] = extracted.purpose
    if extracted.category:
        data["category"] = extracted.category
    return data


def _filter_valid_extracted_items(batch: ExtractedBatch) -> list[ExtractedExpense]:
    valid: list[ExtractedExpense] = []
    for item in batch.items:
        amt = item.amount if (item.amount is not None and item.amount > Decimal("0.00")) else None
        if amt is None and not item.project and not item.purpose and not item.category:
            continue
        if amt != item.amount:
            item = item.model_copy(update={"amount": amt})
        valid.append(item)
    return valid


async def _try_handle_invite_join(
    db: Session,
    *,
    sender_phone: str,
    text: str | None,
    sender_name: str | None,
) -> bool:
    """Handle `join <INVITE_CODE> [Full Name]` self-registration (0 LLM tokens).

    Returns True if the message matched the configured invite code and was handled.
    """
    configured_code = (settings.EMPLOYEE_INVITE_CODE or "").strip()
    if not configured_code or not text:
        return False

    match = _JOIN_CMD_RE.match(text)
    if not match:
        return False

    provided_code = match.group(1).strip()
    if not hmac.compare_digest(provided_code.upper(), configured_code.upper()):
        return False

    try:
        norm_phone = rbac.normalize_phone(sender_phone)
    except ValueError:
        logger.warning("Ignoring invite join from invalid phone: %r", sender_phone)
        return True

    existing = db.query(User).filter(User.phone_number == norm_phone).first()
    if existing is not None:
        if not existing.is_active:
            await whatsapp.send_text(
                norm_phone,
                "Your account is currently deactivated. Please contact your administrator to restore access.",
            )
            return True
        await whatsapp.send_text(
            norm_phone,
            (
                f"You're already registered as {existing.full_name} ({existing.role.value}). "
                "Send an expense amount (e.g. 450 PKR), a receipt photo, or a PDF invoice to log an expense."
            ),
        )
        return True

    provided_name = (match.group(2) or "").strip()
    profile_name = (sender_name or "").strip()
    display_name = (provided_name or profile_name or f"Employee +{norm_phone[-4:]}")[:120]

    new_user = User(
        phone_number=norm_phone,
        full_name=display_name,
        role=UserRole.employee,
        is_active=True,
    )
    db.add(new_user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.query(User).filter(User.phone_number == norm_phone).first()
        if existing is not None and not existing.is_active:
            await whatsapp.send_text(
                norm_phone,
                "Your account is currently deactivated. Please contact your administrator to restore access.",
            )
            return True

    await whatsapp.send_text(
        norm_phone,
        (
            f"Welcome, {display_name}! You are now registered for company expense tracking.\n"
            "Send an expense amount (e.g. 450 PKR), a full entry (e.g. 450Rs, Norton, wiring, Electrical), "
            "a receipt photo, or a PDF invoice to log an expense."
        ),
    )
    return True


async def handle_incoming_message(
    db: Session,
    sender_phone: str,
    wamid: str,
    text: str | None = None,
    source_type: SourceType = SourceType.text,
    media_id: str | None = None,
    media_local_path: str | None = None,
    unsupported: bool = False,
    sender_name: str | None = None,
) -> None:
    """Route incoming WhatsApp messages through invite join, RBAC, commands, follow-ups, or new ingestion."""
    # 0. Self-registration via company invite code (0 LLM tokens)
    if source_type == SourceType.text and await _try_handle_invite_join(
        db,
        sender_phone=sender_phone,
        text=text,
        sender_name=sender_name,
    ):
        return

    # 1. RBAC first (0 LLM tokens, 0 media downloads for unregistered/inactive users)
    user = rbac.get_active_user(db, sender_phone)
    if user is None:
        if settings.UNREGISTERED_REPLY_ENABLED:
            try:
                await whatsapp.send_text(sender_phone, UNREGISTERED_REPLY_MESSAGE)
            except ValueError:
                logger.warning("Ignoring unauthorized message from invalid phone: %r", sender_phone)
        return

    # 2. Unsupported message types (0 LLM tokens, 0 media downloads)
    if unsupported:
        await whatsapp.send_text(
            user.phone_number,
            "Unsupported message type. Please send expense text, a receipt image, or a PDF statement.",
        )
        return

    # 3. Manager/Admin command routing before draft check
    if text and manager_commands.is_manager_or_admin_command(text):
        if not rbac.has_role(user, UserRole.manager):
            await whatsapp.send_text(
                user.phone_number,
                "Access denied. This command requires Manager or Admin permissions.",
            )
            return
        await manager_commands.handle_command(db, user, text)
        return

    # 4. Active draft check
    pending_drafts = _get_pending_drafts(db, user.id)
    cleaned_text = (text or "").strip()

    if source_type == SourceType.text and cleaned_text.lower() == "cancel":
        if pending_drafts:
            draft = pending_drafts[0]
            draft.status = ExpenseStatus.cancelled
            draft.updated_at = utc_now()
            db.commit()
            await whatsapp.send_text(user.phone_number, "Entry cancelled.")
            remaining = pending_drafts[1:]
            if remaining:
                next_pos = (1, len(remaining)) if len(remaining) > 1 else None
                await whatsapp.send_text(
                    user.phone_number,
                    format_missing_fields_prompt(remaining[0], item_pos=next_pos),
                )
        else:
            await whatsapp.send_text(user.phone_number, "No pending expense draft to cancel.")
        return

    if pending_drafts and source_type == SourceType.text and cleaned_text:
        draft = pending_drafts[0]
        missing_before = get_missing_fields(draft)
        known_projects = _get_known_projects(db)
        parsed, unparsed_text = _parse_followup_deterministic(
            cleaned_text, missing_before, known_projects=known_projects
        )
        _apply_parsed_fields(draft, parsed)

        remaining_missing = get_missing_fields(draft)
        missing_detail_fields = [
            f for f in remaining_missing if f in ("Project", "Purpose", "Category")
        ]
        should_call_llm = bool(remaining_missing) and (
            not parsed or (bool(unparsed_text) and bool(missing_detail_fields))
        )
        if should_call_llm:
            llm_input = unparsed_text if parsed and unparsed_text else cleaned_text
            try:
                extracted = await llm_extractor.extract_follow_up(
                    llm_input, remaining_missing, known_projects=known_projects
                )
                llm_parsed = _extracted_to_dict(extracted)
                _apply_parsed_fields(draft, llm_parsed)
            except Exception as exc:
                logger.warning(
                    "LLM follow-up extraction failed (%s); keeping deterministic fields.",
                    exc,
                )

        missing_after = get_missing_fields(draft)

        if missing_after:
            db.commit()
            item_pos = (1, len(pending_drafts)) if len(pending_drafts) > 1 else None
            await whatsapp.send_text(
                user.phone_number,
                format_missing_fields_prompt(draft, item_pos=item_pos),
            )
        else:
            draft.status = ExpenseStatus.validated
            draft.synced_to_excel = False
            db.commit()
            await whatsapp.send_text(
                user.phone_number,
                (
                    f"Validated: {draft.amount:.2f} {draft.currency} for {draft.project} "
                    f"({draft.purpose} / {draft.subpart}). Queued for daily Excel sync."
                ),
            )
            remaining = pending_drafts[1:]
            if remaining:
                next_pos = (1, len(remaining)) if len(remaining) > 1 else None
                await whatsapp.send_text(
                    user.phone_number,
                    format_missing_fields_prompt(remaining[0], item_pos=next_pos),
                )
        return

    # 5. New expense ingestion
    stored_media_path: str | None = None
    raw_input_for_entries = cleaned_text

    if source_type == SourceType.text:
        if not cleaned_text:
            await whatsapp.send_text(
                user.phone_number,
                OFF_TOPIC_REPLY_MESSAGE,
            )
            return

        bare = parse_bare_amount(cleaned_text, settings.DEFAULT_CURRENCY)
        if bare is not None:
            amount_val, currency_val = bare
            entry = ExpenseEntry(
                user_id=user.id,
                wamid=wamid,
                amount=amount_val,
                currency=currency_val,
                expense_date=local_today(),
                source_type=SourceType.text,
                raw_input=cleaned_text,
                status=ExpenseStatus.awaiting_details,
                synced_to_excel=False,
            )
            db.add(entry)
            db.commit()
            pending_queue = _get_pending_drafts(db, user.id)
            item_pos = (1, len(pending_queue)) if len(pending_queue) > 1 else None
            await whatsapp.send_text(
                user.phone_number,
                format_missing_fields_prompt(pending_queue[0], item_pos=item_pos),
            )
            return

        known_projects = _get_known_projects(db)
        fallback_curr = settings.DEFAULT_CURRENCY.upper()
        labeled_structured = _parse_labeled_structured_expense(
            cleaned_text, fallback_curr
        )
        structured = (
            labeled_structured
            if labeled_structured is not None
            else (
                parse_structured_expense(
                    cleaned_text, fallback_curr, known_projects=known_projects
                )
                if settings.LLM_PROVIDER == "mock"
                else None
            )
        )
        if structured is not None:
            entry = ExpenseEntry(
                user_id=user.id,
                wamid=wamid,
                amount=structured["amount"],
                currency=structured["currency"],
                expense_date=local_today(),
                project=structured["project"][:120] if structured.get("project") else None,
                purpose=structured["purpose"][:255] if structured.get("purpose") else None,
                subpart=structured["category"][:120] if structured.get("category") else None,
                source_type=SourceType.text,
                raw_input=cleaned_text,
                synced_to_excel=False,
            )
            if not get_missing_fields(entry):
                entry.status = ExpenseStatus.validated
                db.add(entry)
                db.commit()
                await whatsapp.send_text(
                    user.phone_number,
                    (
                        f"Validated: {entry.amount:.2f} {entry.currency} for {entry.project} "
                        f"({entry.purpose} / {entry.subpart}). Queued for daily Excel sync."
                    ),
                )
            else:
                entry.status = ExpenseStatus.awaiting_details
                db.add(entry)
                db.commit()
                pending_queue = _get_pending_drafts(db, user.id)
                item_pos = (1, len(pending_queue)) if len(pending_queue) > 1 else None
                await whatsapp.send_text(
                    user.phone_number,
                    format_missing_fields_prompt(pending_queue[0], item_pos=item_pos),
                )
            return

        try:
            batch = await llm_extractor.extract_from_text(
                cleaned_text, settings.DEFAULT_CURRENCY, known_projects=known_projects
            )
        except Exception as exc:
            logger.warning(
                "LLM text extraction failed (%s); falling back to semantic structured parser.",
                exc,
            )
            batch = ExtractedBatch(items=[])

        if not _filter_valid_extracted_items(batch):
            fallback_structured = parse_structured_expense(
                cleaned_text, fallback_curr, known_projects=known_projects
            )
            if fallback_structured is not None:
                batch = ExtractedBatch(
                    items=[
                        ExtractedExpense(
                            amount=fallback_structured["amount"],
                            currency=fallback_structured["currency"],
                            project=fallback_structured.get("project"),
                            purpose=fallback_structured.get("purpose"),
                            category=fallback_structured.get("category"),
                        )
                    ]
                )

    elif source_type == SourceType.image:
        if media_local_path:
            img_path = Path(media_local_path)
            raw_bytes = img_path.read_bytes()
            stored_media_path = str(img_path)
        elif media_id:
            img_path = await whatsapp.download_media(media_id, settings.DATA_DIR)
            raw_bytes = img_path.read_bytes()
            stored_media_path = str(img_path)
        else:
            await whatsapp.send_text(
                user.phone_number,
                "Could not detect an expense amount or details. Please reply with the amount (e.g. 450 USD) or a clearer receipt.",
            )
            return

        compressed_bytes = media_parser.compress_image_to_jpeg_bytes(raw_bytes)
        batch = await llm_extractor.extract_from_image(
            compressed_bytes,
            mime_type="image/jpeg",
            default_currency=settings.DEFAULT_CURRENCY,
        )
        raw_input_for_entries = cleaned_text or f"Image receipt ({Path(stored_media_path).name})"

    elif source_type == SourceType.pdf:
        if media_local_path:
            pdf_path = Path(media_local_path)
        elif media_id:
            pdf_path = await whatsapp.download_media(media_id, settings.DATA_DIR)
        else:
            await whatsapp.send_text(
                user.phone_number,
                "Could not detect an expense amount or details. Please reply with the amount (e.g. 450 USD) or a clearer receipt.",
            )
            return

        stored_media_path = str(pdf_path)
        pdf_text, page_images = media_parser.parse_pdf(pdf_path)

        if pdf_text:
            batch = await llm_extractor.extract_from_text(
                pdf_text, settings.DEFAULT_CURRENCY
            )
            raw_input_for_entries = pdf_text[:1000]
        elif page_images:
            collected_items: list[ExtractedExpense] = []
            for page_jpeg in page_images:
                page_batch = await llm_extractor.extract_from_image(
                    page_jpeg,
                    mime_type="image/jpeg",
                    default_currency=settings.DEFAULT_CURRENCY,
                )
                collected_items.extend(page_batch.items)
            batch = ExtractedBatch(items=collected_items)
            raw_input_for_entries = cleaned_text or f"Scanned PDF ({pdf_path.name})"
        else:
            batch = ExtractedBatch(items=[])
            raw_input_for_entries = cleaned_text or f"PDF ({pdf_path.name})"
    else:
        await whatsapp.send_text(
            user.phone_number,
            "Unsupported message type. Please send expense text, a receipt image, or a PDF statement.",
        )
        return

    # Empty / all-null extraction guard
    valid_items = _filter_valid_extracted_items(batch)
    if not valid_items:
        await whatsapp.send_text(
            user.phone_number,
            OFF_TOPIC_REPLY_MESSAGE,
        )
        return

    # Stage extracted items & sequential queue
    default_curr = settings.DEFAULT_CURRENCY.upper()
    today_date = local_today()
    auto_validated: list[ExpenseEntry] = []

    for item in valid_items:
        entry = ExpenseEntry(
            user_id=user.id,
            wamid=wamid,
            amount=item.amount,
            currency=(item.currency or default_curr).upper(),
            expense_date=item.expense_date or today_date,
            project=item.project[:120] if item.project else None,
            purpose=item.purpose[:255] if item.purpose else None,
            subpart=item.category[:120] if item.category else None,
            source_type=source_type,
            media_local_path=stored_media_path,
            raw_input=raw_input_for_entries,
            synced_to_excel=False,
        )
        if not get_missing_fields(entry):
            entry.status = ExpenseStatus.validated
            auto_validated.append(entry)
        else:
            entry.status = ExpenseStatus.awaiting_details
        db.add(entry)

    db.commit()

    if len(auto_validated) == 1:
        ev = auto_validated[0]
        await whatsapp.send_text(
            user.phone_number,
            (
                f"Validated: {ev.amount:.2f} {ev.currency} for {ev.project} "
                f"({ev.purpose} / {ev.subpart}). Queued for daily Excel sync."
            ),
        )
    elif len(auto_validated) > 1:
        await whatsapp.send_text(
            user.phone_number,
            f"Validated {len(auto_validated)} expenses. Queued for daily Excel sync.",
        )

    pending_queue = _get_pending_drafts(db, user.id)
    if pending_queue:
        item_pos = (1, len(pending_queue)) if len(pending_queue) > 1 else None
        await whatsapp.send_text(
            user.phone_number,
            format_missing_fields_prompt(pending_queue[0], item_pos=item_pos),
        )
