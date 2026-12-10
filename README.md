# Dynamic Fleet Scheduler

## What This Project Is
Dynamic Fleet Scheduler is a bi-weekly (14-day) vehicle and driver scheduling and dispatch web app built with Streamlit. It generates Morning and Afternoon schedules for 1-person and 2-person crews, enforces fatigue and qualification guardrails, supports mid-cycle schedule freezes, and provides a transactional shift-swap, giveaway, open-shift pickup, and PTO portal with calendar exports.

Access is organized into a 3-tier model enforced on the server:
1. **Shared App Passcode (Entry Gate):** Blocks unauthenticated visitors before any schedule, roster, or swap data loads. Dispatch Managers can rotate the passcode at any time to invalidate open Driver sessions on their next interaction.
2. **Driver Personal PINs & Privacy Redaction:** After passing the entry gate, drivers self-register a strong 4–6 digit personal PIN (trivial or guessable patterns are rejected) to view their own call-outs/notes and submit requests. Other drivers' free-text PTO/swap notes, email addresses, draft schedules, and called-out driver names are redacted across all Driver-facing views and calendar exports.
3. **Dispatch Manager Mode:** Authenticated with an allowlisted manager email and Manager PIN. Unlocks CP-SAT solver controls, the private Draft Sandbox, fleet/roster editing, swap approvals and reverts, 60-day attendance/call-out ledgers, full Excel import/export, passcode rotation, and Driver PIN resets.

## How It's Built & Key Choices
Scheduling optimization runs on **Google OR-Tools (CP-SAT)** over a 14-day horizon, enforcing hard rules—single assignment per seat, at most one shift per driver per day, shift-window and availability limits, a 6-consecutive-day fatigue cap, 2-person crew qualifications, and mid-cycle freeze locks—while balancing coverage, target-shift equity, historical fairness, vehicle preferences, and consecutive work blocks. Non-solution solver outcomes (`INFEASIBLE`, `TIMEOUT`, `MODEL_INVALID`) never overwrite active schedules.

Persistence uses **Neon Serverless PostgreSQL** via async SQLAlchemy 2.0 on a dedicated background event loop so Streamlit reruns execute non-blocking transactions with canonical row locking (`SystemConstraintParamsORM` first, then active metadata rows in ascending ID order). Schema evolution is managed through **Alembic migrations** (`0001` baseline/security/swap/email schema upgrades and `0002` case-insensitive unique Driver PIN index) rather than ad-hoc table creation.

Authentication and authorization are **fail-closed by default**—entry passcode, Driver PIN, and Manager login refuse access when credentials are unset unless `DEV_DEMO_AUTH=true` is explicitly enabled for local development. Credentials are stored as salted `scrypt` hashes, verified with constant-time comparisons, and never kept in plaintext session state. Server-side RBAC guards every privileged read, mutation, and `.xlsx` export.

Operational UX includes a **Draft Sandbox** where managers can run what-if schedules and inspect a per-driver 14-day visual comparison against the Previous/Published schedule before publishing, **fill-in / on-call driver** support with eligibility-aware open-shift alerts, **Driver auto-refresh** that detects newer published timestamps in PostgreSQL on interaction (alongside a sidebar **Refresh Schedule** button), and Swap Portal validation that blocks same-day pickup, giveaway, and cross-day double-booking conflicts before submission. Natural-language swap parsing via **Gemini AI** is gated behind a feature flag (`GEMINI_SWAP_ENABLED=false` by default) so upstream AI outages never disrupt core dispatch workflows.

## Architecture & Verification
The automated test suite covers auth/RBAC enforcement, CP-SAT scheduling and mid-cycle freeze constraints, fatigue and qualification guardrails, transactional swap/PTO/call-out workflows, fill-in driver eligibility, Excel/ICS exports, and Alembic migrations (500+ automated unit and async integration tests, plus opt-in live PostgreSQL integration tests). Key architecture decisions are documented in [docs/DECISIONS.md](docs/DECISIONS.md).

---

## Local Setup, Secrets & Deployment

### 1. Install Dependencies
Requires Python 3.11+. Create a virtual environment and install runtime + dev dependencies:

```bash
uv venv .venv
source .venv/bin/activate   # Windows PowerShell: .venv\Scripts\Activate.ps1
uv pip install -e ".[dev]"
```

### 2. Configure Secrets & Environment
Copy `.env.example` to `.env` and/or `.streamlit/secrets.toml.example` to `.streamlit/secrets.toml` (startup loads `.env` via `python-dotenv` alongside Streamlit secrets):

- **Required:**
  - `DATABASE_URL` — PostgreSQL connection URL for runtime (use `LOCAL_DEV_DATABASE_URL` when pointing local development at a Neon dev branch or local PostgreSQL instance).
  - `APP_ACCESS_PASSCODE` — Initial shared app entry passcode (seeded into `app_security_settings` on first boot; rotatable in Manager Mode).
  - `DESIGNATED_MANAGER_EMAILS` — Allowlisted Dispatch Manager email addresses.
  - `MANAGER_PIN` — Dispatch Manager authentication PIN.
- **Optional:**
  - `GEMINI_SWAP_ENABLED` — Feature flag for the Gemini natural-language swap assistant (default `"false"`), paired with `GEMINI_MODEL` (default `"gemini-2.5-flash-lite"`) and `GEMINI_API_KEY`.
  - `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_FROM`, `SMTP_PASSWORD` — Outbound email notification settings.
  - `DEFAULT_DRIVER_EMAIL_DOMAIN` — Fallback email domain for newly added drivers without an explicit email (default `"example.com"`).
  - `DEV_DEMO_AUTH` — Set to `"true"` only if intentionally enabling local demo auth defaults.

### 3. Run Database Migrations (Local & Production Deploy Step)
Before starting the app against a new or upgraded database, run Alembic migrations (`0001` and `0002`) against a **direct (non-`-pooler`)** PostgreSQL connection URL (Alembic enforces `lock_timeout = '5s'` and `statement_timeout = '30s'`):

```bash
alembic upgrade head
```

### 4. Launch & Verify
Start the Streamlit app:

```bash
streamlit run app.py
```

Run the automated test suite:

```bash
pytest
```
