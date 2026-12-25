# Dynamic Fleet Scheduler

## What This Project Is
Dynamic Fleet Scheduler is a bi-weekly (14-day) vehicle and driver scheduling and dispatch web app pairing a **Python / Streamlit + Google OR-Tools** backend with an embedded **React 18 + TypeScript 5 Interactive Schedule Board**. It generates Morning and Afternoon schedules for 1-person and 2-person crews, enforces fatigue and qualification guardrails, supports mid-cycle schedule freezes and on-demand fill-in drivers, and provides both direct board interactions and a transactional shift-swap, giveaway, open-shift pickup, and PTO portal with calendar exports.

Access is organized into a 3-tier model enforced on the server:
1. **Shared App Passcode (Entry Gate):** Blocks unauthenticated visitors before any schedule, roster, or swap data loads. Dispatch Managers can rotate the passcode at any time to invalidate open Driver sessions on their next interaction.
2. **Driver Personal PINs & Privacy Redaction:** After passing the entry gate, active-roster drivers self-register a strong 4–6 digit personal PIN (trivial or guessable patterns are rejected) to view their own call-outs/notes, tap open shifts on the board, and submit requests. Other drivers' free-text PTO/swap notes, email addresses, draft schedules, and called-out driver names are redacted across all Driver-facing views, board JSON payloads, and calendar exports.
3. **Dispatch Manager Mode:** Authenticated with an allowlisted manager email and Manager PIN. Unlocks CP-SAT solver controls, the private Draft Sandbox, drag-and-drop schedule editing, fleet/roster management, swap approvals and reverts, 60-day attendance/call-out ledgers, full Excel import/export, passcode rotation, and Driver PIN resets.

## Interactive Schedule Board & Dual-Layer Architecture
The Master Schedule Board and Draft Sandbox are powered by a **dual-layer architecture** that combines low-latency browser interactivity with authoritative server-side enforcement:

- **Client Interactive Layer (React 18, TypeScript 5, Vite, `@dnd-kit/core`):** A custom bidirectional Streamlit component (`src/ui/interactive_board/frontend/`) renders the responsive 14-day grid and a live Driver Roster Rail with real-time full-cycle shift counts (accurate even when filtered to Week 1 or Week 2). On drag, hover, or tap, client-side guardrails immediately evaluate frozen days, grounded vehicles, duplicate-driver conflicts, 2-person crew qualifications, shift/availability rules, and the 6-consecutive-day fatigue cap—color-coding valid, warning, and blocked drop targets while staging edits locally with full **Undo / Redo / Discard** before anything is committed. Compiled static assets are committed under `src/ui/interactive_board/frontend/build/` so production deployments require no Node.js runtime, with an automatic static HTML fallback if assets are unavailable.
- **Server Authoritative Layer (Python, SQLAlchemy 2.0 Async, Neon PostgreSQL):** Every board payload build, open-shift tap, and staged batch commit is re-validated in pure-Python backend services (`src/board_actions.py`, zero Streamlit imports). The server enforces fail-closed RBAC (re-checking `passcode_version` and `pin_version` in PostgreSQL), redacts manager-only and other-driver data before JSON leaves the server, re-runs all hard guardrail checks, acquires canonical row locks, and guards Draft and Live commits with **optimistic concurrency version tokens**—rejecting stale snapshots with zero partial writes and surfacing one-click reload recovery.

Key interactive workflows:
- **Driver Tap-to-Pick-Up:** Drivers tap `★ OPEN SHIFT` or `★ OPEN SEAT` slots directly on the Live Master Board to open a Driver PIN–gated confirmation modal displaying live eligibility and guardrail checks, submitting a `Pending` pickup request into the Swap Portal approval queue (masked `CALLED OUT` cells remain non-tappable).
- **Manager Drag-and-Drop & Mobile Tap-to-Edit:** Dispatch Managers can drag drivers between slots or from the Roster Rail—or switch to **tap-source → tap-target** mode on touch phones—across both the **Draft Sandbox** and opt-in **Live Master Schedule** editing (`Edit Live Schedule`). Managers can backfill `CALLED OUT` cells via drop without erasing the 60-day call-out ledger and confirm live changes through a **Review & Apply** diff modal with optional email notifications to affected drivers.

## How It's Built & Key Choices
Scheduling optimization runs on **Google OR-Tools (CP-SAT)** over a 14-day horizon, enforcing hard rules—single assignment per seat, at most one shift per driver per day, shift-window and availability limits, a 6-consecutive-day fatigue cap, 2-person crew qualifications, and mid-cycle freeze locks—while balancing coverage, target-shift equity, historical fairness, vehicle preferences, consecutive work blocks, and two-pass scheduling for regular plus on-demand fill-in drivers. Non-solution solver outcomes (`INFEASIBLE`, `TIMEOUT`, `MODEL_INVALID`) never overwrite active schedules.

Persistence uses **Neon Serverless PostgreSQL** via async SQLAlchemy 2.0 on a dedicated background event loop so Streamlit reruns execute non-blocking transactions with canonical row locking (`SystemConstraintParamsORM` first, then active metadata rows in ascending ID order). Schema evolution is managed through **Alembic migrations** (`0001` baseline/security/swap/email schema upgrades, `0002` case-insensitive unique Driver PIN index, `0003` shift-preserving driver removal FK drop, `0004` driver rankings and excused attendance, and `0005` driver performance scorecards and Samsara import tables) rather than ad-hoc table creation.

Authentication and authorization are **fail-closed by default**—entry passcode, Driver PIN, and Manager login refuse access when credentials are unset unless `DEV_DEMO_AUTH=true` is explicitly enabled for local development. Credentials are stored as salted `scrypt` hashes, verified with constant-time comparisons, and never kept in plaintext session state. Server-side RBAC guards every privileged read, mutation, board commit, and `.xlsx` export.

Operational UX includes a **Draft Sandbox** where managers can run what-if solves, drag-and-drop adjustments, and inspect a per-driver 14-day visual comparison against the Previous/Published schedule before publishing or stacking an upcoming 2-week block, **fill-in / on-call driver** support with eligibility-aware open-shift alerts, **Driver auto-refresh** that detects newer published timestamps in PostgreSQL on interaction (alongside a sidebar **Refresh Schedule** button), Swap Portal validation that blocks same-day pickup, giveaway, and cross-day double-booking conflicts before submission, and a **9-tab Manager / 3-tab Driver** layout featuring Manager-only **`📈 Performance & Rankings`** (Tab 9: Hub Overview, Driver Scorecards, Performance Exceptions, Samsara Imports & History, and Performance & Ranking Config with shadow comparison and safe batch reversal; see [docs/SCORECARD_MANAGER_GUIDE.md](docs/SCORECARD_MANAGER_GUIDE.md) and [docs/SCORECARD_ARCHITECTURE.md](docs/SCORECARD_ARCHITECTURE.md)). Natural-language swap parsing via **Gemini AI** is gated behind a feature flag (`GEMINI_SWAP_ENABLED=false` by default) so upstream AI outages never disrupt core dispatch workflows.

## Architecture & Verification
Continuous integration runs **dual-stack verification** in [`.github/workflows/ci.yml`](.github/workflows/ci.yml):
- **Python Backend (`verify` on Python 3.12):** Ruff lint and security checks, Mypy static typechecking, and 1,460+ automated Pytest unit and async integration tests (plus opt-in live PostgreSQL/Neon integration tests) covering auth/RBAC enforcement, interactive board validation and optimistic concurrency, CP-SAT scheduling and mid-cycle freezes, guardrails, transactional swap/PTO/call-out workflows, fill-in driver eligibility, Driver Performance Scorecards, Samsara CSV import reconciliation and batch reversal, Excel/ICS exports, and Alembic migrations.
- **TypeScript Frontend (`verify-frontend` on Node 22 LTS):** Biome lint and format checks, strict TypeScript typechecking (`tsc --noEmit`), Vitest + Testing Library component and guardrail tests, Vite production build, and committed bundle parity (`git diff --exit-code src/ui/interactive_board/frontend/build/`).

Key architecture and product decisions (`D-001`–`D-014`) are documented in [docs/DECISIONS.md](docs/DECISIONS.md).

---

## Local Setup, Secrets & Deployment

### 1. Install Dependencies
Requires Python 3.11+ (Node.js 22+ is only required when modifying the React/TypeScript board frontend; the app ships with prebuilt static assets). Create a virtual environment and install runtime + dev dependencies:

```bash
uv venv .venv
source .venv/bin/activate   # Windows PowerShell: .venv\Scripts\Activate.ps1
uv pip install -e ".[dev]"
```

Optional frontend development dependencies:

```bash
cd src/ui/interactive_board/frontend
npm ci
```

### 2. Configure Secrets & Environment
Copy `.env.example` to `.env` and/or `.streamlit/secrets.toml.example` to `.streamlit/secrets.toml` (startup loads `.env` via `python-dotenv` alongside Streamlit secrets):

- **Required:**
  - `DATABASE_URL` — PostgreSQL connection URL for runtime (use `LOCAL_DEV_DATABASE_URL` when pointing local development at a Neon dev branch or local PostgreSQL instance).
  - `APP_ACCESS_PASSCODE` — Initial shared app entry passcode (seeded into `app_security_settings` on first boot; rotatable in Manager Mode).
  - `DESIGNATED_MANAGER_EMAILS` — Allowlisted Dispatch Manager email addresses.
  - `MANAGER_PIN` — Dispatch Manager authentication PIN.
- **Optional:**
  - `INTERACTIVE_BOARD_DEV_URL` — Local Vite dev server URL (e.g., `http://localhost:5173`) for hot-reloading the React board component during frontend development; leave unset to serve the committed production bundle.
  - `GEMINI_SWAP_ENABLED` — Feature flag for the Gemini natural-language swap assistant (default `"false"`), paired with `GEMINI_MODEL` (default `"gemini-2.5-flash-lite"`) and `GEMINI_API_KEY`.
  - `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_FROM`, `SMTP_PASSWORD` — Outbound email notification settings.
  - `DEFAULT_DRIVER_EMAIL_DOMAIN` — Fallback email domain for newly added drivers without an explicit email (default `"example.com"`).
  - `DEV_DEMO_AUTH` — Set to `"true"` only if intentionally enabling local demo auth defaults.

### 3. Run Database Migrations (Local & Production Deploy Step)
Before starting the app against a new or upgraded database, run Alembic migrations (`0001`–`0005`) against a **direct (non-`-pooler`)** PostgreSQL connection URL (Alembic enforces `lock_timeout = '5s'` and `statement_timeout = '30s'`):

```bash
alembic upgrade head
```

### 4. Launch & Verify
Start the Streamlit app:

```bash
streamlit run app.py
```

Run the Python verification suite:

```bash
ruff check app.py src tests alembic
mypy app.py src
pytest
```

Run the Interactive Board frontend verification suite (from `src/ui/interactive_board/frontend/`):

```bash
npm run lint
npm run format:check
npm run typecheck
npm test
npm run build
```
