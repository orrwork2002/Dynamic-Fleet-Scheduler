# Dynamic Fleet Scheduler — Engineering Guide

## 0. Users, Roles & Threat Model
- **Threat model:** Public/unauthenticated users must be blocked at the app entry gate by a shared app access passcode (configurable and rotatable by a Dispatch Manager). Passcode-authenticated Drivers may view published schedules and submit shift-swap/time-off requests, but must never view internal manager drafts/analytics or execute schedule mutations, solver runs, swap approvals, or passcode changes.
- **Trust boundaries:** Entry-gate passcode checks and Manager Mode authentication (`src/auth.py` via `DESIGNATED_MANAGER_EMAILS` + `MANAGER_PIN`) must be enforced on the server side—not just by hiding Streamlit tabs or buttons. Every protected mutation (`src/swap_routes.py`, `src/state_persistence.py`, `src/attendance_service.py`, `src/history_store.py`, passcode rotation) and manager-only dataset (Draft Sandbox, 60-day call-out & tardiness ledgers, driver email roster, SMTP/Gemini/DB credentials) must verify the caller's role and include both an allowed test and a denied test per role.

| Role | May read | May create / edit / delete |
|---|---|---|
| **Unauthenticated / Public** | Entry passcode prompt only (no schedule, roster, or swap data) | None (may only submit the app access passcode) |
| **Driver** *(shared app passcode)* | Published Master Schedule Board (other drivers' call-out names masked), Individual Schedule (`.ics` / Google Calendar export; own call-outs PIN-verified), Shift Swap & Time-Off Portal status (other drivers' free-text notes redacted); **no** unredacted `.xlsx` workbook export | Submit shift-swap, 1-way giveaway, open-shift pickup, and PTO requests only |
| **Dispatch Manager** *(allowlist email + Manager PIN)* | All published/draft/archived schedules, fleet & driver rules, swap log, 60-day call-out & tardiness ledgers, full `.xlsx` workbook export | Run CP-SAT solves, edit fleet/roster/constraints, publish drafts, import/export Excel, approve/decline swaps, log call-outs/tardiness, rotate/change the shared app access passcode, reset driver PINs |

## 1. Directory Ownership Map
- `app.py` — Streamlit application entrypoint, session bootstrap, and role-based tab routing.
- `src/` — Core domain models (`models.py`, `default_data.py`), CP-SAT optimization (`solver.py`, `mid_cycle_freeze.py`), compliance guardrails (`guardrails.py`), SQLAlchemy 2.0 Async ORM persistence (`database.py`, `history_store.py`, `state_persistence.py`), transactional swap/attendance/board/export/AI services (`swap_routes.py`, `attendance_service.py`, `board_actions.py`, `auth.py`, `serialization.py`, `email_service.py`, `calendar_export.py`, `excel_exporter.py`, `excel_importer.py`, `gemini_swap_assistant.py`). Layer rules: `src/GEMINI.md`.
- `src/ui/` — Modular Streamlit presentation tabs, sidebar controls, shared UI components, dialogs (`board_dialogs.py`), CSS styles, and the custom React/TypeScript interactive board component (`interactive_board/` with Vite bundle in `interactive_board/frontend/build/`). Layer rules: `src/ui/GEMINI.md`.
- `tests/` — Pytest unit and async integration suites (`test_auth.py`, `test_solver.py`, `test_guardrails.py`, `test_persistence.py`, `test_swap_routes.py`, `test_gemini_swap_assistant.py`). Layer rules: `tests/GEMINI.md`.
- `.streamlit/` — Streamlit secrets template (`secrets.toml.example`).
- `history/` — Legacy/local JSON snapshot folder (`history/*.json` git-ignored; runtime persistence lives in Neon PostgreSQL).
- `.agents/skills/safe-db-migration/SKILL.md` — Mandatory checklist for schema, constraint, index, and ORM changes against Neon PostgreSQL.

## 2. Layer Boundaries
- **Allowed dependency flow:** `app.py / src/ui/` -> `Services & Orchestration (src/schedule_manager.py, src/swap_routes.py, src/attendance_service.py, src/state_persistence.py, src/auth.py)` -> `Domain & Compute (src/models.py, src/default_data.py, src/solver.py, src/mid_cycle_freeze.py, src/guardrails.py, src/serialization.py)` -> `Data / Persistence (src/database.py, src/history_store.py)`.
- **Forbidden imports:**
  - Do **not** add new `import streamlit` statements outside `app.py` and `src/ui/` (see Section 5 for existing legacy leaks).
  - `src/ui/` must not construct raw SQLAlchemy sessions, execute SQL/DDL directly, or duplicate CP-SAT / guardrail business rules.
  - Domain and compute modules (`src/models.py`, `src/solver.py`, `src/mid_cycle_freeze.py`, `src/guardrails.py`) must never import from `src/ui/` or `app.py`.
- **Secrets & credential boundaries:** Load `DATABASE_URL` / `LOCAL_DEV_DATABASE_URL`, `MANAGER_PIN`, `DESIGNATED_MANAGER_EMAILS`, `GEMINI_API_KEY`, SMTP credentials, and any app access passcode hash/secret strictly from environment variables, `st.secrets`, or protected DB state—never hardcode real credentials, commit `.env` / `.streamlit/secrets.toml`, or leak secrets in logs or UI errors.
- **Boundary contracts:** Pass typed domain dataclasses (`DriverProfile`, `VehicleSpec`, `CycleDateConfig`, `SolverConfig`, `ScheduleResult`) or Pydantic v2 schemas across layers rather than raw ORM rows or untyped dictionaries.

## 3. Repo-Native Verification & CI Parity
CI runs in `.github/workflows/ci.yml` (`verify` for Python 3.12 + `verify-frontend` for Node 22 LTS); run the local Python and Frontend verification gates before declaring any task done (pair with `python-standards`, `verify-python-build`, `typescript-standards`, and `verify-ts-build` skills):
- **Syntax & import check:** `python -m py_compile <modified_files>`
- **Scoped lint:** `ruff check <modified_files>`
- **Scoped typecheck:** `mypy <modified_files>`
- **Scoped tests:** `pytest <test_files>` (requires dev extras from `pyproject.toml`: `pytest`, `pytest-asyncio`, `aiosqlite`)
- **Full local test suite:** `pytest` (runs all tests under `tests/` with `asyncio_mode = "strict"`)
- **Frontend verification (from `src/ui/interactive_board/frontend/`):** `npm run lint`, `npm run format:check`, `npm run typecheck`, `npm test`, `npm run build`, followed by `git diff --exit-code src/ui/interactive_board/frontend/build/` from repo root
- **App launch smoke check:** `streamlit run app.py`

## 4. Environment, Lockfile & Ignored-Dirs Topology
- **Toolchain & runtime:** Python `>=3.11` (`.devcontainer/devcontainer.json` pins `python:1-3.11-bookworm`). Create an isolated virtual environment via `uv venv .venv` or `python -m venv .venv`, then install runtime + test dependencies (`uv pip install -e ".[dev]"` or `pip install -e ".[dev]"`).
- **Dependencies & lockfile hygiene:** Production deps are declared in `pyproject.toml` and `requirements.txt` (no lockfile is committed yet; if `uv.lock` is added, update it only via `uv` and never hand-edit). Keep `pyproject.toml` and `requirements.txt` in sync when adding dependencies.
- **Environment config:** Copy `.env.example` to `.env` and `.streamlit/secrets.toml.example` to `.streamlit/secrets.toml` for local development. Point local development at `LOCAL_DEV_DATABASE_URL` (a Neon dev/preview branch or local PostgreSQL container)—never production.
- **Ignored / generated directories (do not edit or lint):** `.venv/`, `venv/`, `env/`, `__pycache__/`, `.pytest_cache/`, `*.egg-info/`, `dist/`, `build/`, `src/ui/interactive_board/frontend/node_modules/`, `history/*.json`, `.env`, `.streamlit/secrets.toml`. Note: `src/ui/interactive_board/frontend/build/` is intentionally tracked via anchored `/build/` in `.gitignore` so Streamlit ships compiled component assets without a Node runtime.

## 5. Known Legacy Debt Zones
Write characterization tests locking current behavior before any structural split, and never mix refactoring with behavioral changes in the same diff:
- `src/swap_routes.py` (~1,930 lines): Monolithic transactional swap, giveaway, pickup, PTO, and call-out service mixing Pydantic schemas, parsing helpers, and ORM mutations.
- `src/ui/swap_portal_tab.py` (~1,690 lines) & `src/ui/draft_sandbox_tab.py` (~1,040 lines): Oversized Streamlit tab modules containing complex state transitions and rendering logic.
- `src/database.py` (~1,040 lines): Combines Neon engine/background-loop bootstrap with all ORM models and singleton metadata constants (`PRIMARY_ACTIVE_META_ID`..`EMAIL_SETTINGS_META_ID`); currently relies on `Base.metadata.create_all` rather than versioned migrations.
- `src/solver.py` (~935 lines) & `src/state_persistence.py` (~730 lines): Large core modules with tight coupling to ORM coercion and session state.
- **Legacy Streamlit coupling in `src/`:** `src/models.py`, `src/solver.py`, `src/guardrails.py`, `src/state_persistence.py`, `src/attendance_service.py`, `src/email_service.py`, `src/schedule_manager.py`, and `src/gemini_swap_assistant.py` currently import `streamlit as st`. Do not introduce new `streamlit` dependencies in `src/`; extract pure logic incrementally behind tests.
- Do not perform drive-by formatting or unrelated refactors in untouched legacy modules.

## 6. Observability & Performance Regression Budgets
- **Logging & telemetry:** Use module-level `logging.getLogger(__name__)` for structured diagnostics; never add unstructured `print()` dumps or log PII, PINs, passcodes, API keys, or DB URLs.
- **Regression budgets:**
  - OR-Tools CP-SAT solves must stay within `SolverConfig.time_limit_seconds` (default `15.0s`) on the standard 7-vehicle / 18-driver / 14-day fixture, with configurable `num_search_workers` (avoid hardcoding high core counts for laptop portability).
  - Neon PostgreSQL async queries must respect `command_timeout=30` (`src/database.py`) and avoid N+1 lazy loads (use `selectinload` for driver/vehicle/history relationships).
- **Headless solver smoke/benchmark command:**
  `python -c "from src.default_data import generate_synthetic_drivers, generate_synthetic_fleet; from src.solver import solve_schedule; f=generate_synthetic_fleet(7,5); d=generate_synthetic_drivers(18,f); r=solve_schedule(drivers=d, fleet=f); print(r.status, len(r.assignments), round(r.solve_time_seconds, 2))"`
