# Architecture & Policy Decisions

Status values: **Accepted**, **Draft**, **Rejected**.

---

## `D-001` Shared App Passcode & Immediate Session Kickout
- **Status:** Accepted *(confirmed by owner 2026-12-08)*
- **Decision:** Store a salted `scrypt` hash and monotonic `passcode_version` in a dedicated `app_security_settings` table (seeded from `APP_ACCESS_PASSCODE` on first boot). `app.py` checks the entry gate before loading operational data or rendering the top hub banner; rotating the passcode increments `passcode_version` and invalidates open Driver sessions on their next interaction.

## `D-002` Fail-Closed Auth Defaults
- **Status:** Accepted *(confirmed by owner 2026-12-08)*
- **Decision:** Manager login (`DESIGNATED_MANAGER_EMAILS` + `MANAGER_PIN`) and initial `APP_ACCESS_PASSCODE` fail closed when unset; local demo defaults require explicit `DEV_DEMO_AUTH=true`. Zero plaintext PINs are stored in `st.session_state`; comparisons use constant-time `hmac.compare_digest` with uniform error messages and per-session backoff.

## `D-003` Individual Driver PINs & Driver View Privacy
- **Status:** Accepted *(confirmed by owner 2026-12-08)*
- **Decision:** After passing the shared app passcode gate, drivers self-register a 4–6 digit PIN (stored salted + `scrypt`-hashed in `driver_pins`) on first access; Dispatch Managers can reset forgotten driver PINs in Manager Mode. Driver View hides other drivers' free-text PTO/swap notes and masks other drivers' call-out attribution on the Master Board (status/slot only; full attribution/notes are Manager-only), requires a verified Driver PIN to view own notes/call-outs or submit requests as that driver, and rate-limits submissions.

## `D-004` Gemini AI Swapper Feature Flag
- **Status:** Accepted *(confirmed by owner 2026-12-08)*
- **Decision:** Gate `src/gemini_swap_assistant.py` behind `GEMINI_SWAP_ENABLED=false` (default off due to upstream high-demand instability), make `GEMINI_MODEL` env-configurable (default `gemini-2.5-flash-lite`), and enforce SDK timeout, `ValidationError` fallback to `clarify`, and strict target-driver/input validation.

## `D-005` Alembic Migrations & Normalized Schema Upgrades
- **Status:** Accepted *(confirmed by owner 2026-12-08)*
- **Decision:** Adopt Alembic (`alembic/` + `alembic.ini`) targeting a direct (non-`-pooler`) `LOCAL_DEV_DATABASE_URL` with `SET lock_timeout = '5s'` and `SET statement_timeout = '30s'`. Widen `shift` to `VARCHAR(32)` and `assigned_value` to `VARCHAR(128)`; create `app_security_settings`, `driver_pins`, and `email_dispatch_logs`; add nullable structured swap/PTO metadata columns on `swap_requests` (expand-and-contract).

## `D-006` Local `.env` Loading & Packaging Hygiene
- **Status:** Accepted *(confirmed by owner 2026-12-08)*
- **Decision:** Load `.env` via `python-dotenv` at startup alongside `.streamlit/secrets.toml`; move `pytest`/`pyinstaller` out of runtime dependencies; add `ruff`/`mypy` to `dev` extras; remove `--server.enableCORS false --server.enableXsrfProtection false` from `.devcontainer/devcontainer.json`.

## `D-007` Two-Milestone Split
- **Status:** Accepted *(confirmed by owner 2026-12-08)*
- **Decision:** Milestone 1 ships all Blocking/High security, auth, Neon/Alembic, concurrency, correctness, UX, and test fixes to `main`; Milestone 2 handles structural god-file splits (`swap_routes.py`, `database.py`, `swap_portal_tab.py`, `draft_sandbox_tab.py`) and full backend `streamlit` decoupling on top of Milestone 1's test suite.

## `D-008` Wave 5 Remediation Policies (Swap Revert, Case-Insensitive Driver PINs & Lock Order)
- **Status:** Accepted *(confirmed by owner 2026-12-08)*
- **Decision:** (1) Keep the Manager `"⏳ Reset Pending"` action in Swap Portal strictly for `Approved` requests (calling `_execute_swap_status_update(..., allow_revert=True)` with occupant and same-day double-booking guards on revert) and hide/disable it for `Pending`/`Declined` requests. (2) Enforce case-insensitive `driver_pins` uniqueness in PostgreSQL via forward Alembic migration `0002` (`uq_driver_pins_lower_name` on `lower(driver_name)`). (3) Standardize row locking across all transactions to `SystemConstraintParamsORM(1)` first, then `ActiveScheduleMetadataORM` strictly ascending (`1 → 2 → 3 → 4 → 5`), and forbid mutating `AssignmentRecordORM` or `ActiveScheduleMetadataORM(id=1)` on non-solution CP-SAT statuses (`INFEASIBLE`, `TIMEOUT`, `MODEL_INVALID`).

## `D-009` Driver Tap-to-Pick-Up Approval Policy
- **Status:** Accepted *(confirmed by owner 2026-12-10)*
- **Decision:** Tapping `★ OPEN SHIFT` or `★ OPEN SEAT` on the Live Master Board opens a Driver PIN–gated confirmation modal showing live eligibility/guardrail checks and submits a `Pending` open-shift pickup request via `_execute_swap_submit` (notifying Dispatch Managers and preserving the Swap Portal approval log). Driver tap-to-pickup is restricted strictly to `★ OPEN SHIFT` / `★ OPEN SEAT` cells; masked `CALLED OUT` cells are not tappable by Drivers (Managers must vacate a called-out shift to `OPEN` first if they want Drivers to self-tap it).

## `D-010` Live Board Drag-and-Drop Commit & Call-Out Policy
- **Status:** Accepted *(confirmed by owner 2026-12-10)*
- **Decision:** Manager drag-and-drop on the Live Master Board requires toggling `"✏️ Edit Live Schedule"`, stages moves/swaps locally with Undo until **"Review & Apply Live Changes"** is confirmed (with optional email notifications to affected drivers), and allows dropping a replacement driver directly onto a `CALLED OUT` cell to backfill it while keeping the 60-day `CallOutRecordORM` attendance ledger and the original driver's `CALLED OUT` entry in `driver_lookup` intact. `CALLED OUT` cells are drop-targets only (never draggable sources), so dragging a driver from another scheduled shift onto a `CALLED OUT` cell moves that driver into the slot and leaves the source shift `OPEN`.

## `D-011` Custom Interactive Board Component Asset Strategy
- **Status:** Accepted *(confirmed by owner 2026-12-10)*
- **Decision:** Build the bidirectional Streamlit component in React 18 + TypeScript 5 + `@dnd-kit/core` + `streamlit-component-lib` + Biome under `src/ui/interactive_board/frontend/` and commit the Vite production bundle under `src/ui/interactive_board/frontend/build/` (anchoring `/build/` in `.gitignore` so root Python builds remain ignored while `frontend/build/` stays tracked and skipped by `_receipt.py` / `run_ts_checks.py`), with CI build-parity verification (`git diff --exit-code src/ui/interactive_board/frontend/build/`) and automatic static HTML fallback if assets are absent.

## `D-012` Mobile Manager Tap-to-Edit Fallback
- **Status:** Accepted *(confirmed by owner 2026-12-10)*
- **Decision:** In addition to desktop/tablet pointer drag-and-drop, provide a tap-source → tap-target selection mode inside the component (reusing the same guardrail highlight evaluator and Undo staging reducer) so Dispatch Managers can move or swap shifts cleanly on touch phones across both Live and Draft boards without fighting vertical scroll gestures.
