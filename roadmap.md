# Setup, API Keys & Deployment Roadmap

Complete step-by-step guide for obtaining every required API key and credential, configuring `.env`, setting up the Python environment, testing locally, and deploying the **WhatsApp AI Monthly Expense Tracker** to production.

---

## Table of Contents

1. [Prerequisites](#1-prerequisites)
2. [Obtaining API Keys & Credentials](#2-obtaining-api-keys--credentials)
   - [2.1 Meta WhatsApp Business Cloud API](#21-meta-whatsapp-business-cloud-api)
   - [2.2 Pre-Approved Meta Utility Templates](#22-pre-approved-meta-utility-templates)
   - [2.3 Google Gemini API Key (`GEMINI_API_KEY`)](#23-google-gemini-api-key-gemini_api_key)
   - [2.4 OpenAI API Key (`OPENAI_API_KEY`)](#24-openai-api-key-openai_api_key)
   - [2.5 PostgreSQL `DATABASE_URL`](#25-postgresql-database_url)
3. [Environment Configuration (`.env`)](#3-environment-configuration-env)
4. [Local Python Virtual Environment (`.venv`) Setup](#4-local-python-virtual-environment-venv-setup)
5. [Running Locally & Testing](#5-running-locally--testing)
   - [5.1 Start the FastAPI Server](#51-start-the-fastapi-server)
   - [5.2 Test End-to-End Offline via `/dev/simulate` & `/dev/trigger-overdue-check`](#52-test-end-to-end-offline-via-devsimulate--devtrigger-overdue-check)
   - [5.3 Run Automated Tests (`pytest`) & Smoke Script](#53-run-automated-tests-pytest--smoke-script)
   - [5.4 Local Live Webhook Tunneling (Optional)](#54-local-live-webhook-tunneling-optional)
6. [Docker & Docker Compose Deployment](#6-docker--docker-compose-deployment)
7. [Production Go-Live Checklist](#7-production-go-live-checklist)

---

## 1. Prerequisites

- **Python:** 3.11+ (tested on Windows with Python 3.14.11; Docker image uses `python:3.12-slim`).
- **Meta Developer & Business Portfolio Account:** Required for live WhatsApp Cloud API messaging.
- **LLM Provider Account:** Google AI Studio (Gemini) or OpenAI (optional during offline development when `LLM_PROVIDER=mock`).
- **PostgreSQL 16+** (optional locally; SQLite `./data/expenses.db` is used by default, and PostgreSQL is recommended for production).
- **Docker & Docker Compose** (for containerized deployment).

---

## 2. Obtaining API Keys & Credentials

### 2.1 Meta WhatsApp Business Cloud API

All Meta credentials map to `WHATSAPP_*` variables in `.env`:

| Variable | Where to Obtain |
| :--- | :--- |
| `WHATSAPP_ACCESS_TOKEN` | Meta Business Settings -> System Users (permanent) or App Dashboard -> API Setup (24h temporary) |
| `WHATSAPP_PHONE_NUMBER_ID` | Meta App Dashboard -> WhatsApp -> API Setup (under **From** phone number) |
| `WHATSAPP_APP_SECRET` | Meta App Dashboard -> App Settings -> Basic -> **App Secret** |
| `WHATSAPP_VERIFY_TOKEN` | Custom random secret string you generate and paste into Meta Webhook setup |

#### Step 1: Create a Meta App
1. Sign in to [Meta for Developers](https://developers.facebook.com/).
2. Click **My Apps** -> **Create App**.
3. Choose **Other** -> **Business** as the app type.
4. Enter an app name (e.g., `Company Expense Tracker`), link your **Meta Business Portfolio**, and click **Create App**.
5. On the **Add products to your app** screen, locate **WhatsApp** and click **Set up**.

#### Step 2: Get Phone Number ID & Business Account ID
1. In the left sidebar, go to **WhatsApp** -> **API Setup**.
2. Under **Send and receive messages**:
   - Select your test number (or click **Add phone number** to register and verify a dedicated production business SIM/number via SMS or voice call).
   - Copy the **Phone number ID** -> this is `WHATSAPP_PHONE_NUMBER_ID`.
   - Copy the **WhatsApp Business Account ID (WABA ID)** (you will need this when managing templates and system user permissions).
3. If using the Meta test number for initial tests, add your own mobile numbers under **To** -> **Manage phone number list** (test numbers can only message verified recipient numbers).

#### Step 3: Access Token (Temporary vs. Permanent System User Token)
- **Option A — Temporary 24-Hour Token (Quick Testing Only):**
  1. On **WhatsApp** -> **API Setup**, click **Generate access token**.
  2. Copy it into `WHATSAPP_ACCESS_TOKEN`. It expires after 24 hours.
- **Option B — Permanent System User Token (Required for Production):**
  1. Open [Meta Business Settings](https://business.facebook.com/settings/).
  2. In the left menu, go to **Users** -> **System users**.
  3. Click **Add**, name it (e.g., `expense-tracker-bot`), and set role to **Admin**.
  4. Select the new system user and click **Assign Assets**:
     - Under **Apps**, assign your Meta App with **Full control** (`Manage app`).
     - Under **WhatsApp accounts**, assign your WhatsApp Business Account with **Full control** (`Manage WhatsApp business account`).
  5. Click **Generate new token**, select your Meta App, set token expiration to **Never** (or 60 days if enforced), and check these permissions:
     - `whatsapp_business_messaging`
     - `whatsapp_business_management`
  6. Copy the generated token immediately into `WHATSAPP_ACCESS_TOKEN` (Meta only displays it once).

#### Step 4: Get App Secret & Define Verify Token
1. In Meta App Dashboard, go to **App settings** -> **Basic**.
2. Click **Show** next to **App secret** and copy it to `WHATSAPP_APP_SECRET`.
   - Note: `POST /webhook` enforces HMAC-SHA256 `X-Hub-Signature-256` verification using `WHATSAPP_APP_SECRET` whenever `DEV_SIMULATION_MODE=false`.
3. Generate a strong random verify token locally, for example using PowerShell:
   ```powershell
   -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 32 | ForEach-Object {[char]$_})
   ```
   Save this exact value as `WHATSAPP_VERIFY_TOKEN` in `.env`.

#### Step 5: Configure Webhook URL & `messages` Subscription
1. Deploy your backend behind HTTPS (or start an HTTPS tunnel such as `ngrok http 8000` for local testing).
2. In Meta App Dashboard, go to **WhatsApp** -> **Configuration** -> **Webhook** -> **Edit**.
3. Set:
   - **Callback URL:** `https://<your-public-domain>/webhook`
   - **Verify token:** Exact value of `WHATSAPP_VERIFY_TOKEN` from `.env`
4. Click **Verify and save** (Meta sends `GET /webhook?hub.mode=subscribe&hub.verify_token=...&hub.challenge=...`, which `app/api/webhook.py` validates).
5. Click **Webhook fields** -> **Manage** and subscribe to **`messages`** (API version `v21.0` matches `WHATSAPP_API_VERSION=v21.0`).

---

### 2.2 Pre-Approved Meta Utility Templates

Meta WhatsApp Cloud API restricts free-form text messages (`send_text`) to recipients who have messaged your bot within the last **24-hour customer-service window**. Because automated daily digests (`23:55`) and 24-hour overdue alerts (`overdue_service.py`) may trigger after a manager has been inactive for >24 hours, the backend automatically switches to pre-approved **Utility Templates** when `DRY_RUN_WHATSAPP=false`.

Create both templates in **Meta Business Suite / WhatsApp Manager** -> **Account tools** -> **Message templates** -> **Create template**:

1. **Daily Summary Template (`WHATSAPP_DAILY_TEMPLATE_NAME=daily_expense_summary`)**
   - **Category:** `Utility`
   - **Name:** `daily_expense_summary`
   - **Language:** `English (US)` (`en_US`, matching `WHATSAPP_TEMPLATE_LANGUAGE=en_US`)
   - **Body:**
     ```text
     Daily Expense Summary: {{1}}
     ```
   - **Sample value for `{{1}}`:** `Synced 4 entries across 1 file. Pending drafts: 1 (Ali Raza +923001234567).`

2. **Overdue Escalation Template (`WHATSAPP_OVERDUE_TEMPLATE_NAME=overdue_expense_alert`)**
   - **Category:** `Utility`
   - **Name:** `overdue_expense_alert`
   - **Language:** `English (US)` (`en_US`)
   - **Body:**
     ```text
     Overdue Expense Alert: {{1}}
     ```
   - **Sample value for `{{1}}`:** `Employee: Ali Raza (+923001234567) | Entry: 450.00 USD | Missing Details: Project, Purpose, Subpart`

> **Note:** Meta rejects raw newlines (`\n`) and tabs (`\t`) inside template parameter strings. `app/services/whatsapp.py` (`send_template`) automatically normalizes newlines and tabs into spaces before sending. Wait until both templates show status **Active / Approved** before turning `DRY_RUN_WHATSAPP=false`.

---

### 2.3 Google Gemini API Key (`GEMINI_API_KEY`)

Recommended for cost-effective multimodal receipt, PDF, and unstructured text extraction (`gemini-2.5-flash`).

1. Visit [Google AI Studio](https://aistudio.google.com/).
2. Sign in with your Google account.
3. Click **Get API key** -> **Create API key** (select or create a Google Cloud project).
4. Copy the key (`AIza...`) into `.env`:
   ```dotenv
   LLM_PROVIDER=gemini
   GEMINI_API_KEY=AIzaSy...
   GEMINI_MODEL=gemini-2.5-flash
   ```
5. Enable billing on the associated Google Cloud project if you expect high company-wide volume beyond the free rate limits.

---

### 2.4 OpenAI API Key (`OPENAI_API_KEY`)

Alternative multimodal structured-output extractor (`gpt-4o-mini`).

1. Sign in to the [OpenAI Platform](https://platform.openai.com/).
2. Go to **Dashboard** -> **API keys** -> **Create new secret key**.
3. Name the key (e.g., `expense-tracker-prod`) and copy it (`sk-...`).
4. Add a payment method under **Settings** -> **Billing** so API calls are active.
5. Set in `.env`:
   ```dotenv
   LLM_PROVIDER=openai
   OPENAI_API_KEY=sk-...
   OPENAI_MODEL=gpt-4o-mini
   ```

> **Cost Tip:** Bare-amount messages (`450$`, `PKR 15000`), numbered/labeled follow-up replies, `cancel`, overdue alerts, and all manager/admin commands consume **0 LLM tokens** regardless of whether `gemini` or `openai` is enabled.

---

### 2.5 PostgreSQL `DATABASE_URL`

By default, the project uses local SQLite (`DATABASE_URL=sqlite:///./data/expenses.db`). `app/database.py` automatically normalizes `postgres://` and `postgresql://` URLs to `postgresql+psycopg://` (using `psycopg[binary]>=3.2`), and all ORM enums use `native_enum=False` for seamless SQLite/PostgreSQL parity.

- **Option A — Local PostgreSQL Installation:**
  1. Install PostgreSQL 16+ and create a role + database:
     ```sql
     CREATE USER expense_user WITH PASSWORD 'strong_password_here';
     CREATE DATABASE expenses OWNER expense_user;
     ```
  2. Set in `.env`:
     ```dotenv
     DATABASE_URL=postgresql+psycopg://expense_user:strong_password_here@localhost:5432/expenses
     ```

- **Option B — Docker Compose PostgreSQL (`postgres:16-alpine`):**
  `docker-compose.yml` provisions a `postgres` service on hostname `postgres` with default credentials `expense_user` / `expense_pass` / `expenses` (overridable via `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`). Set in `.env` when running via Docker Compose:
  ```dotenv
  DATABASE_URL=postgresql+psycopg://expense_user:expense_pass@postgres:5432/expenses
  ```

- **Option C — Managed Cloud PostgreSQL (Neon, Supabase, AWS RDS, Railway):**
  Copy your provider's connection string (with `?sslmode=require` if required by the cloud host):
  ```dotenv
  DATABASE_URL=postgresql+psycopg://user:password@db.example.com:5432/expenses?sslmode=require
  ```

---

## 3. Environment Configuration (`.env`)

Copy `.env.example` to `.env` if `.env` does not already exist, and fill in your values:

```powershell
Copy-Item .env.example .env
```

Reference of all variables in `.env.example` and `app/config.py`:

| Variable | Default / Example | Description |
| :--- | :--- | :--- |
| `DATABASE_URL` | `sqlite:///./data/expenses.db` | SQLite path or PostgreSQL URL (`postgresql+psycopg://...`) |
| `LLM_PROVIDER` | `mock` | `mock` (offline dev), `gemini`, or `openai` |
| `GEMINI_API_KEY` | `your-gemini-api-key` | Google AI Studio key (required if `LLM_PROVIDER=gemini`) |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Gemini model ID |
| `OPENAI_API_KEY` | `your-openai-api-key` | OpenAI key (required if `LLM_PROVIDER=openai`) |
| `OPENAI_MODEL` | `gpt-4o-mini` | OpenAI model ID |
| `WHATSAPP_ACCESS_TOKEN` | `""` | Meta Cloud API Bearer token |
| `WHATSAPP_PHONE_NUMBER_ID` | `""` | Meta WhatsApp Business Phone Number ID |
| `WHATSAPP_VERIFY_TOKEN` | `change-me-verify-token` | Secret token verified by `GET /webhook` |
| `WHATSAPP_APP_SECRET` | `""` | Meta App Secret used for `X-Hub-Signature-256` HMAC |
| `WHATSAPP_API_VERSION` | `v21.0` | Meta Graph API version |
| `WHATSAPP_DAILY_TEMPLATE_NAME` | `daily_expense_summary` | Meta utility template for daily manager digest |
| `WHATSAPP_OVERDUE_TEMPLATE_NAME` | `overdue_expense_alert` | Meta utility template for 24h+ overdue escalation |
| `WHATSAPP_TEMPLATE_LANGUAGE` | `en_US` | Template locale code |
| `INITIAL_ADMIN_PHONE` | `923000000000` | Seeded into `users` on first startup when `users` is empty (E.164 digits without `+`) |
| `INITIAL_ADMIN_NAME` | `System Admin` | Full name of seeded admin |
| `DEFAULT_CURRENCY` | `USD` | Default 3-letter ISO currency when omitted |
| `BATCH_SYNC_HOUR` | `23` | Hour (`0..23`) in `TIMEZONE` for daily Excel batch sync |
| `BATCH_SYNC_MINUTE` | `55` | Minute (`0..59`) in `TIMEZONE` for daily Excel batch sync |
| `OVERDUE_THRESHOLD_HOURS` | `24.0` | Hours before an unanswered `awaiting_details` entry alerts managers |
| `OVERDUE_CHECK_INTERVAL_MINUTES` | `60` | Interval (minutes) between periodic overdue sweeps |
| `TIMEZONE` | `UTC` | IANA timezone (e.g., `Asia/Karachi`, `America/New_York`, `UTC`) |
| `MAX_PDF_PAGES` | `5` | Max PDF pages parsed/rendered per statement upload |
| `DATA_DIR` | `./data` | Local archive folder for SQLite DB & downloaded receipts/PDFs |
| `EXPORTS_DIR` | `./exports` | Output folder for `Expenses_YYYY_MM.xlsx` files |
| `UNREGISTERED_REPLY_ENABLED` | `false` | If `true`, replies `"Unauthorized number."` to unknown numbers; if `false`, silently ignores |
| `DRY_RUN_WHATSAPP` | `true` | `true` captures outbound messages in memory; `false` sends live Meta API requests |
| `DEV_SIMULATION_MODE` | `true` | `true` enables `/dev/simulate` & `/dev/trigger-overdue-check` and skips HMAC check; **must be `false` in production** |

---

## 4. Local Python Virtual Environment (`.venv`) Setup

### Windows (PowerShell)

> **Important:** On Windows machines where the Microsoft Store `python` alias intercepts `python` / `python.exe`, invoke the installed Python 3.14 interpreter directly:

```powershell
cd "d:\AI Expense Tracker"

# 1. Create the virtual environment
& "C:\Users\Wattech5\AppData\Local\Python\pythoncore-3.14-64\python.exe" -m venv .venv

# 2. Install dependencies into .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```
,
### Linux / macOS

```bash
cd "/path/to/AI Expense Tracker"
python3 -m venv .venv
./.venv/bin/python -m pip install --upgrade pip
./.venv/bin/python -m pip install -r requirements.txt
```

---

## 5. Running Locally & Testing

### 5.1 Start the FastAPI Server

With `LLM_PROVIDER=mock`, `DRY_RUN_WHATSAPP=true`, and `DEV_SIMULATION_MODE=true` in `.env`, you can run and test the entire workflow locally with zero external API keys:

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Verify health check:

```powershell
Invoke-RestMethod -Uri "http://127.0.0.1:8000/health" -Method Get
```

Expected response: `{"status": "ok"}`. On startup, `init_db()` creates the tables and seeds `INITIAL_ADMIN_PHONE` (`923000000000` by default) as `admin`.

### 5.2 Test End-to-End Offline via `/dev/simulate` & `/dev/trigger-overdue-check`

Use PowerShell `Invoke-RestMethod` (or `curl`) against the running server:

1. **Seed an employee and manager using the seeded Admin (`923000000000`):**
   ```powershell
   Invoke-RestMethod -Uri "http://127.0.0.1:8000/dev/simulate" -Method Post -ContentType "application/json" -Body '{"phone_number":"923000000000","text":"add user 923001112233 employee Ali Raza"}'
   Invoke-RestMethod -Uri "http://127.0.0.1:8000/dev/simulate" -Method Post -ContentType "application/json" -Body '{"phone_number":"923000000000","text":"add user 923004445566 manager Sara Khan"}'
   ```

2. **Simulate Employee submitting a bare amount (`450$`) — 0 LLM tokens:**
   ```powershell
   Invoke-RestMethod -Uri "http://127.0.0.1:8000/dev/simulate" -Method Post -ContentType "application/json" -Body '{"phone_number":"923001112233","text":"450$"}'
   ```
   The response's `outbound_messages` shows the hardcoded prompt asking for `1. Project`, `2. Purpose`, `3. Subpart`.

3. **Simulate Employee answering with numbered details — 0 LLM tokens:**
   ```powershell
   Invoke-RestMethod -Uri "http://127.0.0.1:8000/dev/simulate" -Method Post -ContentType "application/json" -Body '{"phone_number":"923001112233","text":"1. Project Alpha\n2. Site cables\n3. Civil"}'
   ```
   The entry moves to `validated` (`synced_to_excel=False`) — still no Excel file created yet.

4. **Simulate an unanswered draft (`200$`) and test 24-hour overdue escalation immediately:**
   ```powershell
   Invoke-RestMethod -Uri "http://127.0.0.1:8000/dev/simulate" -Method Post -ContentType "application/json" -Body '{"phone_number":"923001112233","text":"200$"}'
   Invoke-RestMethod -Uri "http://127.0.0.1:8000/dev/trigger-overdue-check" -Method Post -ContentType "application/json" -Body '{"simulate_hours_ahead": 25.0}'
   ```
   The response lists the escalation alert sent to Sara Khan and System Admin containing Ali Raza's full name, `+923001112233`, `200.00 USD`, submission timestamp, and `Missing Details: Project, Purpose, Subpart`.

5. **Simulate Manager running `daily update` and `sync now`:**
   ```powershell
   Invoke-RestMethod -Uri "http://127.0.0.1:8000/dev/simulate" -Method Post -ContentType "application/json" -Body '{"phone_number":"923004445566","text":"daily update"}'
   Invoke-RestMethod -Uri "http://127.0.0.1:8000/dev/simulate" -Method Post -ContentType "application/json" -Body '{"phone_number":"923004445566","text":"sync now"}'
   ```
   This generates `./exports/Expenses_YYYY_MM.xlsx` containing **only** the validated `450.00 USD` entry (excluding the incomplete `200.00 USD` draft) with `Transactions` and `Project Summary` (`COUNTIF`/`SUMIF`) sheets.

### 5.3 Run Automated Tests (`pytest`) & Smoke Script

Run the full test suite (always uses isolated temp SQLite DBs and temp directories; never pollutes `./data` or `./exports`):

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

Run the end-to-end FastAPI `TestClient` smoke script:

```powershell
.\.venv\Scripts\python.exe scripts/smoke_test.py
```

### 5.4 Local Live Webhook Tunneling (Optional)

To test real WhatsApp messages from your phone against your local machine:
1. Set `DRY_RUN_WHATSAPP=false`, `DEV_SIMULATION_MODE=false`, `LLM_PROVIDER=gemini` (or `openai`), and fill in all `WHATSAPP_*` variables in `.env`.
2. Start `uvicorn`:
   ```powershell
   .\.venv\Scripts\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8000
   ```
3. Expose port `8000` over HTTPS (e.g., `ngrok http 8000`) and paste `https://<ngrok-id>.ngrok-free.app/webhook` into Meta's Webhook Callback URL.

---

## 6. Docker & Docker Compose Deployment

`Dockerfile` and `docker-compose.yml` package the FastAPI backend (`app`) together with PostgreSQL 16 (`postgres:16-alpine`).

1. **Update `.env` for Docker Compose PostgreSQL:**
   ```dotenv
   DATABASE_URL=postgresql+psycopg://expense_user:expense_pass@postgres:5432/expenses
   ```
   *(If you customize `POSTGRES_USER`, `POSTGRES_PASSWORD`, or `POSTGRES_DB` in `.env`, update `DATABASE_URL` to match.)*

2. **Build and start the stack:**
   ```powershell
   docker compose up -d --build
   ```

3. **Check service health and logs:**
   ```powershell
   docker compose ps
   docker compose logs -f app
   ```

4. **Persistent volumes:**
   - `./data:/app/data` — archived receipt images and PDFs.
   - `./exports:/app/exports` — generated `Expenses_YYYY_MM.xlsx` monthly workbooks.
   - `pgdata` — PostgreSQL data volume.

5. **Run tests inside the container (optional):**
   ```powershell
   docker compose exec app pytest -v
   ```

6. **Stop services:**
   ```powershell
   docker compose down
   ```
   *(Use `docker compose down -v` only if you want to wipe the PostgreSQL volume.)*

---

## 7. Production Go-Live Checklist

Before pointing live company employees at the server:

- [ ] **Security Modes:** Set `DEV_SIMULATION_MODE=false` (disables `/dev/*` routes and enforces `X-Hub-Signature-256` HMAC verification) and `DRY_RUN_WHATSAPP=false`.
- [ ] **Permanent Token:** Confirm `WHATSAPP_ACCESS_TOKEN` is a permanent System User token (not the 24-hour temporary token) with `whatsapp_business_messaging` and `whatsapp_business_management`.
- [ ] **Approved Templates:** Confirm `daily_expense_summary` and `overdue_expense_alert` are **Approved** in Meta WhatsApp Manager.
- [ ] **LLM Provider:** Set `LLM_PROVIDER=gemini` (with `GEMINI_API_KEY`) or `LLM_PROVIDER=openai` (with `OPENAI_API_KEY`).
- [ ] **Initial Admin & Timezone:** Set `INITIAL_ADMIN_PHONE` to the real admin's E.164 digits (without `+`), and set `TIMEZONE` (e.g., `Asia/Karachi`, `Europe/London`, `America/New_York`) so `BATCH_SYNC_HOUR:BATCH_SYNC_MINUTE` (`23:55`) and `daily update` reflect local company time.
- [ ] **Database:** Use PostgreSQL (`DATABASE_URL=postgresql+psycopg://...`) with automated volume/DB backups.
- [ ] **HTTPS Reverse Proxy:** Terminate TLS via Nginx, Caddy, Traefik, or a cloud load balancer in front of port `8000` so Meta webhooks hit `https://<your-domain>/webhook`.
- [ ] **Onboard Staff:** From the admin's WhatsApp chat, send `add user <phone> manager <name>` and `add user <phone> employee <name>` for each team member.
