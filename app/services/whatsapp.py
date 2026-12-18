from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import mimetypes
import re
import shutil
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

import httpx

from app.config import settings
from app.database import utc_now
from app.services import rbac

logger = logging.getLogger(__name__)

_outbox: list[dict[str, Any]] = []
_http_clients: WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = (
    WeakKeyDictionary()
)

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
_MAX_HTTP_RETRIES = 3


def _get_http_client() -> httpx.AsyncClient:
    """Return a shared pooled AsyncClient per running event loop for high-concurrency bursts."""
    loop = asyncio.get_running_loop()
    client = _http_clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=10.0),
            limits=httpx.Limits(max_connections=60, max_keepalive_connections=30),
        )
        _http_clients[loop] = client
    return client


async def close_http_client() -> None:
    """Close the shared AsyncClient for the current event loop if open."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    client = _http_clients.pop(loop, None)
    if client is not None and not client.is_closed:
        await client.aclose()


async def _post_with_retry(
    url: str,
    *,
    headers: dict[str, str],
    json: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    files: Any = None,
) -> httpx.Response:
    """POST to Meta Graph API with exponential backoff on HTTP 429 / 5xx / transport errors."""
    client = _get_http_client()
    for attempt in range(1, _MAX_HTTP_RETRIES + 1):
        try:
            resp = await client.post(
                url,
                json=json,
                data=data,
                files=files,
                headers=headers,
            )
            if (
                resp.status_code in _RETRYABLE_STATUS_CODES
                and attempt < _MAX_HTTP_RETRIES
            ):
                retry_after_raw = resp.headers.get("Retry-After")
                try:
                    delay = float(retry_after_raw) if retry_after_raw else 0.5 * (2 ** (attempt - 1))
                except ValueError:
                    delay = 0.5 * (2 ** (attempt - 1))
                delay = max(0.1, min(delay, 10.0))
                logger.warning(
                    "WhatsApp API transient HTTP %s (attempt %d/%d); retrying in %.2fs",
                    resp.status_code,
                    attempt,
                    _MAX_HTTP_RETRIES,
                    delay,
                )
                await asyncio.sleep(delay)
                continue
            resp.raise_for_status()
            return resp
        except httpx.TransportError as exc:
            if attempt >= _MAX_HTTP_RETRIES:
                raise
            delay = 0.5 * (2 ** (attempt - 1))
            logger.warning(
                "WhatsApp API transport error on attempt %d/%d (%s); retrying in %.2fs",
                attempt,
                _MAX_HTTP_RETRIES,
                exc,
                delay,
            )
            await asyncio.sleep(delay)
    raise RuntimeError("Unreachable retry state")

_MIME_EXT_MAP: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "application/pdf": ".pdf",
}

_DOC_MIME_MAP: dict[str, str] = {
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".pdf": "application/pdf",
    ".csv": "text/csv",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
}


def verify_webhook_signature(
    raw_body: bytes,
    signature_header: str | None,
    app_secret: str | None = None,
) -> bool:
    """Verify Meta X-Hub-Signature-256 HMAC-SHA256 header. Fails closed."""
    secret = app_secret if app_secret is not None else settings.WHATSAPP_APP_SECRET
    if not secret or not signature_header:
        return False
    if not signature_header.startswith("sha256="):
        return False

    provided_hex = signature_header.split("=", 1)[1].strip()
    if not provided_hex:
        return False

    expected_hex = hmac.new(
        secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected_hex, provided_hex)


def get_outbox() -> list[dict[str, Any]]:
    """Return a shallow copy of dry-run outbound messages."""
    return [dict(item) for item in _outbox]


def clear_outbox() -> None:
    """Clear all recorded dry-run outbound messages."""
    _outbox.clear()


def _sanitize_template_param(value: str) -> str:
    """Replace raw newlines/carriage returns/tabs with single spaces for Meta template rules."""
    replaced = str(value).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    return re.sub(r" +", " ", replaced).strip()


def _record_dry_run(
    *,
    to_phone: str,
    message_type: str,
    body: str | None = None,
    template_name: str | None = None,
    template_params: list[str] | None = None,
    file_path: str | None = None,
    caption: str | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "to_phone": to_phone,
        "message_type": message_type,
        "body": body,
        "template_name": template_name,
        "template_params": list(template_params or []),
        "file_path": file_path,
        "caption": caption,
        "sent_at": utc_now(),
    }
    _outbox.append(record)
    logger.info(
        "DRY_RUN WhatsApp [%s] -> +%s: %s",
        message_type,
        to_phone,
        body or template_name or file_path or "",
    )
    return {"dry_run": True, **record}


def _graph_base_url() -> str:
    version = settings.WHATSAPP_API_VERSION.strip("/")
    return f"https://graph.facebook.com/{version}"


def _auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.WHATSAPP_ACCESS_TOKEN}"}


async def send_text(phone: str, body: str) -> dict[str, Any]:
    """Send a plain text WhatsApp message (or record in dry-run outbox)."""
    to_phone = rbac.normalize_phone(phone)

    if settings.DRY_RUN_WHATSAPP:
        return _record_dry_run(
            to_phone=to_phone,
            message_type="text",
            body=body,
        )

    url = f"{_graph_base_url()}/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_phone,
        "type": "text",
        "text": {"preview_url": False, "body": body},
    }
    resp = await _post_with_retry(url, json=payload, headers=_auth_headers())
    return resp.json()


async def send_template(
    phone: str,
    template_name: str,
    params: list[str],
    language_code: str | None = None,
) -> dict[str, Any]:
    """Send a pre-approved Meta WhatsApp utility template message."""
    to_phone = rbac.normalize_phone(phone)
    sanitized_params = [_sanitize_template_param(p) for p in params]
    lang = language_code or settings.WHATSAPP_TEMPLATE_LANGUAGE

    if settings.DRY_RUN_WHATSAPP:
        return _record_dry_run(
            to_phone=to_phone,
            message_type="template",
            template_name=template_name,
            template_params=sanitized_params,
        )

    url = f"{_graph_base_url()}/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
    components: list[dict[str, Any]] = []
    if sanitized_params:
        components.append(
            {
                "type": "body",
                "parameters": [
                    {"type": "text", "text": param} for param in sanitized_params
                ],
            }
        )
    payload = {
        "messaging_product": "whatsapp",
        "to": to_phone,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": lang},
            "components": components,
        },
    }
    resp = await _post_with_retry(url, json=payload, headers=_auth_headers())
    return resp.json()


async def upload_and_send_document(
    phone: str,
    file_path: str | Path,
    caption: str | None = None,
) -> dict[str, Any]:
    """Upload a document to Meta Cloud API and send it to recipient phone."""
    to_phone = rbac.normalize_phone(phone)
    path = Path(file_path)

    if settings.DRY_RUN_WHATSAPP:
        return _record_dry_run(
            to_phone=to_phone,
            message_type="document",
            file_path=str(path),
            caption=caption,
        )

    if not path.is_file():
        raise FileNotFoundError(f"Document not found: {path}")

    mime_type = (
        _DOC_MIME_MAP.get(path.suffix.lower())
        or mimetypes.guess_type(path.name)[0]
        or "application/octet-stream"
    )
    base = _graph_base_url()
    phone_id = settings.WHATSAPP_PHONE_NUMBER_ID
    headers = _auth_headers()

    file_bytes = path.read_bytes()
    upload_resp = await _post_with_retry(
        f"{base}/{phone_id}/media",
        headers=headers,
        data={"messaging_product": "whatsapp", "type": mime_type},
        files={"file": (path.name, file_bytes, mime_type)},
    )
    media_id = upload_resp.json()["id"]

    doc_obj: dict[str, Any] = {"id": media_id, "filename": path.name}
    if caption:
        doc_obj["caption"] = caption

    msg_payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to_phone,
        "type": "document",
        "document": doc_obj,
    }
    msg_resp = await _post_with_retry(
        f"{base}/{phone_id}/messages",
        json=msg_payload,
        headers=headers,
    )
    return msg_resp.json()


async def download_media(media_id: str, dest_dir: str | Path) -> Path:
    """Download media from Meta Cloud API (2-step) or resolve local file in dry-run mode."""
    dest_path_dir = Path(dest_dir)
    dest_path_dir.mkdir(parents=True, exist_ok=True)

    if settings.DRY_RUN_WHATSAPP:
        candidate = Path(media_id)
        if candidate.is_file():
            if candidate.parent.resolve() == dest_path_dir.resolve():
                return candidate
            target = dest_path_dir / candidate.name
            shutil.copy2(candidate, target)
            return target
        raise FileNotFoundError(
            f"Dry-run download_media could not locate local file for media_id={media_id!r}"
        )

    base = _graph_base_url()
    headers = _auth_headers()
    client = _get_http_client()
    meta_resp = await client.get(f"{base}/{media_id}", headers=headers)
    meta_resp.raise_for_status()
    meta = meta_resp.json()
    media_url = meta["url"]
    mime_type = str(meta.get("mime_type") or "").split(";")[0].strip().lower()

    ext = (
        _MIME_EXT_MAP.get(mime_type)
        or (mimetypes.guess_extension(mime_type) if mime_type else None)
        or ".bin"
    )
    safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", media_id) or "media"
    target = dest_path_dir / f"{safe_id}{ext}"

    async with client.stream("GET", media_url, headers=headers) as dl_resp:
        dl_resp.raise_for_status()
        with target.open("wb") as out_file:
            async for chunk in dl_resp.aiter_bytes():
                out_file.write(chunk)

    return target
