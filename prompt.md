# Build Directive for Google Antigravity

Read `brain.md` completely before creating or modifying any files. Treat `brain.md` as the strict architectural contract. Do not deviate from its token-optimization rules, RBAC enforcement model, 24-hour overdue escalation logic, or directory structure.

## Execution Rules
1. **Production-grade code only:** Write complete, runnable, strictly typed Python 3.11+ code. No `TODO` stubs, no skipped handlers, and no mock placeholders inside production paths (only keep the explicit `LLM_PROVIDER=mock` and `DRY_RUN_WHATSAPP=true` test modes defined in `brain.md`).
2. **Strict Separation of Concerns:**
   *   `state_machine.py` must NEVER call `excel_service.py`.
   *   `rbac.py` must execute BEFORE any call to `llm_extractor.py` or `media_parser.py`.
   *   Simple bare-amount messages (e.g., `450$`, `$450.50`, `450 USD`) and structured numbered follow-up replies MUST be handled with deterministic regex at **0 LLM tokens**.
   *   `overdue_service.py` must operate purely via SQL and deterministic templates at **0 LLM tokens**.
3. **Multi-item Bank Statement PDFs:** When a PDF yields multiple transactions, stage each transaction in `expense_entries` with `status='awaiting_details'` and prompt the employee sequentially (one pending entry at a time, showing progress like `[Item 1 of 4]`) until all are completed or cancelled.
4. **Excel Formatting:** Style `Expenses_YYYY_MM.xlsx` with Calibri font, `#1E2666` header background, bold white header text, currency format `#,##0.00`, auto-fit column widths, frozen top row, and a second `Project Summary` sheet using native Excel `SUMIF` / `COUNTIF` formulas.

---

## Phased Build Plan

Execute these phases in order, verifying imports and syntax as you progress:

### Phase 1: Project Scaffold, Config & Database
*   Create `requirements.txt`, `.env.example`, `Dockerfile`, and `docker-compose.yml`.
*   Implement `app/config.py` using `pydantic-settings` with all required variables (`DATABASE_URL`, `LLM_PROVIDER`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_APP_SECRET`, `WHATSAPP_DAILY_TEMPLATE_NAME`, `WHATSAPP_OVERDUE_TEMPLATE_NAME`, `INITIAL_ADMIN_PHONE`, `INITIAL_ADMIN_NAME`, `DEFAULT_CURRENCY`, `BATCH_SYNC_HOUR`, `BATCH_SYNC_MINUTE`, `OVERDUE_THRESHOLD_HOURS`, `OVERDUE_CHECK_INTERVAL_MINUTES`, `TIMEZONE`, `DRY_RUN_WHATSAPP`, `DEV_SIMULATION_MODE`).
*   Implement `app/database.py` and `app/models.py` matching the exact schema in `brain.md`, including `overdue_notified_at` and `updated_at` on `ExpenseEntry`. Auto-seed `INITIAL_ADMIN_PHONE` on startup if the `users` table is empty.
*   Implement `app/schemas.py` with strict Pydantic models for LLM structured extraction (`ExtractedExpense`, `ExtractedBatch`), WhatsApp webhook payloads, and `/dev/simulate` requests.

### Phase 2: RBAC, WhatsApp Transport & Media Processing
*   Implement `app/services/rbac.py` with E.164 phone normalization and role-checking helpers (`get_active_managers_and_admins`, role assertions).
*   Implement `app/services/whatsapp.py` supporting:
    *   HMAC-SHA256 `X-Hub-Signature-256` verification.
    *   `send_text(phone, body)`, `send_template(phone, template_name, params)`, `upload_and_send_document(phone, file_path, caption)`, and `download_media(media_id, dest_dir)`.
    *   Clean `DRY_RUN_WHATSAPP=true` mode that records outbound messages (recipient phone, message type, content) in an inspectable in-memory buffer + logs so tests and `/dev/simulate` can verify both employee replies and manager alerts.
*   Implement `app/services/media_parser.py` using `pymupdf` (`fitz`) for digital PDFs and `Pillow` for receipt resizing (max 1024 px, JPEG quality 80).

### Phase 3: Stateless Multimodal LLM Extractor
*   Implement `app/services/llm_extractor.py` supporting:
    *   `gemini` (using `google-genai` with JSON schema response).
    *   `openai` (using `openai` structured outputs).
    *   `mock` (deterministic heuristic parser for zero-cost offline testing and `pytest`).
*   Keep prompts minimal and stateless—pass ONLY the current text/image/PDF snippet and the JSON schema. Never pass conversation history.

### Phase 4: Zero-Token Validation State Machine, Overdue Escalation & Manager Commands
*   Implement `app/services/state_machine.py`:
    *   Implement `get_missing_fields(entry) -> list[str]` returning missing fields among `["Amount", "Project", "Purpose", "Subpart"]`.
    *   Exact flow for `"450$"` -> regex extraction (0 tokens) -> `awaiting_details` -> hardcoded 3-question reply -> numbered or free-form follow-up merge -> `validated` (`synced_to_excel=False`).
    *   Support partial follow-up answers (e.g., if employee only provides Project, save Project and re-ask only for Purpose and Subpart).
    *   Support `cancel` to discard an active `awaiting_details` record.
    *   Support sequential prompting for multi-transaction PDFs.
*   Implement `app/services/overdue_service.py`:
    *   `notify_overdue_drafts(db, now_utc=None) -> list[dict]`: finds all `awaiting_details` entries where `created_at <= now_utc - timedelta(hours=OVERDUE_THRESHOLD_HOURS)` and `overdue_notified_at IS NULL`.
    *   Joins with `users` to extract `full_name` and `phone_number`.
    *   Builds a consolidated alert per active manager/admin listing each overdue employee's **full name**, **phone number**, **amount & currency (or raw input)**, **submission timestamp**, and **exact missing details** via `get_missing_fields(entry)`.
    *   Dispatches via `whatsapp.py` and updates `overdue_notified_at = now_utc` inside a transaction.
*   Implement `app/services/manager_commands.py`:
    *   `daily update`: deterministic SQL summary of today's validated entries (grouped by project and currency) + unsynced count + incomplete/overdue drafts summary (with name, phone, amount, and missing fields).
    *   `pending status`: lists every unresolved `awaiting_details` entry with employee name, phone number, amount, age in hours, and missing details.
    *   `sync now` / `update excel`: triggers `excel_service.sync_pending_entries(triggered_by="manager_manual", ...)` and dispatches the updated `.xlsx` to the manager.
    *   `get sheet`: sends the current month's `.xlsx` (or specified `YYYY-MM`).
    *   Admin commands: `add user <phone> <role> <name>`, `remove user <phone>`, `list users`.

### Phase 5: Atomic Excel Batch Service, Scheduler & API Routes
*   Implement `app/services/excel_service.py` with `asyncio.Lock`, atomic temp-file writes, `Transactions` + `Project Summary` sheets, and required styling (`Calibri`, `#1E2666` header).
*   Implement `app/services/scheduler.py` with `APScheduler`:
    *   Job 1: Daily batch sync at `BATCH_SYNC_HOUR:BATCH_SYNC_MINUTE` in `TIMEZONE` (runs `notify_overdue_drafts`, syncs validated entries to Excel, notifies active managers).
    *   Job 2: Interval sweep every `OVERDUE_CHECK_INTERVAL_MINUTES` calling `notify_overdue_drafts`.
*   Implement `app/api/webhook.py` (`GET /webhook`, `POST /webhook` with `wamid` idempotency + `BackgroundTasks`).
*   Implement `app/api/simulator.py` (enabled only when `DEV_SIMULATION_MODE=true`):
    *   `POST /dev/simulate`: simulates an inbound WhatsApp message and returns all captured outbound messages.
    *   `POST /dev/trigger-overdue-check`: accepts an optional `simulate_hours_ahead` float so local developers can test 24-hour non-response alerts immediately without waiting 24 hours.
*   Wire everything in `app/main.py` with FastAPI `lifespan` startup/shutdown hooks.

### Phase 6: Automated Verification Suite
Write and run `pytest` tests covering:
1. `test_rbac.py`: Unregistered number blocked; employee blocked from `daily update`, `pending status`, and `sync now`; manager allowed both employee logging and manager commands; admin can add/remove users.
2. `test_state_machine.py`:
   *   Employee sends `"450$"` -> verifies LLM was NOT called (0 tokens), row saved as `awaiting_details`, bot asks for Project, Purpose, Subpart, and NO Excel file exists yet.
   *   Employee replies with numbered details -> row transitions to `validated` with `synced_to_excel=False`, still NO Excel file created.
   *   Duplicate `wamid` ignored.
3. `test_overdue_escalation.py`:
   *   Employee sends `"450$"` and never replies. *   Sweep at +23 hours -> verifies NO manager alert sent. *   Sweep at +24.1 hours -> verifies manager receives alert containing employee's full name, phone number, `450.00 USD`, and exact missing details (`Project, Purpose, Subpart`), and verifies `overdue_notified_at` is populated and Excel still does NOT contain the incomplete row. *   Second sweep at +25 hours -> verifies NO duplicate alert is sent. *   Partial-reply case: second employee sends `"120$"`, replies only `Project: Alpha`, then goes silent for 24+ hours -> verifies manager alert lists ONLY `Purpose, Subpart` as missing (not `Project`).
4. `test_excel_batch.py`: Multiple validated entries staged (plus one incomplete draft) -> batch sync executes -> verifies `Expenses_YYYY_MM.xlsx` contains ONLY validated rows, both sheets exist, `#1E2666` header styling and `SUMIF`/`COUNTIF` formulas are present, and validated DB rows flip to `synced_to_excel=True`.
5. `test_manager_commands.py`: Manager calls `daily update` and `pending status` before sync (sees today's staged totals and pending employee details) -> manager calls `sync now` -> verifies immediate Excel generation and document dispatch.

---

## Final Verification Before Completing
1. Run `pytest -v` and fix any failures until 100% of tests pass.
2. Run a local smoke script using FastAPI `TestClient` simulating:
   *   Employee A sending `"450$"`, completing the 3 questions. *   Employee B sending `"200$"` and never replying -> triggering the overdue check at `+25h` -> printing the exact manager escalation alert containing Employee B's name, phone number, and missing fields.
   *   Manager triggering `"daily update"` and `"sync now"`, confirming the generated `.xlsx` includes Employee A's entry and excludes Employee B's incomplete entry.
3. Output a concise summary of:
   *   Files created
   *   Test results
   *   Exact terminal commands to start the server and test locally via `/dev/simulate` and `/dev/trigger-overdue-check`