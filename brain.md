# System Architecture & Specification: WhatsApp AI Monthly Expense Tracker

## 1. Core Architecture Philosophy
This system is a **hybrid deterministic-AI backend** designed for company-wide monthly expense tracking over WhatsApp.
*   **Deterministic Python handles:** Authentication, Role-Based Access Control (RBAC), webhook deduplication, missing-field state tracking, 24-hour unanswered-draft escalation, 24-hour data staging, SQL aggregation, and `.xlsx` generation (**0 LLM tokens**).
*   **Stateless LLM handles ONLY:** Structured JSON extraction from unstructured text, receipt images, or parsed bank statement text. Never run an open-ended chat loop or let an LLM directly read/write Excel files.

---

## 2. Tech Stack
*   **Runtime:** Python 3.11+
*   **API Framework:** FastAPI + Uvicorn (async webhooks with `BackgroundTasks` for immediate `200 OK` responses to Meta).
*   **Database:** SQLAlchemy 2.0 with **SQLite** by default (`sqlite:///./data/expenses.db`) and full **PostgreSQL** compatibility via `DATABASE_URL`.
*   **Validation:** Pydantic v2 (`pydantic-settings` for environment configuration).
*   **WhatsApp Transport:** Official Meta WhatsApp Business Cloud API (`httpx` async client).
*   **Document & Image Processing:** `pymupdf` (`fitz`) for digital PDF text extraction, `Pillow` for receipt image resizing/compression (max 1024 px longest edge, JPEG quality 80).
*   **Excel Engine:** `openpyxl` with atomic file writes (`temp.xlsx` -> `os.replace`) protected by an async lock.
*   **Scheduler:** `APScheduler` (`AsyncIOScheduler`) running two jobs:
    1. Daily 24-hour Excel batch flush and manager digest.
    2. Periodic overdue-draft sweep (checks for unanswered follow-up prompts older than 24 hours).
*   **LLM Client:** Provider-agnostic structured extractor (`LLM_PROVIDER=gemini|openai|mock`) enforcing strict JSON Schema output.

---

## 3. Role-Based Access Control (RBAC)
Permissions are enforced in deterministic code on every incoming webhook **before** invoking any AI model.

| Role | Allowed Capabilities |
| :--- | :--- |
| **Unregistered** | Silently ignored or receives a static `"Unauthorized number"` reply (configurable). **0 tokens spent.** |
| **Employee** | Submit expenses (text, receipt photos, PDFs), answer follow-up detail prompts, cancel their own pending draft (`cancel`). **Blocked from all manager commands and Excel access.** |
| **Manager** | All Employee capabilities + `daily update`, `sync now` / `update excel`, `get sheet` (downloads current `.xlsx`), `pending status` (lists incomplete/overdue employee drafts). Receives the automated 24-hour digest and 24-hour unanswered-draft escalation alerts. |
| **Admin** | All Manager capabilities + `add user <E164_phone> <role> <name>`, `remove user <E164_phone>`, `list users`. |

---

## 4. Database Schema

### `users`
*   `id` (PK, Integer)
*   `phone_number` (String, Unique, Indexed, E.164 format without `+`, e.g., `923001234567`)
*   `full_name` (String)
*   `role` (Enum: `employee`, `manager`, `admin`)
*   `is_active` (Boolean, default `True`)
*   `created_at` (DateTime UTC)

### `processed_messages` (Idempotency Guard)
*   `wamid` (PK, String — Meta WhatsApp Message ID to prevent duplicate entries on webhook retries)
*   `received_at` (DateTime UTC)

### `expense_entries` (24-Hour Staging Buffer & Ledger)
*   `id` (PK, Integer)
*   `user_id` (FK -> `users.id`)
*   `wamid` (String, Indexed)
*   `amount` (Numeric(12, 2), Nullable until extracted)
*   `currency` (String(10), default `USD` or configurable `DEFAULT_CURRENCY`)
*   `expense_date` (Date, defaults to submission date if not on receipt)
*   `project` (String(120), Nullable — **Mandatory before validation**)
*   `purpose` (String(255), Nullable — **Mandatory before validation**)
*   `subpart` (String(120), Nullable — **Mandatory before validation**)
*   `source_type` (Enum: `text`, `image`, `pdf`)
*   `media_local_path` (String, Nullable — local archive path of original receipt/PDF)
*   `raw_input` (Text — original message or extracted OCR snippet for audit)
*   `status` (Enum: `awaiting_details`, `validated`, `cancelled`)
*   `synced_to_excel` (Boolean, default `False`, Indexed)
*   `synced_at` (DateTime UTC, Nullable)
*   `overdue_notified_at` (DateTime UTC, Nullable, Indexed — set once the manager has been alerted about a 24-hour non-response to prevent duplicate spam)
*   `created_at` (DateTime UTC, Indexed)
*   `updated_at` (DateTime UTC)

### `sync_logs`
*   `id` (PK, Integer)
*   `triggered_by` (Enum: `cron_24h`, `manager_manual`)
*   `triggered_by_phone` (String, Nullable)
*   `rows_synced` (Integer)
*   `excel_filename` (String)
*   `executed_at` (DateTime UTC)

---

## 5. Deterministic Validation State Machine & Token Optimization

### Step A: Ingestion & Fast-Path Routing
1. Verify Meta `X-Hub-Signature-256` (skipped only when `DEV_SIMULATION_MODE=true`).
2. Check `processed_messages` for `wamid`. If seen, return `200 OK` immediately.
3. Lookup sender in `users`. Reject if inactive or missing.
4. Check if text matches a deterministic command (`cancel`, `daily update`, `sync now`, `update excel`, `get sheet`, `pending status`, `add user ...`, `remove user ...`, `list users`).
   *   If an `employee` attempts a manager/admin command, reply with a static access-denied message (**0 tokens**).
5. Check if sender currently has an open `expense_entries` row with `status = 'awaiting_details'`:
   *   **Yes -> Follow-Up Merge Mode:** Attempt zero-token regex parsing first (handles numbered replies like `1. Project A \n 2. Site cables \n 3. Civil` or labeled `Project: ...`). Only call the lightweight text LLM extractor if the reply is unstructured free-form prose.
   *   **No -> New Expense Extraction Mode:**
       *   **Simple amount regex fast-path:** If text is strictly an amount (e.g., `450$`, `$450`, `450 USD`, `PKR 15000`), parse `amount` and `currency` with regex (**0 LLM tokens**), create an `awaiting_details` row, and ask the 3 mandatory questions immediately.
       *   **Rich text:** Call LLM JSON extractor once.
       *   **Receipt image:** Download media -> resize to max 1024 px via Pillow -> call vision LLM JSON extractor once.
       *   **Bank statement PDF:** Extract text with `pymupdf`. If selectable text exists, send text chunks to JSON extractor (returns a list of line items). If scanned PDF (no text), render pages to compressed images (capped by `MAX_PDF_PAGES=5`) and run vision extraction.

### Step B: Mandatory Pre-Entry Gate & Missing-Field Helper
Provide a deterministic helper `get_missing_fields(entry) -> list[str]` checking `Amount`, `Project`, `Purpose`, and `Subpart`.

An entry **cannot** be marked `validated` or queued for Excel until `get_missing_fields(entry)` is empty (`[]`):
*   If any required field is missing:
    *   Save/keep row with `status = 'awaiting_details'`.
    *   Reply with a **hardcoded template** asking ONLY for the missing fields:
        ```text
        Recorded: 450.00 USD (Pending Details)
        Please reply with the missing information before I log this:
        1. Project:
        2. Purpose:
        3. Subpart:
        (Send "cancel" to discard this entry)
        ```
*   Once all required fields exist:
    *   Update `status = 'validated'` and keep `synced_to_excel = False`.
    *   Send a static confirmation message (**0 tokens**). **Do NOT open or modify the Excel file.**

---

## 6. 24-Hour Batch Writer, Overdue Escalation & Manager Controls

### A. 24-Hour Unanswered Draft Escalation (Zero-Token SLA Monitor)
If an employee submits an expense (e.g., `450$`) and fails to supply the required follow-up details within `OVERDUE_THRESHOLD_HOURS` (default: `24` hours):
1. A scheduled sweep runs every `OVERDUE_CHECK_INTERVAL_MINUTES` (default: `60` minutes) AND immediately before the daily 24-hour digest.
2. Query `expense_entries` joined with `users` where:
   *   `status == 'awaiting_details'`
   *   `created_at <= utc_now() - timedelta(hours=OVERDUE_THRESHOLD_HOURS)`
   *   `overdue_notified_at IS NULL`
3. For each matching entry, compute exact missing fields via `get_missing_fields(entry)` (e.g., `Project, Purpose, Subpart` or `Purpose, Subpart` if the employee only answered partially).
4. Format a deterministic escalation message (**0 LLM tokens**) and send it to every active `manager` and `admin`:
   ```text
   ⚠️ Unanswered Expense Alert (24h+ Overdue)
   - Employee: Ali Raza (+923001234567)
   - Entry: 450.00 USD (submitted 2026-12-10 14:15 UTC)
   - Missing Details: Project, Purpose, Subpart
   - Status: Held out of Excel until details are provided.
   ```
   *(If multiple entries are overdue in the same sweep, combine them into one consolidated message per manager to minimize WhatsApp template/message costs.)*
5. Stamp `overdue_notified_at = utc_now()` on all alerted rows so the manager is not spammed on subsequent sweeps.
6. The entry remains `awaiting_details` (never written to Excel) so if the employee finally replies later, it can still be completed and validated.

### B. Scheduled 24-Hour Excel Batch Sync (Default: Daily at 23:55 Local Time)
1. Run the overdue check first so any newly 24h+ overdue entries are escalated.
2. Query all `expense_entries` where `status = 'validated'` and `synced_to_excel = False`.
3. Group entries by `YYYY_MM` based on `expense_date`.
4. For each month workbook `exports/Expenses_YYYY_MM.xlsx`:
   *   Acquire async file lock.
   *   Create workbook if absent; otherwise load existing workbook.
   *   Append new rows to `Transactions` sheet.
   *   Rebuild `Project Summary` sheet with dynamic `SUMIF` and `COUNTIF` formulas per unique project.
   *   Apply formatting: **Calibri** font, `#1E2666` dark navy header fill with bold white text, frozen top row, auto-adjusted column widths, `#,##0.00` number format.
   *   Write to a temporary file and atomically replace target `.xlsx`.
5. Mark synced rows `synced_to_excel = True` and set `synced_at`.
6. Record a row in `sync_logs`.
7. Notify all active `manager` users with the daily summary (totals by project, entries synced, plus a compact summary count/list of any still-unresolved `awaiting_details` drafts with employee name and phone number). Use a pre-approved Meta Utility Template if outside the 24-hour customer-service window.

### C. Manager On-Demand Commands
*   `daily update`: Queries SQL for today's `validated` entries (both synced and pending sync), totals by currency and project, plus a list of any incomplete/overdue drafts (showing Employee Name, Phone Number, Amount, and Missing Details). Formatted deterministically (**0 tokens**).
*   `pending status`: Lists all unresolved `awaiting_details` entries across all employees with Employee Name, Phone Number, Amount, Age (hours), and Missing Details (**0 tokens**).
*   `sync now` / `update excel`: Immediately triggers the batch-writer service above, updates the `.xlsx`, and replies with rows synced + sends the updated `.xlsx` document via WhatsApp Media Upload API.
*   `get sheet` (optional `YYYY-MM`): Uploads and sends the requested monthly `.xlsx` directly to the manager's WhatsApp chat.

---

## 7. Directory Structure
```text
expense-tracker-whatsapp/
├── brain.md
├── prompt.md
├── requirements.txt
├── .env.example
├── Dockerfile
├── docker-compose.yml
├── data/                       # SQLite DB & archived receipts (gitignored)
├── exports/                    # Generated Expenses_YYYY_MM.xlsx files (gitignored)
├── app/
│   ├── __init__.py
│   ├── main.py                 # FastAPI app, lifespan (DB init + APScheduler)
│   ├── config.py               # Pydantic settings
│   ├── database.py             # SQLAlchemy engine & session dependency
│   ├── models.py               # ORM tables (User, ExpenseEntry, ProcessedMessage, SyncLog)
│   ├── schemas.py              # Pydantic extraction & API schemas
│   ├── api/
│   │   ├── webhook.py          # GET/POST /webhook (Meta Cloud API)
│   │   └── simulator.py        # POST /dev/simulate & POST /dev/trigger-overdue-check
│   ├── services/
│   │   ├── rbac.py             # Phone normalization & role verification
│   │   ├── whatsapp.py         # Meta Cloud API send text/template/document + download media
│   │   ├── media_parser.py     # PyMuPDF text extraction + Pillow image compression
│   │   ├── llm_extractor.py    # Stateless JSON extractor (Gemini / OpenAI / Mock)
│   │   ├── state_machine.py    # Core router, zero-token regex, follow-up merger, missing-field helper
│   │   ├── manager_commands.py # Daily update SQL aggregates, pending status, instant sync, user admin
│   │   ├── excel_service.py    # Atomic OpenPyXL batch writer + styling
│   │   ├── overdue_service.py  # 24-hour unanswered-draft detector & manager alert dispatcher
│   │   └── scheduler.py        # APScheduler 24-hour batch job + periodic overdue sweep
└── tests/
    ├── conftest.py
    ├── test_rbac.py
    ├── test_state_machine.py
    ├── test_overdue_escalation.py
    ├── test_excel_batch.py
    └── test_manager_commands.py
```

---

## 8. Non-Negotiable Engineering Guardrails
1. **Zero per-message Excel I/O:** `excel_service.py` must NEVER be imported or called inside employee message ingestion. It may ONLY be invoked by `scheduler.py` or the manager `sync now` command.
2. **24-Hour Non-Response Accountability:** Incomplete drafts (`awaiting_details`) must NEVER enter Excel. If unanswered for 24+ hours, `overdue_service.py` must notify active managers with the employee's full name, phone number, submitted amount/raw entry, and exact missing fields at **0 LLM tokens**, and stamp `overdue_notified_at` so it does not double-alert.
3. **Webhook non-blocking:** `POST /webhook` must validate signature, record `wamid`, enqueue processing in `BackgroundTasks`, and return `200 OK` within 500 ms.
4. **Dry-run & Simulator Parity:** When `DRY_RUN_WHATSAPP=true`, `whatsapp.py` logs and stores outbound replies in memory so `pytest` and `/dev/simulate` can inspect exact bot and manager notifications without hitting Meta's live API.
5. **No Hardcoded Secrets:** All API keys, Meta tokens, verify tokens, and initial admin phone numbers must load strictly from `.env`.